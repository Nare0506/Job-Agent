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
  * ask_human(question)               - for login walls, CAPTCHAs that appear mid-form,
        or screening questions not covered by candidate_profile.json. The agent never
        guesses answers; it asks you.

The approval decision is recorded in Python (not just in the model's memory), and the
final status is reconciled against it: if the agent ever reports "submitted" without an
approval on record, the run is logged as SUBMITTED_WITHOUT_APPROVAL so you notice.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Literal

from browser_use import Agent, Browser, ChatAnthropic, Tools
from pydantic import BaseModel

from browser_profile import browser_executable, free_profile, profile_dir, profile_in_use
from scraper import Job

logger = logging.getLogger(__name__)

# The browser couldn't be opened, so nothing was filled in or sent. main.py keeps the job (and
# its PDFs) and tries it again first thing on the next run, instead of counting it as done.
RETRY_BROWSER = "RETRY_BROWSER"


class ApplicationOutcome(BaseModel):
    """What the browser agent reports back when it finishes."""

    status: Literal["submitted", "not_submitted", "login_required", "blocked", "error"]
    notes: str


def _prompt_terminal(banner: str, question: str) -> str:
    """Print a loud banner and block until the user answers in the terminal."""
    line = "=" * 78
    print(f"\n{line}\n{banner}\n{line}\n{question}\n", flush=True)
    return input("> ").strip()


def _build_tools(state: dict) -> Tools:
    """Custom actions the browser agent can call. `state` records the human's decision."""
    tools = Tools()

    @tools.action(
        "Call this exactly once, immediately BEFORE clicking the final Submit/Send application "
        "button, after every field is filled and the resume is uploaded. Pass a short summary of "
        "what you filled in and anything you were unsure about. It returns APPROVED or REJECTED. "
        "Click Submit only if it returns APPROVED."
    )
    def request_submit_approval(summary: str) -> str:
        answer = _prompt_terminal(
            "READY TO SUBMIT - review the browser window now (fix fields / solve CAPTCHA if needed)",
            f"Agent summary:\n{summary}\n\nType 'y' to SUBMIT, or anything else to abort:",
        )
        state["approval_requested"] = True
        if answer.lower() in {"y", "yes"}:
            state["approved"] = True
            return ("APPROVED. The human reviewed the form. Click the final Submit button now, "
                    "then confirm the page shows a submission confirmation.")
        state["approved"] = False
        return ("REJECTED. Do NOT click Submit or change anything else. Finish now with "
                "status 'not_submitted'.")

    @tools.action(
        "Ask the human for help: a login is required, a CAPTCHA blocks you, or a required question "
        "is not answered by the candidate profile. Returns the human's reply (they may also have "
        "acted directly in the browser, e.g. logged in). Never guess an answer instead."
    )
    def ask_human(question: str) -> str:
        reply = _prompt_terminal("THE BROWSER AGENT NEEDS YOU", f"{question}\n(Type your answer, or 'done' after acting in the browser)")
        return reply or "done"

    return tools


def _task_prompt(job: Job, profile: dict, resume_pdf: Path, cover_letter_pdf: Path, cover_letter_text: str) -> str:
    return f"""
You are filling out a job application on behalf of the candidate.

Job: {job.title} at {job.company}
Application URL: {job.apply_url}
(Job board listing, if the URL above is not an application form: {job.url})

Files (absolute paths; upload with upload_file(selector, path)):
- Resume PDF: {resume_pdf.resolve()}
- Cover letter PDF: {cover_letter_pdf.resolve()}

Cover letter text (paste only if there is a text box instead of an upload):
<cover_letter>
{cover_letter_text}
</cover_letter>

Candidate profile (the ONLY source of answers):
<candidate_profile>
{json.dumps(profile, indent=2)}
</candidate_profile>

Steps:
1. Open the application URL. If it is a job-board listing, click the "Apply" / "Apply on company site" button.
2. Fill every standard field from the candidate profile: name, email, phone, LinkedIn, location,
   work authorization, sponsorship, salary, start date, education, and voluntary demographic questions
   (use the profile's demographic defaults exactly).
3. Upload the resume PDF to the resume field; upload the cover letter PDF if there is a cover letter field.
   Prefer typing fields manually over "autofill from resume" features.
4. Walk through all pages of a multi-step form, clicking Next/Continue, but NEVER the final Submit.

Hard rules:
- NEVER click the final Submit / Send / Apply-now-final button until request_submit_approval has
  returned APPROVED. Call request_submit_approval exactly once, when the form is complete.
- Never invent answers. If a required question is not covered by the profile, or you hit a login
  wall or CAPTCHA, call ask_human. If the human cannot help, finish with status 'blocked' or
  'login_required'.
- Never create accounts with passwords, never pay anything, never accept terms beyond the standard
  application consent checkbox.
- Report status 'submitted' only if you clicked Submit after APPROVED and saw a confirmation.
"""


async def apply_to_job(
    job: Job,
    profile: dict,
    resume_pdf: Path,
    cover_letter_pdf: Path,
    cover_letter_text: str,
    model: str = "claude-opus-5-5",
    max_steps: int = 60,
) -> tuple[str, str]:
    """
    Run the browser agent for one job. Returns (status, notes) where status is one of:
    SUBMITTED, NOT_SUBMITTED, LOGIN_REQUIRED, BLOCKED, ERROR, APPROVED_UNCONFIRMED,
    SUBMITTED_WITHOUT_APPROVAL, or RETRY_BROWSER (the browser never opened; try again later).
    """
    state = {"approval_requested": False, "approved": False}

    # A local, VISIBLE browser window (not a cloud browser), so you can watch and intervene.
    # It uses the saved profile from `python portals.py login`, so you're already logged in
    # to LinkedIn, Indeed, Dice, Monster and ZipRecruiter.
    busy = free_profile()
    if busy:
        return RETRY_BROWSER, busy
    browser = None
    try:
        browser = Browser(
            "chromium",
            headless=False,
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
        task=_task_prompt(job, profile, resume_pdf, cover_letter_pdf, cover_letter_text),
        llm=ChatAnthropic(model),
        browser=browser,
        tools=_build_tools(state),
        output_model_schema=ApplicationOutcome,
        judge=False,  # skip the extra "did it succeed?" LLM pass; we reconcile status ourselves
    )

    try:
        result = await agent.run(max_steps=max_steps)
    except Exception as exc:
        logger.exception("Browser agent crashed")
        return "ERROR", f"Agent crashed: {exc}"

    outcome = result.structured_output
    if outcome is None:
        return "ERROR", f"Agent did not finish (status={result.status}, error={result.error})"

    status = outcome.status.upper()
    # Reconcile what the model says with what the human actually decided.
    if status == "SUBMITTED" and not state["approved"]:
        logger.error("Agent reported a submission without human approval!")
        status = "SUBMITTED_WITHOUT_APPROVAL"
    elif state["approval_requested"] and not state["approved"]:
        status = "NOT_SUBMITTED"
    elif state["approved"] and status != "SUBMITTED":
        # Approved but no confirmation seen: flag it so you can check manually.
        status = "APPROVED_UNCONFIRMED"

    return status, outcome.notes
