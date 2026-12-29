"""
main.py - Orchestrates the whole pipeline.

    scrape  ->  score (1-10)  ->  tailor + PDF (score >= threshold)  ->  browser apply (with
    human approval before Submit)  ->  log to applications_log.csv

Usage:
    python main.py                 # full run
    python main.py --dry-run       # scrape, score, tailor and render PDFs, but never open a browser
    python main.py --max-apps 2    # cap browser applications this run
    python main.py --yes           # don't ask "apply to this job?" before each browser session
                                   # (the Submit approval gate is ALWAYS on regardless)
    python main.py --hours-old 72  # search further back than config.json (e.g. to retry ERROR jobs)
    python main.py --auto          # nobody at the keyboard: the agent answers every question and
                                   # submits by itself (this is what the daily schedule runs)
    python main.py --tailor-only   # find jobs and tailor resumes only, never apply (the cloud server runs this)
    python main.py --tailor-only --email   # ...and email the new resumes to you
    python main.py --finish        # go through the jobs that needed you, one by one: the agent fills in
                                   # the form and waits while you log in or solve the CAPTCHA
    python main.py --report        # how many applications were submitted, per day and per run

If the browser can't be opened for a job (for example the "Log in to job sites" window still has
the saved profile open), nothing is sent: the job and its PDFs are kept in
pending_applications.json and tried again first thing on the next run.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import subprocess
import sys
import time
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

import anthropic
from dotenv import load_dotenv

import ai_costs
import alerts
import dice
import recruiters
import sites
from answers import fingerprint
from browser_profile import close_profile_browser, free_profile
from llm import FatalAIError, ai_busy, ai_config, browser_model, browser_models, make_backend, make_scoring_backend
import scraper
from scraper import Job, fetch_jobs
from tailor import (RESUME_FORMAT, Tailor, load_master_resume, master_application, render_cover_letter_pdf,
                    render_resume_pdf, resume_file_names, safe_filename)
from terminal import ask

try:
    from applier import AGENT_SAYS_SENT, RETRY_BROWSER, apply_to_job
except ImportError:  # browser-use isn't installed (a tailor-only server install)
    AGENT_SAYS_SENT, RETRY_BROWSER, apply_to_job = "The browser agent says", "RETRY_BROWSER", None

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
LOG_PATH = BASE_DIR / "applications_log.csv"
PENDING_PATH = BASE_DIR / "pending_applications.json"
QUEUE_PATH = BASE_DIR / "job_queue.json"
LOG_FIELDS = sites.LOG_FIELDS
RUNS_PATH = BASE_DIR / "runs_log.csv"
RUN_FIELDS = ["Started", "Finished", "Label", "Mode", "New Jobs", "Duplicates Skipped", "Low Score",
              "Tailored", "Submitted", "Needs You", "Errors", "Submitted Jobs", "Result"]
SUBMITTED_STATUSES = {"SUBMITTED", "APPROVED_UNCONFIRMED"}
APPLY_YOURSELF = "APPLY_YOURSELF"   # resume ready, but the job's site is one where you send the application (sites.py)
SKIPPED_SITE = "SKIPPED_SITE"       # the same kind of job, left out
NEEDS_YOU_STATUSES = {APPLY_YOURSELF, "BLOCKED", "LOGIN_REQUIRED", "NOT_SUBMITTED", "SUBMITTED_WITHOUT_APPROVAL"}

logger = logging.getLogger("job_agent")


# --------------------------------------------------------------------------------------
# Tracking
# --------------------------------------------------------------------------------------
def _upgrade_log_header() -> None:
    """Older logs have fewer columns. Rewrite them once with the current header."""
    with LOG_PATH.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames == LOG_FIELDS:
            return
        rows = list(reader)
    tmp = LOG_PATH.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=LOG_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            if not row.get("Site"):
                row["Site"] = sites.site_key(row.get("URL", ""))
            writer.writerow(row)
    tmp.replace(LOG_PATH)


RUN_COUNTS: Counter = Counter()
RUN_SUBMITTED: list[str] = []
RUN_TAILORED: list[dict] = []   # every job this run made a resume for, with its outcome, for the --email summary


def log_application(job: Job, score: int | str, status: str, notes: str = "") -> None:
    """Append one row to applications_log.csv (creates the file with a header on first use)."""
    RUN_COUNTS[status] += 1
    if status == "SKIPPED_LOW_SCORE" and notes.startswith(scraper.JUNIOR_NOTE):
        RUN_COUNTS["_junior"] += 1
    if status in SUBMITTED_STATUSES:
        RUN_SUBMITTED.append(f"{job.company} - {job.title}")
    new_file = not LOG_PATH.exists()
    if not new_file:
        _upgrade_log_header()
    with LOG_PATH.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        if new_file:
            writer.writeheader()
        writer.writerow({
            "Date": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "Company": job.company,
            "Title": job.title,
            "URL": job.url,
            "Match Score": score,
            "Status": status,
            "Notes": notes.replace("\n", " ")[:2000],
            "Site": sites.site_key(job.url, job.site),
            "Apply URL": job.apply_url or job.url,
        })
    logger.info("Logged: %s @ %s -> %s", job.title, job.company, status)


# --------------------------------------------------------------------------------------
# Jobs whose browser never opened, kept to try again on the next run
# --------------------------------------------------------------------------------------
def load_pending() -> list[dict]:
    try:
        items = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []
    keep = []
    for item in items if isinstance(items, list) else []:
        try:
            item["job_obj"] = Job(**item["job"])
        except Exception:
            continue
        if Path(item.get("resume_pdf", "")).is_file() and Path(item.get("cover_pdf", "")).is_file():
            keep.append(item)
    return keep


def save_pending(items: list[dict]) -> None:
    clean = [{k: v for k, v in item.items() if k != "job_obj"} for item in items]
    if not clean:
        PENDING_PATH.unlink(missing_ok=True)
        return
    PENDING_PATH.write_text(json.dumps(clean, indent=2), encoding="utf-8")


def remember_pending(job: Job, score: int, reasoning: str, resume_pdf: Path, cover_pdf: Path, cover_text: str,
                     made_from: str = "", needs_agent: bool = False) -> None:
    items = [i for i in load_pending() if i["job_obj"].key != job.key]
    items.append({
        "job": asdict(job), "score": score, "reasoning": reasoning,
        "resume_pdf": str(resume_pdf), "cover_pdf": str(cover_pdf), "cover_letter": cover_text,
        "added": datetime.now().strftime("%Y-%m-%d %H:%M"), "made_from": made_from,
        **({"needs_agent": True} if needs_agent else {}),
    })
    save_pending(items)


def forget_pending(job: Job) -> None:
    items = load_pending()
    remaining = [i for i in items if i["job_obj"].key != job.key]
    if len(remaining) != len(items):
        save_pending(remaining)


# --------------------------------------------------------------------------------------
# Matching jobs that no run has applied to yet
# --------------------------------------------------------------------------------------
QUEUE_DAYS = 7   # older listings are usually closed


def load_queue() -> list[dict]:
    try:
        items = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []
    oldest = (datetime.now() - timedelta(days=QUEUE_DAYS)).strftime("%Y-%m-%d %H:%M")
    keep = []
    for item in items if isinstance(items, list) else []:
        try:
            item["job_obj"] = Job(**item.pop("job"))
        except Exception:
            continue
        if item.get("added", "") >= oldest:
            keep.append(item)
    return keep


def save_queue(items: list[dict]) -> None:
    clean = [{"job": asdict(i["job_obj"]), **{k: v for k, v in i.items() if k != "job_obj"}} for i in items]
    tmp = QUEUE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, indent=1), encoding="utf-8")
    tmp.replace(QUEUE_PATH)


def mark_applied(company: str) -> int:
    """You sent an application by hand: note it, so that no run applies to that job again. Returns how many jobs."""
    queue, pending = load_queue(), load_pending()
    found = {i["job_obj"].key: i for i in [*queue, *pending] if company.strip().lower() in f"{i['job_obj'].company} {i['job_obj'].title}".lower()}
    if not found and LOG_PATH.exists():
        with LOG_PATH.open(newline="", encoding="utf-8") as f:
            rows = [r for r in csv.DictReader(f) if company.strip().lower() in f"{r['Company']} {r['Title']}".lower()]
        if rows and rows[-1]["Status"] in SUBMITTED_STATUSES:
            print(f"Already noted: {rows[-1]['Title']} @ {rows[-1]['Company']} was submitted.")
            return 1
        ready = [r for r in latest_rows() if r.get("Status") == APPLY_YOURSELF
                 and company.strip().lower() in f"{r['Company']} {r['Title']}".lower()]
        if len(ready) > 1:
            print(f"{len(ready)} jobs match \"{company}\". Type more of the name.")
            for r in ready:
                print(f"   {r['Company']} - {r['Title']}")
            return 0
        if ready:
            r = ready[0]
            pdf = (r.get("Notes") or "").split(" | ")[0]
            log_application(Job(title=r["Title"], company=r["Company"], location="", url=r["URL"],
                                apply_url=r.get("Apply URL") or r["URL"], description="", site=r.get("Site") or "", date_posted=""),
                            r.get("Match Score") or "", "SUBMITTED",
                            f"{pdf} | You submitted it by hand" if pdf.startswith("PDF: ") else "You submitted it by hand")
            print(f"Noted as submitted by you: {r['Title']} @ {r['Company']}")
            return 1
    if len(found) != 1:
        print(f"{len(found)} waiting jobs match \"{company}\"." + (" Type more of the name." if found else ""))
        for i in found.values():
            print(f"   {i['job_obj'].company} - {i['job_obj'].title}")
        return 0
    (key, item), = found.items()
    log_application(item["job_obj"], item["score"] if item["score"] is not None else "", "SUBMITTED", "You submitted it by hand")
    save_queue([i for i in queue if i["job_obj"].key != key])
    save_pending([i for i in pending if i["job_obj"].key != key])
    print(f"Noted as submitted by you: {item['job_obj'].title} @ {item['job_obj'].company}")
    return 1


def drop_old_resume_work(resume_print: str, full_print: str) -> int:
    """After the master resume (or, for PDFs, the profile) changed: score queued jobs again, and put jobs whose PDFs
    were made from the old one back in the queue so that new PDFs are made. Returns how many jobs that affects."""
    queue, pending = load_queue(), load_pending()
    old = [i for i in queue if i["score"] is not None and i.get("made_from") != resume_print]
    for item in old:
        item["score"], item["reasoning"] = None, ""
    stale = [i for i in pending if i.get("made_from") != full_print]
    known = {i["job_obj"].key for i in queue}
    queue += [{"job_obj": i["job_obj"], "score": None, "reasoning": "", "added": datetime.now().strftime("%Y-%m-%d %H:%M")}
              for i in stale if i["job_obj"].key not in known]
    if old or stale:
        save_queue(queue)
        save_pending([i for i in pending if i not in stale])
    return len(old) + len(stale)


# --------------------------------------------------------------------------------------
# Jobs that stopped at something only a person can do (python main.py --finish)
# --------------------------------------------------------------------------------------
FINISH_STATUSES = {"BLOCKED", "LOGIN_REQUIRED", "NOT_SUBMITTED"}
DETAILS_FILE = "job.json"   # next to the job's PDFs


def latest_rows() -> list[dict]:
    """The newest log row of each job, oldest first."""
    latest: dict[str, dict] = {}
    if LOG_PATH.exists():
        with LOG_PATH.open(newline="", encoding="utf-8") as f:
            for i, row in enumerate(csv.DictReader(f)):
                key = (row.get("URL") or "").strip().lower() or f"row-{i}"
                latest.pop(key, None)
                latest[key] = row
    return list(latest.values())


def error_count(job: Job) -> int:
    if not LOG_PATH.exists():
        return 0
    with LOG_PATH.open(newline="", encoding="utf-8") as f:
        return sum(1 for r in csv.DictReader(f) if (r.get("URL") or "").strip().lower() == job.key
                   and (r.get("Status") or "").upper() == "ERROR" and "PDF: " in (r.get("Notes") or ""))


def load_unfinished_by_hand() -> list[dict]:
    """Jobs whose latest status needs a person and whose resume still exists, newest first."""
    items = []
    for row in reversed(latest_rows()):
        if (row.get("Status") or "").upper() not in FINISH_STATUSES:
            continue
        rel, reason, happened = sites.split_notes(row.get("Notes") or "")
        resume = OUTPUT_DIR / rel
        if "/" not in rel or not resume.is_file():   # one folder per job
            continue
        try:
            details = json.loads((resume.parent / DETAILS_FILE).read_text(encoding="utf-8"))
            job, cover_text = Job(**details["job"]), details["cover_letter"]
            made_from = details.get("made_from", "")
        except Exception:   # logged before the details were saved: the log has enough to apply
            job = Job(title=row.get("Title", ""), company=row.get("Company", ""), location="", url=row.get("URL", ""),
                      apply_url=row.get("Apply URL") or row.get("URL", ""), description="", site=row.get("Site") or "", date_posted="")
            cover_text = made_from = ""
        cover = next((p for p in sorted(resume.parent.glob("*.pdf")) if p != resume), None)
        if cover is None:
            continue
        score = row.get("Match Score") or ""
        items.append({"job": job, "score": int(score) if score.isdigit() else score, "reasoning": reason,
                      "resume_pdf": resume, "cover_pdf": cover, "cover_letter": cover_text,
                      "status": row["Status"], "happened": happened, "made_from": made_from})
    return items


def full_description(job: Job) -> str:
    """The job's text, fetched again from Dice for jobs logged before it was saved. "" if that isn't possible."""
    if job.description:
        return job.description
    guid = job.url.rstrip("/").rsplit("/", 1)[-1]
    if "dice.com/job-detail/" not in job.url:
        return ""
    try:
        return dice.DiceClient().description(guid)
    except dice.DiceError as exc:
        logger.warning("No Dice description for '%s': %s", job.title, exc)
        return ""


def mark_not_sent(company: str) -> int:
    """You checked on the site that an unconfirmed application did not go through: put the job back in the queue."""
    rows = [r for r in latest_rows() if r.get("Status") == "APPROVED_UNCONFIRMED"
            and company.strip().lower() in f"{r['Company']} {r['Title']}".lower()]
    if not rows:
        print(f'No unconfirmed application matches "{company}".')
        return 0
    queue = load_queue()
    for r in rows:
        job = Job(title=r["Title"], company=r["Company"], location="", url=r["URL"], apply_url=r.get("Apply URL") or r["URL"],
                  description="", site=r.get("Site") or "", date_posted="")
        job.description = full_description(job)
        if not job.description:
            print(f"The text of this job could not be loaded, so it was left as it is: {job.title} @ {job.company}")
            continue
        log_application(job, r.get("Match Score") or "", "NOT_SENT", "You checked: it did not go through. Back in the queue.")
        queue.append({"job_obj": job, "score": None, "reasoning": "", "added": datetime.now().strftime("%Y-%m-%d %H:%M")})
        print(f"Back in the queue: {job.title} @ {job.company}")
    save_queue(queue)
    return len(rows)


async def finish_jobs(args: argparse.Namespace, config: dict, profile: dict, tailor: Tailor) -> int:
    items = load_unfinished_by_hand()
    if not items:
        print("No job is waiting for you.")
        return 0
    print(f"\n{len(items)} job(s) stopped at something only you can do. The agent fills in each form again and asks "
          "you when it needs a login or a CAPTCHA. Do that in the browser window, then type done.")
    done = 0
    for i, item in enumerate(items, 1):
        if args.max_apps and done >= args.max_apps:
            break
        job = item["job"]
        print(f"\n[{i}/{len(items)}] {job.title} @ {job.company}\n   Stopped last time: {item['status']} - "
              f"{item['happened'] or 'no reason recorded'}")
        if item["made_from"] != config["_full_print"]:
            job.description = full_description(job)
            if not job.description:
                print("   Its resume was made from your old master resume, and the job's text is gone, so a new one "
                      f"can't be made. Apply by hand if you still want it: {job.apply_url}")
                continue
            print("   Making a new resume, because the old one came from an earlier master resume or profile.")
            done += await tailor_and_apply(job, item["score"], "", tailor, args, config, profile)
            continue
        done += await apply_step(job, item["score"], item["reasoning"], item["resume_pdf"], item["cover_pdf"],
                                 item["cover_letter"], args, config, profile)
    return 0


def load_json(name: str) -> dict:
    path = BASE_DIR / name
    if not path.exists():
        hint = f" (copy {name.replace('.json', '.example.json')} to {name} and fill it in)" if name == "candidate_profile.json" else ""
        raise FileNotFoundError(f"Missing {name} in {BASE_DIR}{hint}")
    return json.loads(path.read_text(encoding="utf-8"))


# The AI can't be used at all right now (no credits, bad key, free quota used up), so stop the run.
FatalAPIError = FatalAIError


def quota_used_up(text: str) -> bool:
    low = (text or "").lower()
    return "resource_exhausted" in low or ("429" in low and "quota" in low)


def fatal_api_reason(exc: Exception) -> str | None:
    """Return a human-readable reason if this error will fail every job, else None."""
    text = str(exc)
    if isinstance(exc, FatalAIError):
        return text
    if isinstance(exc, anthropic.BadRequestError) and "credit balance" in text.lower():
        return ("Your Anthropic API credit balance is too low. Add credits under Plans & Billing in the Claude "
                'Console, or switch to the free Gemini tier: set "ai": {"provider": "gemini"} in config.json.')
    if isinstance(exc, anthropic.AuthenticationError):
        return "The Anthropic API key was rejected. Check ANTHROPIC_API_KEY in .env."
    if isinstance(exc, anthropic.PermissionDeniedError):
        return f"The Anthropic API refused access: {text}"
    return None


# --------------------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------------------
# Something is wrong with the AI itself, not with one job: stop instead of failing every job.
MAX_SCORING_FAILURES = 3


class StopRun(Exception):
    """Stop the run early: the user typed q (code 0), or the browser can't be opened (code 2)."""

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


def is_dice(job: Job) -> bool:
    return sites.site_key(job.url, job.site) == "dice"


def dice_waits() -> bool:
    """Dice asked for a break or a login, or stopped confirming: leave its jobs for the next run."""
    return bool(RUN_COUNTS["_dice_break"] or RUN_COUNTS["_dice_signed_out"]) or RUN_COUNTS["_unconfirmed"] >= MAX_UNCONFIRMED


LAST_DICE: list[float] = []   # when this run last sent an application on Dice


MIN_PAUSE_TO_USE = 60   # seconds of Dice's pause that are worth starting an application elsewhere


class AgentUnavailable(FatalAIError):
    """The browser agent's AI models are used up or overloaded. Work that doesn't need the agent can go on."""


def dice_pause_left(config: dict) -> float:
    """Seconds until the next application on Dice."""
    minutes = float(config.get("dice", {}).get("minutes_between_applications", 4))
    return max(LAST_DICE[-1] + minutes * 60 - time.time(), 0) if LAST_DICE else 0


async def dice_pace(config: dict) -> None:
    """Dice limits how fast one person can apply, so leave a few minutes between two applications."""
    if (wait := dice_pause_left(config)) > 0:
        print(f"   Waiting {wait / 60:.1f} minutes: Dice limits how fast you can apply.", flush=True)
        await asyncio.sleep(wait)


def skips_site(job: Job, config: dict) -> str:
    """The site's name if this job can only be sent inside LinkedIn, Indeed or Monster and is left out, else "".
    config.json "applier"."site_only_jobs": "skip" (default), or "hand_over" to get a resume and send it yourself."""
    if config["applier"].get("site_only_jobs", "skip") == "hand_over":
        return ""
    return sites.apply_yourself(job.url, job.apply_url)


def hands_over_dice(config: dict) -> bool:
    """config.json "applier"."dice_submit": "auto" (default), or "hand_over": the agent never opens Dice's site, and you
    send the applications yourself. Dice's terms don't allow robots that it hasn't approved."""
    return config["applier"].get("dice_submit", "auto") == "hand_over"


def log_skipped_site(job: Job, score: int | str | None, board: str) -> None:
    RUN_COUNTS[f"_only_on_{board}"] += 1
    log_application(job, "" if score is None else score, SKIPPED_SITE,
                    f"Can only be sent inside {board}, which doesn't allow bots. Not applied.")


async def apply_step(job: Job, score: int, reasoning: str, resume_pdf: Path, cover_pdf: Path, cover_text: str,
                     args: argparse.Namespace, config: dict, profile: dict, needs_agent: bool = False) -> bool:
    """Ask (unless --yes), then open the browser and apply. Returns True if the job counts toward the run's maximum:
    a browser session ran, or it was handed to you because its site is one where the agent doesn't apply.

    Unattended, a Dice job first gets the form script only. If that can't do it, the job is saved and comes back
    with needs_agent=True after all other Dice jobs, because the browser agent can use up the day's AI requests."""
    info = sites.describe(job.url, job.apply_url, job.site)
    print(f"   Site: {info['hint']}")
    try:
        rel = resume_pdf.resolve().relative_to(OUTPUT_DIR.resolve()).as_posix()
    except ValueError:
        rel = resume_pdf.name
    pdf_note = f"PDF: {rel} | Reason: {reasoning}"
    if board := skips_site(job, config):
        forget_pending(job)
        log_skipped_site(job, score, board)
        return False
    if board := sites.apply_yourself(job.url, job.apply_url) or ("Dice" if is_dice(job) and hands_over_dice(config) else ""):
        notes = f"Resume ready. Apply on {board} yourself: {job.apply_url or job.url}"
        print(f"   {notes}")
        forget_pending(job)
        log_application(job, score, APPLY_YOURSELF, f"{pdf_note} | {notes}")
        RUN_TAILORED.append({"job": job, "score": score, "reasoning": reasoning, "resume_pdf": resume_pdf,
                             "cover_pdf": cover_pdf, "status": APPLY_YOURSELF, "notes": notes})
        return True
    if not (args.yes or args.auto):
        choice = ask("   Open browser and apply? Review the PDFs first. [y/N/q]: ").lower()
        if choice == "q":
            raise StopRun("You chose to stop.")
        if choice not in {"y", "yes"}:
            forget_pending(job)
            log_application(job, score, "SKIPPED_BY_USER", pdf_note)
            return False

    # The agent pauses for your terminal approval before Submit (unless --auto).
    provider, model = browser_model(config)
    ai_costs.current_job = f"{job.company} - {job.title}"
    if args.auto and is_dice(job):
        await dice_pace(config)
    status, notes = await apply_to_job(
        job, profile, resume_pdf, cover_pdf, cover_text,
        model=model, max_steps=config["applier"].get("max_steps", 90),
        monthly_budget=float(ai_config(config)["monthly_budget_usd"]),
        use_dice_form=bool(config["applier"].get("use_dice_form", True)) and not needs_agent,
        form_only=args.auto and is_dice(job) and not needs_agent and bool(config["applier"].get("use_dice_form", True)),
        max_minutes=float(config["applier"].get("max_minutes", 50)),
        master_resume=config["_master_resume"],
        answer_model=config["applier"].get("answer_model") or "claude-opus-5-5",
        auto=args.auto,
        provider=provider,
        answer_backend=config.get("_backend"),
        headless=bool(config["applier"].get("headless", False)),
        fallback_models=browser_models(config)[1:] if provider == "gemini" else None,
    )
    print(f"   Result: {status} - {notes}")
    if is_dice(job) and status in SUBMITTED_STATUSES:
        LAST_DICE.append(time.time())
    if status == "FORM_NOT_KNOWN":
        remember_pending(job, score, reasoning, resume_pdf, cover_pdf, cover_text, config["_full_print"], needs_agent=True)
        print("   The browser agent tries this one after the other Dice jobs.")
        return False
    if args.auto and is_dice(job) and status == "LOGIN_REQUIRED" and notes.startswith("Dice asks you to log in"):
        # The same would happen to every other Dice job, so they all wait until you have signed in.
        remember_pending(job, score, reasoning, resume_pdf, cover_pdf, cover_text, config["_full_print"])
        RUN_COUNTS["_dice_signed_out"] = 1
        print("   Dice signed the agent out. Its jobs wait for the next run.")
        return False
    if status == "DICE_BREAK":
        remember_pending(job, score, reasoning, resume_pdf, cover_pdf, cover_text, config["_full_print"])
        RUN_COUNTS["_dice_break"] = 1
        if not args.auto:
            raise StopRun("Dice asks you to take a short break from applying. Nothing was sent. The job is saved and is "
                          "tried again first on the next run; wait a few hours before you start one.", code=2)
        print("   Its other jobs wait for the next run.")
        return False
    if status == "ERROR" and quota_used_up(notes):
        # The free AI quota ran out mid-application: nothing was submitted, so try this job again next run.
        remember_pending(job, score, reasoning, resume_pdf, cover_pdf, cover_text,
                         config["_full_print"])
        raise AgentUnavailable("The Gemini free tier's limit (and the paid key's, if you have one) was reached while "
                           "filling in an application. "
                           "That job and the rest that need the browser agent are tried again on the next run.")
    if status == "ERROR" and ai_busy(notes):
        # Every model stayed overloaded. Nothing was submitted: keep the job and its PDFs for the next run.
        remember_pending(job, score, reasoning, resume_pdf, cover_pdf, cover_text,
                         config["_full_print"])
        raise AgentUnavailable("Gemini is overloaded right now, so the application could not be finished. Nothing was "
                           "submitted. The job is saved and is tried again first on the next run.")
    if status == RETRY_BROWSER:
        remember_pending(job, score, reasoning, resume_pdf, cover_pdf, cover_text,
                         config["_full_print"])
        log_application(job, score, status, f"{pdf_note} | Nothing was sent. Will try again on the next run. {notes}")
        RUN_COUNTS["_not_opened"] += 1
        if args.auto and RUN_COUNTS["_not_opened"] < MAX_NOT_OPENED:   # a slow server can manage the next one
            return False
        raise StopRun(f"The browser could not be opened, so nothing was sent.\n{notes}\n"
                      "This job and its PDFs are saved and will be tried again first on the next run.", code=2)
    RUN_COUNTS["_not_opened"] = 0
    if is_dice(job) and not notes.startswith(AGENT_SAYS_SENT):   # that one says nothing about Dice's Submit
        RUN_COUNTS["_unconfirmed"] = RUN_COUNTS["_unconfirmed"] + 1 if status == "APPROVED_UNCONFIRMED" else 0
        if args.auto and RUN_COUNTS["_unconfirmed"] == MAX_UNCONFIRMED:
            print(f"   Dice did not confirm {MAX_UNCONFIRMED} applications in a row. Its other jobs wait for the next run.")
    if status == "ERROR" and error_count(job) == 0:
        # A crash or a run out of steps, before Submit was approved: worth one more try.
        remember_pending(job, score, reasoning, resume_pdf, cover_pdf, cover_text,
                         config["_full_print"])
        notes += " | Tried again on the next run."
    else:
        forget_pending(job)
        if status == "ERROR":   # the second time: leave it for --finish instead of trying forever
            status = "NOT_SUBMITTED"
    if status in FINISH_STATUSES and resume_pdf.parent != OUTPUT_DIR:
        (resume_pdf.parent / DETAILS_FILE).write_text(
            json.dumps({"job": asdict(job), "cover_letter": cover_text, "made_from": config["_full_print"]}, indent=2), encoding="utf-8")
    log_application(job, score, status, f"{pdf_note} | {notes}")
    RUN_TAILORED.append({"job": job, "score": score, "reasoning": reasoning, "resume_pdf": resume_pdf,
                         "cover_pdf": cover_pdf, "status": status, "notes": notes})
    return True


class Scorer:
    """Scores jobs one by one, logs the poor matches, and stops the run when the AI itself is failing."""

    def __init__(self, tailor: Tailor, min_score: int, dice_min_score: int | None = None, extra_min_score: int | None = None):
        self.tailor, self.min_score, self.failures = tailor, min_score, 0
        self.dice_min_score = min_score if dice_min_score is None else dice_min_score
        self.extra_min_score = min_score if extra_min_score is None else extra_min_score

    def score(self, job: Job, label: str):
        """The FitScore of a job worth applying to, or None (then it is logged)."""
        ai_costs.current_job = f"{job.company} - {job.title}"
        if why := scraper.junior_reason(job):   # no AI request needed
            log_application(job, "", "SKIPPED_LOW_SCORE", f"{scraper.JUNIOR_NOTE}: {why}")
            return None
        print(f"\n{label} {job.title} @ {job.company} ({job.location}) - from {sites.site_name(sites.site_key(job.url, job.site))}")
        try:
            fit = self.tailor.score_job(job)
        except Exception as exc:
            if reason := fatal_api_reason(exc):
                raise FatalAPIError(reason) from exc  # not logged, so the job is retried next run
            logger.warning("Scoring failed: %s", exc)
            self.failures += 1
            if self.failures >= MAX_SCORING_FAILURES:
                raise FatalAPIError(f"The AI failed on {self.failures} jobs in a row. Last error: "
                                    f"{type(exc).__name__}: {' '.join(str(exc).split())[:400]}") from exc
            log_application(job, "", "ERROR", f"Scoring failed: {exc}")
            return None
        self.failures = 0
        print(f"   Match score: {fit.score}/10 - {fit.reasoning}")
        if fit.entry_level_or_low_paid:
            print(f"   Skipped: {scraper.JUNIOR_NOTE.lower()} job")
            log_application(job, fit.score, "SKIPPED_LOW_SCORE", f"{scraper.JUNIOR_NOTE}: {fit.reasoning}")
            return None
        if job.extra and fit.score < self.extra_min_score:
            log_application(job, fit.score, "SKIPPED_LOW_SCORE", f"{scraper.EXTRA_NOTE}: {fit.reasoning}")
            return None
        if fit.score < (self.dice_min_score if sites.site_key(job.url, job.site) == "dice" else self.min_score):
            log_application(job, fit.score, "SKIPPED_LOW_SCORE", fit.reasoning)
            return None
        return fit


async def tailor_and_apply(job: Job, score: int, reasoning: str, tailor: Tailor, args: argparse.Namespace, config: dict,
                           profile: dict) -> bool:
    """Make the resume and cover letter, then (unless it's a dry run) apply. True if a browser session ran."""
    if board := skips_site(job, config):   # no AI requests for a job that isn't sent
        log_skipped_site(job, score, board)
        return False
    ai_costs.current_job = f"{job.company} - {job.title}"
    resume_name, cover_name = resume_file_names(profile, config)
    target = int(config["tailoring"].get("target_resume_score", 8))
    try:
        tailored, check = tailor.tailor_to_target(job, profile["personal"]["full_name"], target,
                                                  int(config["tailoring"].get("max_revisions", 2)))
        # One folder per job; the files inside keep the same plain name for every job.
        folder = OUTPUT_DIR / safe_filename(datetime.now().strftime("%Y-%m-%d"), job.company, job.title)
        folder.mkdir(parents=True, exist_ok=True)
        resume_pdf = render_resume_pdf(tailored, profile, folder / resume_name)
        cover_pdf = render_cover_letter_pdf(tailored, job, profile, folder / cover_name)
    except Exception as exc:
        if reason := fatal_api_reason(exc):
            raise FatalAPIError(reason) from exc
        logger.warning("Tailoring failed: %s", exc)
        log_application(job, score, "ERROR", f"Tailoring failed: {exc}")
        return False
    if check:
        lacking = f" Not in your resume: {', '.join(check.lacking[:5])}." if check.score < target and check.lacking else ""
        print(f"   Resume score: {check.score}/10 for this job.{lacking}")
        reasoning = f"Tailored resume {check.score}/10.{lacking} {reasoning}"
    print(f"   Resume:       {resume_pdf}\n   Cover letter: {cover_pdf}")
    if args.dry_run:
        print(f"   Site: {sites.describe(job.url, job.apply_url, job.site)['hint']}")
        rel = resume_pdf.relative_to(OUTPUT_DIR).as_posix()
        log_application(job, score, "TAILORED_DRY_RUN", f"PDF: {rel} | Reason: {reasoning}")
        RUN_TAILORED.append({"job": job, "score": score, "reasoning": reasoning,
                             "resume_pdf": resume_pdf, "cover_pdf": cover_pdf, "status": "TAILORED"})
        return False
    return await apply_step(job, score, reasoning, resume_pdf, cover_pdf, tailored.cover_letter, args, config, profile)


MAX_NOT_OPENED = 3    # in a row: then the browser won't open for the other jobs either
MAX_UNCONFIRMED = 3   # in a row: then something is wrong with Submit, and the other jobs are better kept


async def retry_pending(items: list[dict], room: int, args: argparse.Namespace, config: dict, profile: dict) -> int:
    """Apply to saved jobs whose PDFs are already made. Returns how many browser sessions ran."""
    applied = 0
    if items:
        print(f"\nRetrying {len(items)} job(s) that could not be finished before.")
    for item in items:
        if applied >= room:
            break
        job = item["job_obj"]
        if is_dice(job) and dice_waits():
            continue
        print(f"\n[retry] {job.title} @ {job.company} ({job.location})")
        print(f"   Match score: {item['score']}/10 (from {item['added']})")
        print(f"   Resume:       {item['resume_pdf']}\n   Cover letter: {item['cover_pdf']}")
        applied += await apply_step(job, item["score"], item["reasoning"], Path(item["resume_pdf"]), Path(item["cover_pdf"]),
                                    item["cover_letter"], args, config, profile, bool(item.get("needs_agent")))
    return applied


async def run_same_resume(args: argparse.Namespace, config: dict, profile: dict) -> int:
    """
    One unattended run for Dice only that sends the master resume as it is to every matching job. Only the script
    fills in forms, so the AI is asked nothing but form questions. A form that needs more than the script stays
    in the queue for the next normal run, which tailors a resume and can use the browser agent.
    """
    resume_name, _ = resume_file_names(profile, config)
    folder = OUTPUT_DIR / safe_filename(datetime.now().strftime("%Y-%m-%d"), "Master Resume")
    folder.mkdir(parents=True, exist_ok=True)
    resume_pdf = render_resume_pdf(master_application(config["_master_resume"]), profile, folder / resume_name)
    print(f"Every job in this run gets the master resume: {resume_pdf}")

    on_dice = lambda job: sites.site_key(job.url, job.site) == "dice"
    queue = load_queue()
    known = {i["job_obj"].key for i in queue}
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    fresh = [i["job_obj"] for i in load_pending() if on_dice(i["job_obj"])]
    names = {j.identity for j in [*(i["job_obj"] for i in queue), *fresh] if j.identity}
    found = fetch_jobs({**config["search"], "sites": ["dice"]}, LOG_PATH, {**config.get("dice", {}), "extra_search_terms": []})
    RUN_COUNTS["_new"] = len(found)
    fresh += [j for j in found if j.identity not in names]
    queue += [{"job_obj": j, "score": None, "reasoning": "", "added": now} for j in fresh if j.key not in known]
    save_queue(queue)

    todo = [i for i in queue if on_dice(i["job_obj"]) and not i["job_obj"].extra]   # an extra job must be scored first
    most, applied, unconfirmed, not_opened, left = args.max_apps or 100, 0, 0, 0, 0
    print(f"{len(todo)} Dice job(s) to apply to.")
    for n, item in enumerate(todo, 1):
        job = item["job_obj"]
        if applied >= most:
            print(f"\nReached max applications for this run ({most}).")
            break
        print(f"\n[{n}/{len(todo)}] {job.title} @ {job.company} ({job.location})", flush=True)
        if why := scraper.junior_reason(job):
            print(f"   Skipped: {why}")
            status, notes = "SKIPPED_LOW_SCORE", f"{scraper.JUNIOR_NOTE}: {why}"
        else:
            ai_costs.current_job = f"{job.company} - {job.title}"
            await dice_pace(config)
            status, notes = await apply_to_job(
                job, profile, resume_pdf, None, "", master_resume=config["_master_resume"], auto=True,
                answer_backend=config["_backend"], headless=bool(config["applier"].get("headless", False)), form_only=True)
            print(f"   Result: {status} - {notes}", flush=True)
            if status in SUBMITTED_STATUSES:
                LAST_DICE.append(time.time())
            if status == "DICE_BREAK":
                raise StopRun("Dice asks you to take a short break from applying. The jobs that are left stay in the "
                              "queue for the next run.", code=0)
            not_opened = not_opened + 1 if status == RETRY_BROWSER else 0
            if status == RETRY_BROWSER and not_opened < MAX_NOT_OPENED:   # it stays in the queue
                left += 1
                continue
            if status in {"LOGIN_REQUIRED", RETRY_BROWSER}:   # the same would happen to every other job
                raise StopRun(f"{notes}\nThe jobs that are left stay in the queue.", code=2)
            if status == "FORM_NOT_KNOWN":
                left += 1
                continue
            applied += 1
        log_application(job, item["score"] if item["score"] is not None else "", status,
                        notes if status == "SKIPPED_LOW_SCORE" else f"Master resume, not tailored | {notes}")
        forget_pending(job)
        queue.remove(item)
        save_queue(queue)
        unconfirmed = unconfirmed + 1 if status == "APPROVED_UNCONFIRMED" else 0
        if unconfirmed >= MAX_UNCONFIRMED:
            raise StopRun(f"Dice did not confirm {unconfirmed} applications in a row, so this run stops. See "
                          "logs/dice_form.log. The jobs that are left stay in the queue.", code=2)
    print(f"\nDone. {left} job(s) could not be done by the form script and wait for the next normal run.")
    return 0


async def run(args: argparse.Namespace) -> int:
    config = load_json("config.json")
    profile = load_json("candidate_profile.json")
    config["_master_resume"] = load_master_resume(BASE_DIR)
    config["_resume_print"] = fingerprint(config["_master_resume"])
    config["_full_print"] = fingerprint(config["_master_resume"], profile, RESUME_FORMAT)
    ai = ai_config(config)
    config["_backend"] = make_backend(config)  # shared by tailoring and question answers (one rate limit)
    tailor = Tailor(config["_master_resume"], backend=config["_backend"], scoring_backend=make_scoring_backend(config))
    print(f"AI: {ai['provider'].title()} "
          f"({ai['claude_model'] if ai['provider'] == 'claude' else ai['gemini_model']})")
    min_score = config["tailoring"].get("min_match_score", 7)
    max_apps = args.max_apps or (args.auto and config.get("schedule", {}).get("max_applications_per_run")) \
        or config["applier"].get("max_applications_per_run", 5)
    OUTPUT_DIR.mkdir(exist_ok=True)
    if args.hours_old:
        config["search"]["hours_old"] = args.hours_old
        config.get("dice", {}).pop("hours_old", None)  # the override covers Dice too

    applied = 0
    run_started = datetime.now()
    try:
        if not args.dry_run:
            if apply_to_job is None:
                raise StopRun("Applying needs browser-use (pip install -r requirements.txt). "
                              "To only tailor resumes, run: python main.py --tailor-only", code=2)
            # Check the browser before anything costs API credits.
            busy = free_profile()
            if busy:
                raise StopRun(busy, code=2)
            if args.finish:
                return await finish_jobs(args, config, profile, tailor)
            if args.same_resume and hands_over_dice(config):
                raise StopRun('This run would apply on Dice, but config.json has "dice_submit": "hand_over".', code=2)
            if args.same_resume:
                return await run_same_resume(args, config, profile)

            if changed := drop_old_resume_work(config["_resume_print"], config["_full_print"]):
                print(f"Your resume or profile changed: {changed} waiting job(s) get a new score and new PDFs.")

            # 0. Jobs from an earlier run whose browser never opened (PDFs already made). An unattended run leaves
            # those that need the browser agent for later, see below.
            quick = [i for i in load_pending() if not args.auto or (is_dice(i["job_obj"]) and not i.get("needs_agent"))]
            applied += await retry_pending(quick, max_apps - applied, args, config, profile)
            if applied >= max_apps:
                print(f"\nReached max applications for this run ({max_apps}).")
                return 0

        # 1. Discover. Jobs that earlier runs matched but had no time or AI requests for are still in the queue.
        queue = [] if args.dry_run else load_queue()
        waiting = {i["job_obj"].key for i in load_pending()} | {i["job_obj"].key for i in queue}
        names = {i["job_obj"].identity for i in queue if i["job_obj"].identity}
        search = config["search"]
        if config["applier"].get("site_only_jobs", "skip") != "hand_over" and "linkedin" in search.get("sites", []):
            # jobspy gives no employer link for LinkedIn jobs, so all of them would be left out.
            search = {**search, "sites": [s for s in search["sites"] if s != "linkedin"]}
            RUN_COUNTS["_no_linkedin"] = 1
            print("LinkedIn is not searched: its jobs can only be sent inside LinkedIn, which doesn't allow bots.")
        jobs = [j for j in fetch_jobs(search, LOG_PATH, config.get("dice"))
                if j.key not in waiting and j.identity not in names]
        # Good matches whose application broke off last time go first (stable sort: the rest keep their order).
        unfinished = scraper.load_unfinished(LOG_PATH, min_score)
        jobs.sort(key=lambda j: -unfinished.get(j.key, 0))
        RUN_COUNTS["_new"] = len(jobs)
        RUN_COUNTS["_duplicates"] = scraper.LAST_STATS.get("duplicates", 0)
        left_out = [(i["job_obj"], i["score"]) for i in queue if skips_site(i["job_obj"], config)]
        queue = [i for i in queue if not skips_site(i["job_obj"], config)]
        if left_out:
            save_queue(queue)
        left_out += [(j, None) for j in jobs if skips_site(j, config)]
        jobs = [j for j in jobs if not skips_site(j, config)]
        for job, score in left_out:
            log_skipped_site(job, score, skips_site(job, config))
        if left_out:
            print(f"Left out {len(left_out)} job(s) that can only be sent inside LinkedIn, Indeed or Monster.")
        if queue:
            print(f"{len(queue)} job(s) from earlier runs are still waiting in the queue.")
        if not jobs and not queue and not (args.auto and load_pending()):
            print("No new jobs found. Try broader search terms or a larger hours_old in config.json.")
            return 0

        dice_rules = config.get("dice", {})
        scorer = Scorer(tailor, min_score, dice_rules.get("min_match_score"), dice_rules.get("extra_min_match_score"))
        if args.auto and not args.dry_run:
            # Nobody is waiting: score everything first, then apply to the best matches first. A job that isn't
            # reached stays in the queue for the next run.
            queue += [{"job_obj": j, "score": None, "reasoning": "", "added": datetime.now().strftime("%Y-%m-%d %H:%M")}
                      for j in jobs]
            save_queue(queue)
            limit: FatalAPIError | None = None
            # The extra searches come after everything else, and only some per run, so that they leave AI requests
            # for the resumes. The rest stay in the queue.
            unscored = [i for i in queue if i["score"] is None and not i["job_obj"].extra]
            unscored += [i for i in queue if i["score"] is None and i["job_obj"].extra][:int(dice_rules.get("extra_max_per_run", 40))]
            for n, item in enumerate(unscored, 1):
                try:
                    fit = scorer.score(item["job_obj"], f"[scoring {n}/{len(unscored)}]")
                except FatalAPIError as exc:   # jobs that already have a score can still be applied to
                    limit = exc
                    print(f"   Scoring stopped: {exc}")
                    break
                if fit is None:
                    queue.remove(item)
                else:
                    item["score"], item["reasoning"] = fit.score, fit.reasoning
                    item["made_from"] = config["_resume_print"]
                save_queue(queue)
            ready = sorted((i for i in queue if i["score"] is not None), key=lambda i: -i["score"])
            dice_jobs = [i for i in ready if is_dice(i["job_obj"])]
            # Company sites need the browser agent, whose AI requests are few: first the sites where it can usually
            # finish, last the jobs that you send yourself.
            others = sorted((i for i in ready if not is_dice(i["job_obj"])),
                            key=lambda i: (bool(sites.apply_yourself(i["job_obj"].url, i["job_obj"].apply_url)),
                                           sites.often_stops_the_agent(i["job_obj"].apply_url)))
            print(f"\n{len(ready)} job(s) to apply to: {len(dice_jobs)} on Dice, {len(others)} on other sites.")
            hours = float(config.get("schedule", {}).get("max_run_hours", 5))
            out_of_time = lambda: datetime.now() - run_started > timedelta(hours=hours)
            saved_done, n = False, 0
            agent_out: AgentUnavailable | None = None   # the browser agent has no AI requests left; the Dice script needs none
            while applied < max_apps and not out_of_time():
                use_dice = bool(dice_jobs) and not dice_waits()
                if not use_dice and not saved_done and not agent_out:
                    saved_done = True
                    try:
                        applied += await retry_pending(load_pending(), max_apps - applied, args, config, profile)
                    except AgentUnavailable as exc:
                        agent_out = exc
                    continue
                # Dice wants a few minutes between two applications: use them for a company site.
                if others and not agent_out and (not use_dice or dice_pause_left(config) > MIN_PAUSE_TO_USE):
                    item = others.pop(0)
                elif use_dice:
                    item = dice_jobs.pop(0)
                else:
                    break
                n += 1
                job = item["job_obj"]
                print(f"\n[{n}/{len(ready)}] {job.title} @ {job.company} ({job.location})\n"
                      f"   Match score: {item['score']}/10 - {item['reasoning']}")
                try:
                    applied += await tailor_and_apply(job, item["score"], item["reasoning"], tailor, args, config, profile)
                except (FatalAPIError, StopRun) as exc:
                    if job.key in {i["job_obj"].key for i in load_pending()}:   # saved with its PDFs instead
                        queue.remove(item)
                        save_queue(queue)
                    if not isinstance(exc, AgentUnavailable):
                        raise
                    agent_out = exc
                    print(f"   {exc}")
                    continue
                queue.remove(item)
                save_queue(queue)
            if applied >= max_apps:
                print(f"\nReached max applications for this run ({max_apps}).")
            elif out_of_time():
                print(f"\nThis run has taken {hours:g} hours, so it stops here.")
            left = sum(1 for i in queue if i["score"] is not None)
            if left:
                print(f"\n{left} matching job(s) stay in the queue for the next run.")
            RUN_COUNTS["_waiting"] = left + len(load_pending())
            if agent_out:
                raise agent_out
            if limit and not applied:
                raise limit
        else:
            for i, item in enumerate([*queue, *({"job_obj": j, "score": None} for j in jobs)], 1):
                if applied >= max_apps:
                    print(f"\nReached max applications for this run ({max_apps}).")
                    break
                job, score, reasoning = item["job_obj"], item["score"], item.get("reasoning", "")
                label = f"[{i}/{len(queue) + len(jobs)}]"
                if score is None:
                    fit = scorer.score(job, label)
                    if fit is None:
                        if item in queue:
                            save_queue([q for q in load_queue() if q["job_obj"].key != job.key])
                        continue
                    score, reasoning = fit.score, fit.reasoning
                else:
                    print(f"\n{label} {job.title} @ {job.company} ({job.location})\n   Match score: {score}/10 - {reasoning}")
                applied += await tailor_and_apply(job, score, reasoning, tailor, args, config, profile)
                if item in queue:
                    save_queue([q for q in load_queue() if q["job_obj"].key != job.key])
    except StopRun as stop:
        print(f"\nSTOPPED: {stop}")
        return stop.code

    print(f"\nDone. See {LOG_PATH}")
    return 0


# --------------------------------------------------------------------------------------
# Run summary and report
# --------------------------------------------------------------------------------------
def record_run(args: argparse.Namespace, started: datetime, result: str) -> dict:
    c = RUN_COUNTS
    row = {
        "Started": started.strftime("%Y-%m-%d %H:%M"),
        "Finished": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "Label": args.label or ("scheduled" if args.auto else "finish" if args.finish else "manual"),
        "Mode": "tailor only" if args.tailor_only else "dry run" if args.dry_run else ("auto" if args.auto else "interactive"),
        "New Jobs": c["_new"],
        "Duplicates Skipped": c["_duplicates"],
        "Low Score": c["SKIPPED_LOW_SCORE"],
        "Tailored": c["TAILORED_DRY_RUN"] + sum(v for k, v in c.items() if not k.startswith("_")
                                                and k not in {"SKIPPED_LOW_SCORE", SKIPPED_SITE, "ERROR", "TAILORED_DRY_RUN"}),
        "Submitted": sum(c[s] for s in SUBMITTED_STATUSES),
        "Needs You": sum(c[s] for s in NEEDS_YOU_STATUSES),
        "Errors": c["ERROR"] + c["RETRY_BROWSER"],
        "Submitted Jobs": "; ".join(RUN_SUBMITTED),
        "Result": result,
    }
    new = not RUNS_PATH.exists()
    with RUNS_PATH.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=RUN_FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)
    if args.dry_run:
        print(f"\nThis run: {row['Tailored']} resumes tailored, {row['Low Score']} below the match score, "
              f"{row['Errors']} errors, {row['New Jobs']} new jobs ({row['Duplicates Skipped']} already handled "
              "earlier were skipped).")
        return row
    unsure = f" ({c['APPROVED_UNCONFIRMED']} of them not confirmed)" if c["APPROVED_UNCONFIRMED"] else ""
    print(f"\nThis run: {row['Submitted']} submitted{unsure}, {row['Needs You']} need you, {row['Errors']} errors, "
          f"{row['New Jobs']} new jobs ({row['Duplicates Skipped']} already handled earlier were skipped).")
    return row


SYNC_SECONDS = 300
SYNC_LATEST_HOURS = 5.25   # the scheduler ends a run after 5.75 hours, and the report must still go out


def sync_dice_after_run(started: datetime) -> list[str]:
    """Compare the log with your applied jobs on Dice, in a process of its own. Returns lines for the email.
    It must never cost the run its result or its report, so every failure is only a line."""
    waiting = {r["URL"]: r for r in latest_rows() if r.get("Status") == "APPROVED_UNCONFIRMED" and "dice.com/" in (r.get("URL") or "")}
    if not (LAST_DICE or waiting) or RUN_COUNTS["_dice_signed_out"]:
        return []
    if datetime.now() - started > timedelta(hours=SYNC_LATEST_HOURS):
        return ["Dice was not checked after this run, because the run took too long."]
    try:
        if hands_over_dice(load_json("config.json")):
            return []
    except Exception as exc:
        logger.warning("Dice sync: config.json could not be read (%s)", type(exc).__name__)
        return []
    asked = datetime.now().strftime("%Y-%m-%d %H:%M")
    print("\nChecking the applications against your list on Dice...", flush=True)
    failed = "Your list on Dice could not be read after this run. The applications above are not affected."
    try:
        done = subprocess.run([sys.executable, "-u", str(BASE_DIR / "portals.py"), "sync", "--portal", "dice"], cwd=BASE_DIR,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=SYNC_SECONDS)
        print(done.stdout, flush=True)
        state = json.loads((BASE_DIR / "portal_sync_state.json").read_text(encoding="utf-8"))["dice"]
        if done.returncode or state["last_sync"] < asked:
            return [failed]
        if state["result"] == "login_required":
            return ["DICE HAS SIGNED YOU OUT. Click \"Log in to Dice\" in the dashboard before the next run."]
        if state["result"] != "applied_jobs":
            return [failed]
        confirmed = {r["URL"] for r in latest_rows() if r.get("URL") in waiting and r.get("Status") == "SUBMITTED"}
        for url in confirmed:
            if (waiting[url].get("Date") or "") >= started.strftime("%Y-%m-%d %H:%M"):   # from this run
                RUN_COUNTS["APPROVED_UNCONFIRMED"] -= 1
                RUN_COUNTS["SUBMITTED"] += 1
        for item in RUN_TAILORED:
            if item["job"].url in confirmed and item["status"] == "APPROVED_UNCONFIRMED":
                item["status"] = "SUBMITTED"
        # Counts what any sync has seen, so a list that was read only in part doesn't look like lost applications.
        from portals import load_apps, unseen_on_dice
        lines = [f"{sum(r['Portal'] == 'dice' for r in load_apps())} applications confirmed on your Dice account so far."]
        if unseen := sum((r.get("Date") or "") >= started.strftime("%Y-%m-%d %H:%M") for _, r in unseen_on_dice()):
            lines.append(f"{unseen} from this run not seen on Dice's list yet. This alone doesn't mean they failed.")
        if confirmed:
            lines.append(f"{len(confirmed)} unconfirmed application(s) went through: Dice lists them.")
        recent = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M")   # Dice takes closed jobs off the list
        if left := sum(url not in confirmed and (r.get("Date") or "") >= recent for url, r in waiting.items()):
            lines.append(f"{left} unconfirmed application(s) from the last 2 days are not on Dice's list. Look for them in My Jobs on Dice.")
        return lines
    except (Exception, KeyboardInterrupt) as exc:
        logger.warning("Dice sync: %s", type(exc).__name__)
        try:
            close_profile_browser()   # or the next run finds the profile in use
        except Exception:
            pass
        return [failed]


def left_out_lines() -> list[str]:
    """What this run did not apply to, and why, for the email."""
    c = RUN_COUNTS
    lines = ["DICE SIGNED YOU OUT, so nothing more was sent there. Click \"Log in to Dice\" in the dashboard; the jobs are saved."] \
        if c["_dice_signed_out"] else []
    lines += [f"{c[k]} can only be sent inside {k.removeprefix('_only_on_')}, which doesn't allow bots"
             for k in sorted(c) if k.startswith("_only_on_") and c[k]]
    if c["_junior"]:
        lines.append(f"{c['_junior']} entry-level or low-paid")
    if low := c["SKIPPED_LOW_SCORE"] - c["_junior"]:
        lines.append(f"{low} below your match score")
    if c["_duplicates"]:
        lines.append(f"{c['_duplicates']} already handled in an earlier run")
    if c["_waiting"]:
        lines.append(f"{c['_waiting']} saved for the next run")
    if c["_no_linkedin"]:
        lines.append("LinkedIn was not searched: its jobs can only be sent inside LinkedIn, which doesn't allow bots")
    return lines


def profile_name() -> str:
    try:
        return load_json("candidate_profile.json")["personal"]["full_name"]
    except Exception:
        return ""


def notify(title: str, message: str) -> None:
    """A Mac notification (no-op elsewhere)."""
    if sys.platform != "darwin":
        return
    safe = lambda t: t.replace("\\", "").replace('"', "'")
    try:
        subprocess.run(["osascript", "-e", f'display notification "{safe(message)}" with title "{safe(title)}"'],
                       timeout=10, check=False)
    except Exception:
        pass


def report(days: int = 7) -> None:
    """Print how many applications were submitted per day, and the latest runs."""
    per_day: Counter = Counter()
    needs: Counter = Counter()
    today = datetime.now().strftime("%Y-%m-%d")
    submitted_today: list[str] = []
    needs_today: list[str] = []
    if LOG_PATH.exists():
        with LOG_PATH.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                day, status = (row.get("Date") or "")[:10], (row.get("Status") or "").upper()
                if status in SUBMITTED_STATUSES:
                    per_day[day] += 1
                    if day == today:
                        submitted_today.append(f"{row.get('Date', '')[11:]}  {row.get('Company', '')} - {row.get('Title', '')}"
                                               + ("  (check: no confirmation page seen)" if status == "APPROVED_UNCONFIRMED" else ""))
                elif status in NEEDS_YOU_STATUSES:
                    needs[day] += 1
                    if day == today:
                        needs_today.append(f"{row.get('Company', '')} - {row.get('Title', '')}: {status}  {row.get('Apply URL') or row.get('URL', '')}\n"
                                           f"      Why: {sites.split_notes(row.get('Notes') or '')[2] or 'not recorded'}")
    print(f"\nApplications submitted today ({today}): {per_day[today]}")
    for line in submitted_today:
        print(f"   {line}")
    if needs_today:
        print(f"\nNeed you today (python main.py --finish goes through them with you): {len(needs_today)}")
        for line in needs_today:
            print(f"   {line}")
    if skipped := sum(1 for r in latest_rows() if r.get("Status") == SKIPPED_SITE and (r.get("Date") or "")[:10] == today):
        print(f"\nLeft out today, because they can only be sent inside LinkedIn, Indeed or Monster: {skipped}")
    if lines := recruiters.report_lines():
        print("\nRecruiters, last 24 hours:")
        for line in lines:
            print(f"   {line}")
    if lines := alerts.report_lines():
        print("\nJob alerts:")
        for line in lines:
            print(f"   {line}")
    print(f"\nLast {days} days:")
    print("   Date         Submitted  Needs you")
    for n in range(days):
        day = (datetime.now() - timedelta(days=n)).strftime("%Y-%m-%d")
        print(f"   {day}   {per_day[day]:>9}  {needs[day]:>9}")
    print(f"   Total submitted, all time: {sum(per_day.values())}")
    try:
        from scheduler import unfinished_slots
        cut_off = unfinished_slots()
    except ImportError:   # Windows has no fcntl, and no schedule either
        cut_off = []
    for line in cut_off:
        print(f"\n{line}")
    try:
        budget = float(ai_config(load_json("config.json"))["monthly_budget_usd"])
    except Exception:
        budget = 0.0
    if use := ai_costs.summary(budget, bool(os.environ.get("GEMINI_PAID_API_KEY"))):
        print("\n" + "\n".join(use))
    if waiting := len(load_queue()):
        print(f"\nWaiting in the queue for the next run: {waiting} job(s)")
    if RUNS_PATH.exists():
        with RUNS_PATH.open(newline="", encoding="utf-8") as f:
            runs = list(csv.DictReader(f))[-10:]
        if runs:
            print("\nLatest runs:")
            print("   Started            Label     Submitted  Needs you  New jobs  Result")
            for r in runs:
                print(f"   {r['Started']:<18} {r['Label'][:8]:<9} {r['Submitted']:>9}  {r['Needs You']:>9}  {r['New Jobs']:>8}  {r['Result']}")
    print()


def main() -> None:
    parser = argparse.ArgumentParser(description="AI job application agent")
    parser.add_argument("--dry-run", action="store_true", help="Score and tailor only; never open a browser")
    parser.add_argument("--tailor-only", action="store_true",
                        help="Only find jobs and tailor resumes + cover letters; never apply (what the cloud server runs)")
    parser.add_argument("--email", action="store_true",
                        help="Email the tailored resumes from this run to you (needs EMAIL_* in .env)")
    parser.add_argument("--max-apps", type=int, default=0, help="Max browser applications this run")
    parser.add_argument("--yes", action="store_true", help="Skip the per-job 'apply?' prompt (Submit gate stays on)")
    parser.add_argument("--hours-old", type=int, default=0, help="Override config.json search.hours_old for this run")
    parser.add_argument("--auto", action="store_true",
                        help="Unattended: answer every question and submit without asking (the daily schedule uses this)")
    parser.add_argument("--finish", action="store_true",
                        help="Go through the jobs that needed you (login, CAPTCHA), with the agent filling in the forms")
    parser.add_argument("--label", default="", help="Name for this run in runs_log.csv, e.g. 04:00")
    parser.add_argument("--report", action="store_true", help="Show how many applications were submitted, then exit")
    parser.add_argument("--same-resume", action="store_true",
                        help="One unattended run for Dice only that sends your master resume, not tailored, to every "
                             "matching job (submits without asking)")
    parser.add_argument("--not-sent", metavar="COMPANY", nargs="+",
                        help="You checked that these unconfirmed applications did not go through: queue them again, then exit")
    parser.add_argument("--applied", metavar="COMPANY",
                        help="Note that you submitted a waiting job by hand, so that it isn't sent again, then exit")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    if args.tailor_only:
        args.dry_run = True
    if args.same_resume and (args.finish or args.dry_run):
        parser.error("--same-resume can't be combined with --finish, --dry-run or --tailor-only")
    if args.finish and (args.auto or args.dry_run):
        parser.error("--finish needs you at the keyboard: don't combine it with --auto, --dry-run or --tailor-only")
    load_dotenv(BASE_DIR / ".env")
    if args.report:
        report()
        return
    if args.applied:
        raise SystemExit(0 if mark_applied(args.applied) else 1)
    if args.not_sent:
        for company in args.not_sent:
            mark_not_sent(company)
        return

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    code = 0
    started = datetime.now()
    result = "ok"
    try:
        code = asyncio.run(run(args))
        result = "ok" if code == 0 else "stopped"
    except KeyboardInterrupt:
        result = "interrupted"
        print("\nInterrupted. Progress so far is in applications_log.csv.")
    except FatalAPIError as exc:
        result = f"stopped: {exc}"
        code = 2
        print(f"\nSTOPPED: {exc}\nThe remaining jobs were not logged, so they will be tried again on the next run.")
    finally:
        checked = sync_dice_after_run(started) if (args.auto or args.same_resume) and result != "interrupted" else []
        row = record_run(args, started, result)
        if args.email:
            from mailer import email_results
            email_results(RUN_TAILORED, row, result, profile_name(), left_out_lines(), checked, recruiters.report_lines(),
                          alerts.report_lines())
        if args.auto:
            notify(f"JobAstra {row['Label']} run",
                   f"{row['Submitted']} submitted, {row['Needs You']} need you" + ("" if result == "ok" else f" ({result[:60]})"))
    if code:
        raise SystemExit(code)


if __name__ == "__main__":
    main()
