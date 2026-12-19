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
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import anthropic
from dotenv import load_dotenv

import sites
from applier import RETRY_BROWSER, apply_to_job
from browser_profile import free_profile
from scraper import Job, fetch_jobs
from tailor import Tailor, load_master_resume, render_cover_letter_pdf, render_resume_pdf, safe_filename

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
LOG_PATH = BASE_DIR / "applications_log.csv"
PENDING_PATH = BASE_DIR / "pending_applications.json"
LOG_FIELDS = ["Date", "Company", "Title", "URL", "Match Score", "Status", "Notes", "Site", "Apply URL"]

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


def log_application(job: Job, score: int | str, status: str, notes: str = "") -> None:
    """Append one row to applications_log.csv (creates the file with a header on first use)."""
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
            "Notes": notes.replace("\n", " ")[:500],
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


def remember_pending(job: Job, score: int, reasoning: str, resume_pdf: Path, cover_pdf: Path, cover_text: str) -> None:
    items = [i for i in load_pending() if i["job_obj"].key != job.key]
    items.append({
        "job": asdict(job), "score": score, "reasoning": reasoning,
        "resume_pdf": str(resume_pdf), "cover_pdf": str(cover_pdf), "cover_letter": cover_text,
        "added": datetime.now().strftime("%Y-%m-%d %H:%M"),
    })
    save_pending(items)


def forget_pending(job: Job) -> None:
    items = load_pending()
    remaining = [i for i in items if i["job_obj"].key != job.key]
    if len(remaining) != len(items):
        save_pending(remaining)


def load_json(name: str) -> dict:
    path = BASE_DIR / name
    if not path.exists():
        hint = f" (copy {name.replace('.json', '.example.json')} to {name} and fill it in)" if name == "candidate_profile.json" else ""
        raise FileNotFoundError(f"Missing {name} in {BASE_DIR}{hint}")
    return json.loads(path.read_text(encoding="utf-8"))


class FatalAPIError(Exception):
    """The Claude API can't be used at all right now (no credits, bad key), so stop the run."""


def fatal_api_reason(exc: Exception) -> str | None:
    """Return a human-readable reason if this error will fail every job, else None."""
    text = str(exc)
    if isinstance(exc, anthropic.BadRequestError) and "credit balance" in text.lower():
        return "Your Anthropic API credit balance is too low. Add credits under Plans & Billing in the Claude Console."
    if isinstance(exc, anthropic.AuthenticationError):
        return "The Anthropic API key was rejected. Check ANTHROPIC_API_KEY in .env."
    if isinstance(exc, anthropic.PermissionDeniedError):
        return f"The Anthropic API refused access: {text}"
    return None


# --------------------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------------------
class StopRun(Exception):
    """Stop the run early: the user typed q (code 0), or the browser can't be opened (code 2)."""

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


async def apply_step(job: Job, score: int, reasoning: str, resume_pdf: Path, cover_pdf: Path, cover_text: str,
                     args: argparse.Namespace, config: dict, profile: dict) -> bool:
    """Ask (unless --yes), then open the browser and apply. Returns True if a browser session ran."""
    info = sites.describe(job.url, job.apply_url, job.site)
    print(f"   Site: {info['hint']}")
    pdf_note = f"PDF: {resume_pdf.name} | Reason: {reasoning}"
    if not args.yes:
        choice = input("   Open browser and apply? Review the PDFs first. [y/N/q]: ").strip().lower()
        if choice == "q":
            raise StopRun("You chose to stop.")
        if choice not in {"y", "yes"}:
            forget_pending(job)
            log_application(job, score, "SKIPPED_BY_USER", pdf_note)
            return False

    # The agent pauses for your terminal approval before Submit.
    status, notes = await apply_to_job(
        job, profile, resume_pdf, cover_pdf, cover_text,
        model=config["applier"]["model"], max_steps=config["applier"].get("max_steps", 60),
    )
    print(f"   Result: {status} - {notes}")
    if status == RETRY_BROWSER:
        remember_pending(job, score, reasoning, resume_pdf, cover_pdf, cover_text)
        log_application(job, score, status, f"{pdf_note} | Nothing was sent. Will try again on the next run. {notes}")
        raise StopRun(f"The browser could not be opened, so nothing was sent.\n{notes}\n"
                      "This job and its PDFs are saved and will be tried again first on the next run.", code=2)
    forget_pending(job)
    log_application(job, score, status, f"{pdf_note} | {notes}")
    return True


async def run(args: argparse.Namespace) -> int:
    config = load_json("config.json")
    profile = load_json("candidate_profile.json")
    tailor = Tailor(load_master_resume(BASE_DIR), model=config["tailoring"]["model"])
    min_score = config["tailoring"].get("min_match_score", 7)
    max_apps = args.max_apps or config["applier"].get("max_applications_per_run", 5)
    OUTPUT_DIR.mkdir(exist_ok=True)
    if args.hours_old:
        config["search"]["hours_old"] = args.hours_old

    applied = 0
    try:
        if not args.dry_run:
            # Check the browser before anything costs API credits.
            busy = free_profile()
            if busy:
                raise StopRun(busy, code=2)

            # 0. Jobs from an earlier run whose browser never opened (PDFs already made)
            pending = load_pending()
            if pending:
                print(f"\nRetrying {len(pending)} job(s) from an earlier run whose browser never opened.")
            for item in pending:
                if applied >= max_apps:
                    break
                job = item["job_obj"]
                print(f"\n[retry] {job.title} @ {job.company} ({job.location})")
                print(f"   Match score: {item['score']}/10 (from {item['added']})")
                print(f"   Resume:       {item['resume_pdf']}\n   Cover letter: {item['cover_pdf']}")
                if await apply_step(job, item["score"], item["reasoning"], Path(item["resume_pdf"]),
                                    Path(item["cover_pdf"]), item["cover_letter"], args, config, profile):
                    applied += 1
            if applied >= max_apps:
                print(f"\nReached max applications for this run ({max_apps}).")
                return 0

        # 1. Discover
        pending_keys = {i["job_obj"].key for i in load_pending()}
        jobs = [j for j in fetch_jobs(config["search"], LOG_PATH) if j.key not in pending_keys]
        if not jobs:
            print("No new jobs found. Try broader search terms or a larger hours_old in config.json.")
            return 0

        for i, job in enumerate(jobs, 1):
            if applied >= max_apps:
                print(f"\nReached max applications for this run ({max_apps}).")
                break
            print(f"\n[{i}/{len(jobs)}] {job.title} @ {job.company} ({job.location}) - from {sites.site_name(sites.site_key(job.url, job.site))}")

            # 2. Score
            try:
                fit = tailor.score_job(job)
            except Exception as exc:
                if reason := fatal_api_reason(exc):
                    raise FatalAPIError(reason) from exc  # not logged, so the job is retried next run
                logger.warning("Scoring failed: %s", exc)
                log_application(job, "", "ERROR", f"Scoring failed: {exc}")
                continue
            print(f"   Match score: {fit.score}/10 - {fit.reasoning}")
            if fit.score < min_score:
                log_application(job, fit.score, "SKIPPED_LOW_SCORE", fit.reasoning)
                continue

            # 3. Tailor + render PDFs
            try:
                tailored = tailor.tailor(job, profile["personal"]["full_name"])
                stem = safe_filename(profile["personal"]["last_name"], job.company, job.title)
                resume_pdf = render_resume_pdf(tailored, profile, OUTPUT_DIR / f"{stem}_Resume.pdf")
                cover_pdf = render_cover_letter_pdf(tailored, job, profile, OUTPUT_DIR / f"{stem}_CoverLetter.pdf")
            except Exception as exc:
                if reason := fatal_api_reason(exc):
                    raise FatalAPIError(reason) from exc
                logger.warning("Tailoring failed: %s", exc)
                log_application(job, fit.score, "ERROR", f"Tailoring failed: {exc}")
                continue
            print(f"   Resume:       {resume_pdf}\n   Cover letter: {cover_pdf}")

            if args.dry_run:
                print(f"   Site: {sites.describe(job.url, job.apply_url, job.site)['hint']}")
                log_application(job, fit.score, "TAILORED_DRY_RUN", f"PDF: {resume_pdf.name} | Reason: {fit.reasoning}")
                continue

            # 4-5. Per-job go/no-go, then the browser application
            if await apply_step(job, fit.score, fit.reasoning, resume_pdf, cover_pdf, tailored.cover_letter,
                                args, config, profile):
                applied += 1
    except StopRun as stop:
        print(f"\nSTOPPED: {stop}")
        return stop.code

    print(f"\nDone. See {LOG_PATH}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="AI job application agent")
    parser.add_argument("--dry-run", action="store_true", help="Score and tailor only; never open a browser")
    parser.add_argument("--max-apps", type=int, default=0, help="Max browser applications this run")
    parser.add_argument("--yes", action="store_true", help="Skip the per-job 'apply?' prompt (Submit gate stays on)")
    parser.add_argument("--hours-old", type=int, default=0, help="Override config.json search.hours_old for this run")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    load_dotenv(BASE_DIR / ".env")
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    code = 0
    try:
        code = asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nInterrupted. Progress so far is in applications_log.csv.")
    except FatalAPIError as exc:
        print(f"\nSTOPPED: {exc}\nThe remaining jobs were not logged, so they will be tried again on the next run.")
        raise SystemExit(2)
    if code:
        raise SystemExit(code)


if __name__ == "__main__":
    main()
