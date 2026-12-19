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
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from applier import apply_to_job
from scraper import Job, fetch_jobs
from tailor import Tailor, load_master_resume, render_cover_letter_pdf, render_resume_pdf, safe_filename

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
LOG_PATH = BASE_DIR / "applications_log.csv"
LOG_FIELDS = ["Date", "Company", "Title", "URL", "Match Score", "Status", "Notes"]

logger = logging.getLogger("job_agent")


# --------------------------------------------------------------------------------------
# Tracking
# --------------------------------------------------------------------------------------
def log_application(job: Job, score: int | str, status: str, notes: str = "") -> None:
    """Append one row to applications_log.csv (creates the file with a header on first use)."""
    new_file = not LOG_PATH.exists()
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
        })
    logger.info("Logged: %s @ %s -> %s", job.title, job.company, status)


def load_json(name: str) -> dict:
    path = BASE_DIR / name
    if not path.exists():
        hint = f" (copy {name.replace('.json', '.example.json')} to {name} and fill it in)" if name == "candidate_profile.json" else ""
        raise FileNotFoundError(f"Missing {name} in {BASE_DIR}{hint}")
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------------------
async def run(args: argparse.Namespace) -> None:
    config = load_json("config.json")
    profile = load_json("candidate_profile.json")
    tailor = Tailor(load_master_resume(BASE_DIR), model=config["tailoring"]["model"])
    min_score = config["tailoring"].get("min_match_score", 7)
    max_apps = args.max_apps or config["applier"].get("max_applications_per_run", 5)
    OUTPUT_DIR.mkdir(exist_ok=True)

    # 1. Discover
    jobs = fetch_jobs(config["search"], LOG_PATH)
    if not jobs:
        print("No new jobs found. Try broader search terms or a larger hours_old in config.json.")
        return

    applied = 0
    for i, job in enumerate(jobs, 1):
        if applied >= max_apps:
            print(f"\nReached max applications for this run ({max_apps}).")
            break
        print(f"\n[{i}/{len(jobs)}] {job.title} @ {job.company} ({job.location})")

        # 2. Score
        try:
            fit = tailor.score_job(job)
        except Exception as exc:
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
            logger.warning("Tailoring failed: %s", exc)
            log_application(job, fit.score, "ERROR", f"Tailoring failed: {exc}")
            continue
        print(f"   Resume:       {resume_pdf}\n   Cover letter: {cover_pdf}")

        if args.dry_run:
            log_application(job, fit.score, "TAILORED_DRY_RUN", f"PDF: {resume_pdf.name} | Reason: {fit.reasoning}")
            continue

        # 4. Optional per-job go/no-go before opening a browser
        if not args.yes:
            choice = input(f"   Open browser and apply? Review the PDFs first. [y/N/q]: ").strip().lower()
            if choice == "q":
                print("Stopping.")
                break
            if choice not in {"y", "yes"}:
                log_application(job, fit.score, "SKIPPED_BY_USER", f"PDF: {resume_pdf.name} | Reason: {fit.reasoning}")
                continue

        # 5. Apply (the agent pauses for your terminal approval before Submit)
        status, notes = await apply_to_job(
            job, profile, resume_pdf, cover_pdf, tailored.cover_letter,
            model=config["applier"]["model"], max_steps=config["applier"].get("max_steps", 60),
        )
        print(f"   Result: {status} - {notes}")
        log_application(job, fit.score, status, f"PDF: {resume_pdf.name} | Reason: {fit.reasoning} | {notes}")
        applied += 1

    print(f"\nDone. See {LOG_PATH}")


def main() -> None:
    parser = argparse.ArgumentParser(description="AI job application agent")
    parser.add_argument("--dry-run", action="store_true", help="Score and tailor only; never open a browser")
    parser.add_argument("--max-apps", type=int, default=0, help="Max browser applications this run")
    parser.add_argument("--yes", action="store_true", help="Skip the per-job 'apply?' prompt (Submit gate stays on)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    load_dotenv(BASE_DIR / ".env")
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nInterrupted. Progress so far is in applications_log.csv.")


if __name__ == "__main__":
    main()
