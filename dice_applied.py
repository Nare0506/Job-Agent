"""
dice_applied.py - Read your applied jobs from Dice's My Jobs page. No AI requests, and nothing is changed there.

The page is read by its links: every job links to /job-detail/<id>, and the agent's log has the same ids. A listed job
counts as applied if its card says "Applied", or if the list is clearly the applied one (at least half of it are jobs
that the agent submitted). My Jobs opens on Saved Jobs, so without that check saved jobs could be taken for applied ones.

What the page looked like is written to logs/dice_applied.log, for when Dice changes it.
"""

from __future__ import annotations

import csv
import logging
import re
import time
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
LOG_PATH = BASE_DIR / "applications_log.csv"
PAGE_LOG = BASE_DIR / "logs" / "dice_applied.log"
MY_JOBS_URL = "https://www.dice.com/my-jobs"
SIGNED_OUT = re.compile(r"/login|/signin|/register", re.IGNORECASE)
TAB = re.compile(r"^\s*applied(\s+jobs)?\s*(\(?\d+\)?)?\s*$", re.IGNORECASE)
NEXT = re.compile(r"^\s*(next( page)?|load more|show more( jobs)?)\s*$", re.IGNORECASE)
GUID = re.compile(r"/job-detail/([0-9a-f-]{36})", re.IGNORECASE)
MAX_PAGES = 10
WAIT_SECONDS = 25

# Each job once: its id, the link's text, and the text of its card (the largest element with links to this job only).
READ_JS = r"""() => {
  const guid = a => ((a.getAttribute('href') || '').match(/\/job-detail\/([0-9a-f-]{36})/i) || [])[1]?.toLowerCase();
  const all = [...document.querySelectorAll('a[href*="/job-detail/"]')].filter(a => guid(a) && a.getClientRects().length);
  const jobs = {};
  for (const a of all) {
    const id = guid(a);
    let card = a;
    while (card.parentElement && card.parentElement !== document.body &&
           [...card.parentElement.querySelectorAll('a[href*="/job-detail/"]')].every(x => !guid(x) || guid(x) === id))
      card = card.parentElement;
    const title = (a.innerText || a.getAttribute('aria-label') || '').trim().split('\n')[0];
    if (!jobs[id]) jobs[id] = {id, title: '', card: (card.innerText || '').slice(0, 1500)};
    if (title.length > jobs[id].title.length) jobs[id].title = title.slice(0, 200);
  }
  return Object.values(jobs);
}"""


def logged_jobs() -> dict[str, dict]:
    """{Dice id: latest log row}"""
    rows: dict[str, dict] = {}
    if LOG_PATH.exists():
        with LOG_PATH.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if m := GUID.search(row.get("URL") or ""):
                    rows[m.group(1).lower()] = row
    return rows


def _click(page, name: re.Pattern) -> bool:
    for role in ("tab", "link", "button"):
        found = page.get_by_role(role, name=name)
        for i in range(min(found.count(), 5)):
            if found.nth(i).is_visible() and found.nth(i).is_enabled():
                found.nth(i).click(timeout=10_000)
                return True
    return False


def _note_page(page, what: str) -> None:
    """Names of the page's tabs and buttons only: they are needed to fix this script, and hold nothing private."""
    try:
        names = page.eval_on_selector_all("[role=tab], main button, main nav a",
                                          "els => els.map(e => (e.innerText || '').trim().slice(0, 40)).filter(Boolean).slice(0, 40)")
        PAGE_LOG.parent.mkdir(exist_ok=True)
        with PAGE_LOG.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M} {what} | {page.url.split('?')[0]} | {names}\n")
    except Exception as exc:
        logger.debug("Could not note the page: %s", exc)


def read(page, log: dict[str, dict], pause=lambda: time.sleep(4)) -> tuple[str, list[dict], str]:
    """(result, jobs, note), with the results of portals.py. Each job: id, title, card."""
    page.goto(MY_JOBS_URL, wait_until="domcontentloaded", timeout=120_000)
    end = time.monotonic() + WAIT_SECONDS
    while True:
        if SIGNED_OUT.search(page.url):
            return "login_required", [], "Dice asks you to log in"
        if _click(page, TAB):
            break
        if time.monotonic() > end:
            _note_page(page, "no Applied tab")
            return "other_page", [], "No Applied Jobs tab on Dice's My Jobs page (see logs/dice_applied.log)"
        time.sleep(1)
    pause()
    jobs: dict[str, dict] = {}
    for _ in range(MAX_PAGES):
        before, height = len(jobs), 0
        for _ in range(10):   # lists that grow while you scroll
            jobs.update({j["id"]: j for j in page.evaluate(READ_JS) if j["id"] not in jobs})
            new_height = page.evaluate("document.body.scrollHeight")
            if new_height == height:
                break
            height = new_height
            page.mouse.wheel(0, 4000)
            time.sleep(1)
        if len(jobs) == before or not _click(page, NEXT):
            break
        pause()
    if not jobs:
        _note_page(page, "no jobs listed")
        return "no_applications", [], "Dice lists no applied jobs"
    submitted = sum(1 for i in jobs if (log.get(i) or {}).get("Status") == "SUBMITTED")
    applied_list = submitted * 2 >= len(jobs)
    kept = [j for j in jobs.values() if applied_list or re.search(r"\bapplied\b", j["card"], re.IGNORECASE)]
    _note_page(page, f"{len(jobs)} listed, {submitted} known as submitted, {len(kept)} kept")
    if not kept:
        return "other_page", [], "Dice's list could not be recognized as your applied jobs (see logs/dice_applied.log)"
    return "applied_jobs", kept, f"{len(kept)} applied jobs listed"


def confirm_unconfirmed(listed: set[str]) -> list[str]:
    """Jobs logged as APPROVED_UNCONFIRMED that Dice lists as applied become SUBMITTED. Returns "Company - Title" of each."""
    if not listed or not LOG_PATH.exists():
        return []
    with LOG_PATH.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields, rows = reader.fieldnames, list(reader)
    done = []
    for row in rows:
        m = GUID.search(row.get("URL") or "")
        if m and m.group(1).lower() in listed and row.get("Status") == "APPROVED_UNCONFIRMED":
            row["Status"] = "SUBMITTED"
            row["Notes"] = f"{row.get('Notes') or ''} | Confirmed: Dice lists it as applied"
            done.append(f"{row.get('Company')} - {row.get('Title')}")
    if done:
        tmp = LOG_PATH.with_suffix(".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        tmp.replace(LOG_PATH)
    return done
