"""
scraper.py - Job discovery.

Fetches fresh job listings from LinkedIn and Indeed with `python-jobspy` (and from Dice with
dice.py), for every
(search term x location) pair in config.json, then de-duplicates them and drops jobs
that were already processed in an earlier run (looked up in applications_log.csv).

"Already processed" is checked two ways, so the 10:00 run never re-applies to a job the
04:00 run handled, even when a job board shows it under a different link:
  * the listing URL, and
  * the company + job title (the same job posted on LinkedIn and on Indeed has two URLs).
Applications you made yourself and synced with `portals.py sync` (portal_applications.csv)
count too.
"""

from __future__ import annotations

import csv
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from jobspy import scrape_jobs

import dice

logger = logging.getLogger(__name__)


@dataclass
class Job:
    """One job listing, normalised from a jobspy DataFrame row."""

    title: str
    company: str
    location: str
    url: str           # Listing URL on the job board (LinkedIn / Indeed / Dice)
    apply_url: str     # Direct employer application URL when jobspy found one, else the listing URL
    description: str
    site: str
    date_posted: str
    extra: bool = False   # found only by "extra_search_terms" (dice.py): applied to only if it scores well

    @property
    def key(self) -> str:
        """Stable identity used for de-duplication across searches and runs."""
        return self.url.strip().lower()

    @property
    def identity(self) -> str:
        """Company + title, to spot the same job listed on two boards."""
        return job_identity(self.company, self.title)


_COMPANY_SUFFIX = re.compile(r"\b(inc|llc|ltd|corp|corporation|co|company|plc|lp|the)\b")


def job_identity(company: str, title: str) -> str:
    c = re.sub(r"[^a-z0-9]+", " ", (company or "").lower())
    c = re.sub(r"\s+", " ", _COMPANY_SUFFIX.sub(" ", c)).strip()
    t = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9+#]+", " ", (title or "").lower())).strip()
    return f"{c}|{t}" if c and t else ""


def _clean(value) -> str:
    """Turn NaN / NA / NaT / None / objects into a clean string."""
    if value is None:
        return ""
    try:
        if pd.isna(value):  # NaN, pd.NA (nullable string columns) and NaT (missing dates)
            return ""
    except (TypeError, ValueError):  # list-like values: pd.isna returns an array
        pass
    return str(value).strip()


def _row_to_job(row: pd.Series) -> Job | None:
    url = _clean(row.get("job_url"))
    title = _clean(row.get("title"))
    if not url or not title:
        return None
    return Job(
        title=title,
        company=_clean(row.get("company")) or "Unknown company",
        location=_clean(row.get("location")),
        url=url,
        apply_url=_clean(row.get("job_url_direct")) or url,
        description="" if callable(row.get("description")) else _clean(row.get("description")),
        site=_clean(row.get("site")),
        date_posted=_clean(row.get("date_posted")),
        extra=row.get("extra") is True,
    )


# Counts from the latest fetch_jobs() call, for the run summary.
LAST_STATS: dict = {}

# Statuses that mean "nothing useful happened, try this job again on the next run".
RETRYABLE_STATUSES = {"ERROR", "RETRY_BROWSER", "NOT_SENT"}

# How the log's note starts for a job left out whatever its score.
JUNIOR_NOTE = "Entry-level or low-paid"
EXTRA_NOTE = "Extra search, score too low"   # stays skipped, whatever score the other Dice jobs need
LOW_PAY_YEAR, LOW_PAY_HOUR = 80_000, 40
_JUNIOR_TITLE = re.compile(r"\b(?:junior|jr|entry[- ]level|intern|internship|trainee|new grad(?:uate)?)\b", re.I)
_JUNIOR_TEXT = re.compile(r"\b(?:this is an? |an? )?entry[- ]level (?:position|role|job|opportunity)\b|\b0\s*(?:-|–|to)\s*[12]\+? years", re.I)
_AMOUNT = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(k\b)?", re.I)


def junior_reason(job) -> str:
    """Why a job is entry-level or low-paid by its title, text or the "Pay:" line that Dice jobs start with ("" if it isn't)."""
    if m := _JUNIOR_TITLE.search(job.title) or _JUNIOR_TEXT.search(job.description):
        return f'it says "{m.group(0).strip()}"'
    if pay := re.search(r"^Pay: (.+)$", job.description, re.M):
        top = max((float(n.replace(",", "")) * (1000 if k else 1) for n, k in _AMOUNT.findall(pay.group(1))), default=0)
        if 10 <= top <= LOW_PAY_HOUR or 10_000 <= top <= LOW_PAY_YEAR:
            return f"it pays {pay.group(1).strip()}"
    return ""


def load_processed(log_path: Path, dice_min_score: int | None = None) -> tuple[set[str], set[str]]:
    """
    (URLs, company+title identities) already handled, so we never process a job twice.

    A job whose latest row is ERROR (e.g. the API was out of credits) or RETRY_BROWSER (the
    browser couldn't be opened) is not counted as handled, so it is scored again the next time
    the search returns it. Neither is a Dice job that was skipped for a score that `dice_min_score` now allows.
    """
    urls: set[str] = set()
    identities: set[str] = set()
    if log_path.exists():
        latest: dict[str, tuple[str, str]] = {}
        with log_path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                url = (row.get("URL") or "").strip().lower()
                if url:
                    score = (row.get("Match Score") or "").strip()
                    if (dice_min_score is not None and (row.get("Status") or "").strip().upper() == "SKIPPED_LOW_SCORE"
                            and "dice.com/" in url and not (row.get("Notes") or "").startswith((JUNIOR_NOTE, EXTRA_NOTE))
                            and score.isdigit() and int(score) >= dice_min_score):
                        latest.pop(url, None)
                        continue
                    latest[url] = ((row.get("Status") or "").strip().upper(),
                                   job_identity(row.get("Company", ""), row.get("Title", "")))
        for url, (status, ident) in latest.items():
            if status not in RETRYABLE_STATUSES:
                urls.add(url)
                if ident:
                    identities.add(ident)
    portal_csv = log_path.parent / "portal_applications.csv"
    if portal_csv.exists():
        try:
            with portal_csv.open(newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    if ident := job_identity(row.get("Company", ""), row.get("Title", "")):
                        identities.add(ident)
                    if url := (row.get("URL") or "").strip().lower():
                        urls.add(url)
        except Exception as exc:
            logger.warning("Could not read %s: %s", portal_csv.name, exc)
    return urls, identities


def load_unfinished(log_path: Path, min_score: int) -> dict[str, int]:
    """
    {URL: score} of good matches whose application stopped with an error, so the next run can start with them.
    Only after a first error: a job that keeps failing must not take the first place in every run.
    """
    rows: dict[str, list[dict]] = {}
    if log_path.exists():
        with log_path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if url := (row.get("URL") or "").strip().lower():
                    rows.setdefault(url, []).append(row)
    unfinished = {}
    for url, history in rows.items():
        errors = [r for r in history if (r.get("Status") or "").strip().upper() == "ERROR"
                  and (r.get("Match Score") or "").strip().isdigit()]
        if len(errors) == 1 and errors[0] is history[-1] and int(errors[0]["Match Score"]) >= min_score:
            unfinished[url] = int(errors[0]["Match Score"])
    return unfinished


def load_processed_urls(log_path: Path) -> set[str]:
    return load_processed(log_path)[0]


def fetch_jobs(search_cfg: dict, log_path: Path, dice_cfg: dict | None = None) -> list[Job]:
    """
    Run one jobspy search per (term, location) and return new, unique jobs.

    search_cfg keys (see config.json):
        search_terms, locations, sites, results_per_search, hours_old,
        country_indeed, is_remote
    dice_cfg: the "dice" section, used when sites includes "dice" (see dice.py)
    """
    already_done, done_identities = load_processed(log_path, (dice_cfg or {}).get("min_match_score"))
    seen: set[str] = set()
    duplicates = 0
    jobs: list[Job] = []

    def add(row) -> None:
        nonlocal duplicates
        job = _row_to_job(row)
        if job is None or job.key in seen:
            return
        if job.key in already_done or (job.identity and job.identity in done_identities):
            duplicates += 1
            seen.add(job.key)
            return
        if job.identity and job.identity in seen:   # same job from another board this run
            return
        if callable(row.get("description")):        # Dice: fetched only for jobs that are new
            job.description = _clean(row["description"]())
        if not job.description:
            logger.debug("Skipping %s @ %s: no description", job.title, job.company)
            seen.add(job.key)   # don't download and check it again for the next search term
            return
        seen.add(job.key)
        if job.identity:
            seen.add(job.identity)
        jobs.append(job)

    unrelated: set[str] = set()
    sites = search_cfg.get("sites", ["linkedin", "indeed"])
    jobspy_sites = [s for s in sites if s != "dice"]   # jobspy doesn't cover Dice; dice.py does

    if "dice" in sites:
        for row in dice.search_rows(search_cfg, dice_cfg):
            add(row)
        logger.info("Dice: %d new job(s) match your rules%s", len(jobs), ":" if jobs else "")
        for job in jobs:
            logger.info("   %s at %s (%s)", job.title, job.company, job.location)

    for term in search_cfg["search_terms"] if jobspy_sites else []:
        for location in search_cfg["locations"]:
            logger.info("Searching %s for '%s' in '%s'", jobspy_sites, term, location)
            try:
                df = scrape_jobs(
                    site_name=jobspy_sites,
                    search_term=term,
                    location=location,
                    results_wanted=search_cfg.get("results_per_search", 15),
                    hours_old=search_cfg.get("hours_old", 72),
                    country_indeed=search_cfg.get("country_indeed", "usa"),
                    is_remote=search_cfg.get("is_remote", False),
                    # LinkedIn descriptions need an extra request per job; without them
                    # the fit score would be guesswork, so we always fetch them.
                    fetch_description=True,
                    description_format="markdown",
                    verbose=0,
                )
            except Exception as exc:  # Job boards rate-limit and change often: log and keep going.
                logger.warning("Search failed for '%s' / '%s': %s", term, location, exc)
                continue

            for _, row in df.iterrows():
                # The Dice rules about titles and companies, so that no AI request goes to an unrelated job.
                if dice.excluded({"title": row.get("title"), "companyName": row.get("company")}, dice_cfg or {}):
                    unrelated.add(_clean(row.get("job_url")))
                    continue
                add(row)

    if unrelated:
        logger.info("Left out %d job(s) by title or company (config.json \"dice\" rules)", len(unrelated))
    LAST_STATS["duplicates"] = duplicates
    logger.info("Found %d new jobs with descriptions (%d skipped: already handled in an earlier run)",
                len(jobs), duplicates)
    return jobs
