"""
scraper.py - Job discovery.

Fetches fresh job listings from LinkedIn and Indeed with `python-jobspy`, for every
(search term x location) pair in config.json, then de-duplicates them and drops jobs
that were already processed in an earlier run (looked up in applications_log.csv).
"""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from jobspy import scrape_jobs

logger = logging.getLogger(__name__)


@dataclass
class Job:
    """One job listing, normalised from a jobspy DataFrame row."""

    title: str
    company: str
    location: str
    url: str           # Listing URL on the job board (LinkedIn / Indeed)
    apply_url: str     # Direct employer application URL when jobspy found one, else the listing URL
    description: str
    site: str
    date_posted: str

    @property
    def key(self) -> str:
        """Stable identity used for de-duplication across searches and runs."""
        return self.url.strip().lower()


def _clean(value) -> str:
    """Turn NaN / None / objects into a clean string."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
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
        description=_clean(row.get("description")),
        site=_clean(row.get("site")),
        date_posted=_clean(row.get("date_posted")),
    )


# Statuses that mean "nothing useful happened, try this job again on the next run".
RETRYABLE_STATUSES = {"ERROR", "RETRY_BROWSER"}


def load_processed_urls(log_path: Path) -> set[str]:
    """
    URLs already handled in applications_log.csv, so we never process a job twice.

    A job whose latest row is ERROR (e.g. the API was out of credits) or RETRY_BROWSER (the
    browser couldn't be opened) is not counted as handled, so it is scored again the next time the search returns it.
    """
    if not log_path.exists():
        return set()
    latest: dict[str, str] = {}
    with log_path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            url = (row.get("URL") or "").strip().lower()
            if url:
                latest[url] = (row.get("Status") or "").strip().upper()
    return {url for url, status in latest.items() if status not in RETRYABLE_STATUSES}


def fetch_jobs(search_cfg: dict, log_path: Path) -> list[Job]:
    """
    Run one jobspy search per (term, location) and return new, unique jobs.

    search_cfg keys (see config.json):
        search_terms, locations, sites, results_per_search, hours_old,
        country_indeed, is_remote
    """
    already_done = load_processed_urls(log_path)
    seen: set[str] = set()
    jobs: list[Job] = []

    for term in search_cfg["search_terms"]:
        for location in search_cfg["locations"]:
            logger.info("Searching %s for '%s' in '%s'", search_cfg["sites"], term, location)
            try:
                df = scrape_jobs(
                    site_name=search_cfg.get("sites", ["linkedin", "indeed"]),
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
                job = _row_to_job(row)
                if job is None or job.key in seen or job.key in already_done:
                    continue
                if not job.description:
                    logger.debug("Skipping %s @ %s: no description", job.title, job.company)
                    continue
                seen.add(job.key)
                jobs.append(job)

    logger.info("Found %d new jobs with descriptions", len(jobs))
    return jobs
