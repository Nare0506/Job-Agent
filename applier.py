"""
applier.py - Fill out a job application in a real, visible browser with browser-use.

How the human-in-the-loop gate works
------------------------------------
The browser agent (Claude driving Chromium through browser-use) gets two custom tools:

  * request_submit_approval(summary)  - MUST be called right before the final Submit click.
        It prints the agent's summary and blocks on input() in YOUR terminal. While it
        waits, the browser window stays open so you can review every field, fix anything
        by hand and solve CAPTCHAs. Type "y" to let the agent click Submit, anything else
        to abort. Nothing is submitted without a "y".
  * answer_question(question, options) - screening questions not covered directly by
        candidate_profile.json are decided by answers.py from your profile and master resume
        (truthfully), reusing saved_answers.json, and logged to answers_log.csv.
  * get_email_verification_code()      - reads the code a site emails you before Submit
        (Greenhouse does this), when IMAP is set up in .env.
  * ask_human(question)               - login walls and CAPTCHAs (interactive runs only).

Auto mode (python main.py --auto, used by the daily schedule) runs with nobody at the
keyboard: request_submit_approval approves by itself, every question is decided by
answer_question, and anything only a person can do (log in, solve a CAPTCHA) ends that
application as BLOCKED / LOGIN_REQUIRED so the run moves on to the next job.

The approval decision is recorded in Python (not just in the model's memory), and the
final status is reconciled against it: if the agent ever reports "submitted" without an
approval on record, the run is logged as SUBMITTED_WITHOUT_APPROVAL so you notice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Literal

from browser_use import Agent, Browser, ChatAnthropic, Tools
from pydantic import BaseModel

from answers import AnswerDesk, email_configured, fetch_verification_code
import dice_form
import sites
from browser_profile import browser_executable, close_profile_browser, free_profile, profile_dir, profile_in_use
from gemini_browser import PatientChatGoogle
from scraper import Job
from terminal import ask

logger = logging.getLogger(__name__)

# The browser couldn't be opened, so nothing was filled in or sent. main.py keeps the job (and
# its PDFs) and tries it again first thing on the next run, instead of counting it as done.
RETRY_BROWSER = "RETRY_BROWSER"
REOPEN_SECONDS = 30

# Jobs whose Submit was approved but that have no result yet. If a run is killed in between, the job is still
# here on the next run and is not applied to a second time.
STARTED_PATH = Path(__file__).resolve().parent / "submit_started.json"


def _started() -> dict:
    try:
        return dict(json.loads(STARTED_PATH.read_text(encoding="utf-8")))
    except Exception:
        return {}


def _mark_started(job: Job, started: bool) -> None:
    jobs = _started()
    if started:
        jobs[job.key] = datetime.now().strftime("%Y-%m-%d %H:%M")
    elif jobs.pop(job.key, None) is None:
        return
    tmp = STARTED_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(jobs, indent=1), encoding="utf-8")
    tmp.replace(STARTED_PATH)


class ApplicationOutcome(BaseModel):
    """What the browser agent reports back when it finishes."""

    status: Literal["submitted", "not_submitted", "login_required", "blocked", "job_closed", "error"]
    notes: str


def _prompt_terminal(banner: str, question: str) -> str:
    """Print a loud banner and block until the user answers in the terminal."""
    line = "=" * 78
    print(f"\n{line}\n{banner}\n{line}\n{question}\n", flush=True)
    return ask("> ")


def _build_tools(state: dict, desk: AnswerDesk, auto: bool, job: Job | None = None) -> Tools:
    """Custom actions the browser agent can call. `state` records the submit decision."""
    tools = Tools()

    @tools.action(
        "Call this exactly once, immediately BEFORE clicking the final Submit/Send application "
        "button, after every field is filled and the resume is uploaded. Pass a short summary of "
        "what you filled in and anything you were unsure about. It returns APPROVED or REJECTED. "
        "Click Submit only if it returns APPROVED."
    )
    def request_submit_approval(summary: str) -> str:
        state["approval_requested"] = True
        state["summary"] = summary
        if auto:
            print(f"\n   Auto mode: submitting. Agent summary: {summary}", flush=True)
            state["approved"] = True
        else:
            answer = _prompt_terminal(
                "READY TO SUBMIT - review the browser window now (fix fields / solve CAPTCHA if needed)",
                f"Agent summary:\n{summary}\n\nType 'y' to SUBMIT, or anything else to abort:",
            )
            state["approved"] = answer.lower() in {"y", "yes"}
        if state["approved"]:
            if job:
                _mark_started(job, True)
            return ("APPROVED. Click the final Submit button now, then confirm the page shows a "
                    "submission confirmation. If the site then asks for an emailed security code, "
                    "call get_email_verification_code, enter it and submit again.")
        return ("REJECTED. Do NOT click Submit or change anything else. Finish now with "
                "status 'not_submitted'.")

    @tools.action(
        "Decide the answer to an application question that the candidate profile does not answer "
        "word for word (screening questions, years with a skill, yes/no, dropdowns, short essays). "
        "Pass the question exactly as shown, the answer options if it is a choice (separated by ' | '), "
        "and the field type (text, textarea, select, radio, checkbox). Returns the answer to enter; "
        "use it as given."
    )
    def answer_question(question: str, options: str = "", field_type: str = "") -> str:
        ans = desk.answer(question, options, field_type)
        print(f"   Q: {question[:120]}\n   A: {ans.splitlines()[0][:200] if ans else ''}", flush=True)
        return ans

    @tools.action(
        "The site emailed the candidate a verification / security code (e.g. Greenhouse after Submit). "
        "Call this to read the code from the candidate's inbox. Pass the company or sender name "
        "(e.g. 'greenhouse'). Returns the code, or a message saying it isn't available."
    )
    def get_email_verification_code(sender_hint: str = "") -> str:
        if email_configured():
            code = fetch_verification_code(state["started"], sender_hint)
            if code:
                return f"CODE: {code}"
            if auto:
                return "No code arrived within 2 minutes. Finish with status 'blocked' and say a code was needed."
        if auto:
            return ("Email reading isn't set up (EMAIL_IMAP_USER / EMAIL_IMAP_PASSWORD in .env). Finish with "
                    "status 'blocked' and say an email verification code was needed.")
        reply = _prompt_terminal("THE BROWSER AGENT NEEDS YOU",
                                 "The site emailed you a verification code. Type the code here:")
        return f"CODE: {reply}" if reply else "No code given. Finish with status 'blocked'."

    if not auto:
        @tools.action(
            "Ask the human for help: a login is required or a CAPTCHA blocks you. Returns the human's "
            "reply (they may also have acted directly in the browser, e.g. logged in). For questions "
            "on the form, use answer_question instead."
        )
        def ask_human(question: str) -> str:
            reply = _prompt_terminal("THE BROWSER AGENT NEEDS YOU", f"{question}\n(Type your answer, or 'done' after acting in the browser)")
            return reply or "done"

    return tools


# How Dice's own application form works, so that the agent doesn't spend its steps finding out.
_DICE_ID = re.compile(r"dice\.com/job-detail/([0-9a-f-]{36})", re.I)


def _site_notes(job: Job) -> str:
    match = _DICE_ID.search(job.apply_url) or _DICE_ID.search(job.url)
    if not match:
        return ""
    return f"""
About Dice:
- Go straight to the application form: https://www.dice.com/job-applications/{match.group(1)}/wizard
  (it is what the job page's Apply button opens). If it sends you to a login page, finish with
  'login_required'. If it sends you to the company's own site, apply there.
- The form is short, often 2 steps: resume and cover letter (then Next), and a review page with Submit.
  Some jobs add a page of questions.
- If Dice says "Take a short break from applying", don't try again and don't look for a way around it: finish with
  status 'not_submitted' and notes starting with 'DICE_BREAK'.
- Dice may preselect an older resume. Replace it with the resume PDF above and check that its file name shows.
"""


def _task_prompt(job: Job, profile: dict, resume_pdf: Path, cover_letter_pdf: Path, cover_letter_text: str,
                 auto: bool = False) -> str:
    if auto:
        nobody = """
- Nobody is at the keyboard. Make every decision yourself: answer from the profile, and for any
  other question call answer_question and use its answer. Never stop to wait for a person.
- If you hit something only a person can do (a login wall, a CAPTCHA you can't pass, an account
  that must be created), finish right away with status 'login_required' or 'blocked'. Start notes
  with the exact cause: the site, and the page, field or question that stopped you. Don't loop: if the same page fails 3 times, finish with 'blocked'."""
    else:
        nobody = """
- For a login wall or CAPTCHA, call ask_human. If the human cannot help, finish with status
  'blocked' or 'login_required'."""
    board = sites.apply_yourself(job.url)
    listing = (f"(Found on {board}. Never open {board}: work only from the application URL above.)" if board else
               f"(Job board listing, if the URL above is not an application form: {job.url})")
    return f"""
You are filling out a job application on behalf of the candidate.

Job: {job.title} at {job.company}
Application URL: {job.apply_url}
{listing}

Files (absolute paths; upload with upload_file(selector, path)):
- Resume PDF: {resume_pdf.resolve()}
- Cover letter PDF: {cover_letter_pdf.resolve()}

Cover letter text (paste only if there is a text box instead of an upload):
<cover_letter>
{cover_letter_text}
</cover_letter>

Candidate profile (the source of every fact you enter):
<candidate_profile>
{json.dumps(profile, indent=2)}
</candidate_profile>
{_site_notes(job)}
Steps:
1. Open the application URL. If it is a job-board listing, click the "Apply" / "Apply on company site" button.
2. Fill every standard field from the candidate profile: name, email, phone, LinkedIn, location,
   work authorization, sponsorship, salary, start date, education, and voluntary demographic questions
   (use the profile's demographic defaults exactly).
3. Upload the resume PDF to the resume field; upload the cover letter PDF if there is a cover letter field.
   Prefer typing fields manually over "autofill from resume" features.
4. Walk through all pages of a multi-step form, clicking Next/Continue, but NEVER the final Submit.

Work in few steps: you have a limited number. Fill all the fields you can see in one go, and look at
the page again only after it changed.

Hard rules:
- NEVER click the final Submit / Send / Apply-now-final button until request_submit_approval has
  returned APPROVED. Call request_submit_approval exactly once, when the form is complete.
- Never invent answers yourself. A question the profile answers directly: use the profile. Any
  other question (screening, years with a skill, yes/no, dropdown, free text): call
  answer_question and enter what it returns. Optional questions may be left blank.{nobody}
- If the site offers a way to apply without an account ("Apply as guest", "Continue without an
  account", "Apply manually"), use it before you treat a page as a login wall. A cookie banner or
  pop-up is not a blocker: close it.
- If the job is closed, expired or no longer accepts applications, finish with status 'job_closed'.
- After you click Submit, wait for the page to change. If it shows errors on fields instead of a
  confirmation, the application was not sent: fix those fields and click Submit again (at most twice;
  no new approval is needed). Never click Submit again when you are not sure it failed.
- If the site emails a verification / security code, call get_email_verification_code.
- If the page says you already applied to this job, finish with status 'not_submitted' and
  notes starting with 'ALREADY_APPLIED'.
- Never apply on, or log in to, LinkedIn, Indeed or Monster, and don't use buttons such as "Apply with LinkedIn"
  or "Apply with Indeed". If there is no other way to apply, finish with status 'blocked' and say so.
- Never create accounts with passwords, never pay anything, never accept terms beyond the standard
  application consent checkbox.
- Report status 'submitted' only if you clicked Submit after APPROVED and saw a confirmation.
"""


def _stopped_early(state: dict, notes: str) -> tuple[str, str]:
    """After approval the agent may already have clicked Submit, so that job must never be tried again by itself."""
    if state["approved"]:
        return "APPROVED_UNCONFIRMED", f"{notes} It stopped after Submit was approved: check by hand whether it went through."
    return "ERROR", notes


AGENT_SAYS_SENT = "The browser agent says it was sent. Dice's list has not confirmed it."


def _dice_must_confirm(job: Job, status: str, notes: str) -> tuple[str, str]:
    """The browser agent is an AI, and its word alone doesn't prove that Dice got an application. The sync after the
    run makes it SUBMITTED if Dice lists it."""
    if status == "SUBMITTED" and dice_form.form_url(job):
        return "APPROVED_UNCONFIRMED", f"{AGENT_SAYS_SENT} {notes}"
    return status, notes


async def apply_to_job(job: Job, *args, **kwargs) -> tuple[str, str]:
    """Apply to one job, see _apply. A job whose Submit was already approved in a run that was cut off is not sent again."""
    if when := _started().get(job.key):
        _mark_started(job, False)
        return "APPROVED_UNCONFIRMED", (f"The run of {when} was cut off right after Submit was approved. "
                                        "Check by hand whether it went through.")
    result = await _apply(job, *args, **kwargs)
    _mark_started(job, False)
    return result


async def _apply(
    job: Job,
    profile: dict,
    resume_pdf: Path,
    cover_letter_pdf: Path | None,
    cover_letter_text: str,
    model: str = "claude-opus-5-5",
    max_steps: int = 60,
    master_resume: str = "",
    answer_model: str = "",
    auto: bool = False,
    provider: str = "claude",
    answer_backend=None,
    headless: bool = False,
    fallback_models: list[str] | None = None,
    max_minutes: float = 50,
    monthly_budget: float = 0.0,
    use_dice_form: bool = True,
    form_only: bool = False,
) -> tuple[str, str]:
    """
    Run the browser agent for one job. Returns (status, notes) where status is one of:
    SUBMITTED, NOT_SUBMITTED, LOGIN_REQUIRED, BLOCKED, JOB_CLOSED, ERROR, APPROVED_UNCONFIRMED,
    DICE_BREAK (Dice limits the pace: not sent, try again on a later run),
    SUBMITTED_WITHOUT_APPROVAL, or RETRY_BROWSER (the browser never opened; try again later).
    form_only: only the Dice script, never the browser agent; FORM_NOT_KNOWN if the script can't do it.
    """
    if board := sites.apply_yourself(job.url, job.apply_url):   # main.py hands these to you before it gets here
        return "BLOCKED", f"Nothing was sent. Apply on {board} yourself: {job.apply_url or job.url}"
    state = {"approval_requested": False, "approved": False, "started": datetime.now().astimezone()}
    desk = AnswerDesk(job, profile, master_resume, answer_model or model, backend=answer_backend)

    # A local, VISIBLE browser window (not a cloud browser), so you can watch and intervene.
    # It uses the saved profile from `python portals.py login`, so you're already logged in
    # to LinkedIn, Indeed, Dice, Monster and ZipRecruiter.
    busy = free_profile()
    if busy:
        return RETRY_BROWSER, busy
    if use_dice_form and dice_form.form_url(job):
        def approve(summary: str) -> bool:
            state["approval_requested"] = True
            if auto:
                print(f"\n   Auto mode: submitting. {summary}", flush=True)
                state["approved"] = True
            else:
                state["approved"] = _prompt_terminal("READY TO SUBMIT - review the browser window now",
                                    f"{summary}\n\nType 'y' to SUBMIT, or anything else to abort:").lower() in {"y", "yes"}
            if state["approved"]:
                _mark_started(job, True)
            return state["approved"]
        fill = lambda: dice_form.apply_on_dice(job, resume_pdf, cover_letter_pdf, desk.answer, approve,
                                               profile_dir(), browser_executable(), headless, light=auto)
        try:
            try:
                done = await fill()
            except dice_form.BrowserNotOpened as exc:
                logger.warning("The browser did not open (%s). Trying once more.", exc)
                close_profile_browser()   # what is left of it would hold the profile and the memory
                await asyncio.sleep(REOPEN_SECONDS)
                done = await fill()
        except dice_form.BrowserNotOpened as exc:
            close_profile_browser()
            return RETRY_BROWSER, f"Could not open the browser, so nothing was sent. ({exc})"
        except Exception as exc:   # the browser didn't open or close: the agent below reports that properly
            logger.warning("Dice form: %s", str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__)
            done = None
        if profile_in_use():   # it didn't close by itself
            close_profile_browser()
        if done:
            return done
        if state["approval_requested"]:   # never let the agent send what may already be sent
            state["approved"] = True
            return _stopped_early(state, "The Dice form stopped without a result.")
        if form_only:
            return "FORM_NOT_KNOWN", "Nothing was sent. The form needs the browser agent (see logs/dice_form.log)."
        busy = free_profile()   # the agent needs the profile, so the form's browser must be gone
        if busy:
            return RETRY_BROWSER, busy
    if form_only:
        return "FORM_NOT_KNOWN", "Nothing was sent. This job has no Dice form."
    browser = None
    try:
        browser = Browser(
            "chromium",
            headless=headless,
            user_data_dir=str(profile_dir()),
            executable_path=browser_executable(),
        )
        await browser.start()
    except Exception as exc:
        logger.exception("Could not open the browser")
        if browser is not None:
            try:
                await browser.kill()
            except Exception:
                pass
        hint = " The saved browser profile is open in another window." if profile_in_use() else ""
        return RETRY_BROWSER, f"Could not open the browser, so nothing was sent.{hint} ({str(exc).splitlines()[0][:200]})"

    agent = Agent(
        task=_task_prompt(job, profile, resume_pdf, cover_letter_pdf, cover_letter_text, auto),
        llm=PatientChatGoogle([model, *(fallback_models or [])], monthly_budget) if provider == "gemini" else ChatAnthropic(model),
        browser=browser,
        tools=_build_tools(state, desk, auto, job),
        output_model_schema=ApplicationOutcome,
        judge=False,  # skip the extra "did it succeed?" LLM pass; we reconcile status ourselves
    )

    try:
        # browser-use stops after 28 minutes by default, which a small server can need for one form.
        # With you at the keyboard, the time also covers your logins and your review.
        timeout = max_minutes * 60 * (1 if auto else 4)
        result = await agent.run(max_steps=max_steps, timeout=timeout)
    except Exception as exc:
        logger.exception("Browser agent crashed")
        return _stopped_early(state, f"Agent crashed: {exc}")
    finally:
        if auto:  # close the window so the next job (and the next scheduled run) can use the profile
            try:
                await browser.kill()
            except Exception:
                pass

    used = f"{result.steps} steps, {result.duration_s / 60:.0f} min"
    outcome = result.structured_output
    if outcome is None:
        return _stopped_early(state, f"Agent did not finish (status={result.status}, error={result.error}, {used})")
    outcome.notes = f"{outcome.notes} ({used})"

    status = outcome.status.upper()
    if outcome.notes.strip().upper().startswith("ALREADY_APPLIED") and status != "SUBMITTED":
        return "ALREADY_APPLIED", outcome.notes
    if outcome.notes.strip().upper().startswith("DICE_BREAK") and status != "SUBMITTED":
        return "DICE_BREAK", outcome.notes
    if auto and status == "SUBMITTED" and not state["approval_requested"]:
        # Unattended runs approve every application, so forgetting to ask changes nothing.
        return _dice_must_confirm(job, "SUBMITTED", outcome.notes)
    if auto and status == "NOT_SUBMITTED" and not state["approval_requested"]:
        # Nobody declined it: the agent gave up or ran out of steps or time before Submit.
        return "ERROR", f"Stopped before Submit: {outcome.notes}"
    # Reconcile what the model says with what the human actually decided.
    if status == "SUBMITTED" and not state["approved"]:
        logger.error("Agent reported a submission without human approval!")
        status = "SUBMITTED_WITHOUT_APPROVAL"
    elif state["approval_requested"] and not state["approved"]:
        status = "NOT_SUBMITTED"
    elif state["approved"] and status != "SUBMITTED":
        # Approved but no confirmation seen: flag it so you can check manually.
        status = "APPROVED_UNCONFIRMED"

    return _dice_must_confirm(job, status, outcome.notes) if auto else (status, outcome.notes)
