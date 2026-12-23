"""
dice_applied.py - Read your applied jobs from Dice's My Jobs page. No AI requests, and nothing is changed there.

The page is read by its links: every job links to /job-detail/<id>, and the agent's log has the same ids. A listed job
counts as applied if its card says "Applied", or if the list is clearly the applied one (at least half of it are jobs
that the agent submitted): Dice writes "Applied" on only a few of the cards. My Jobs opens on Saved Jobs, so without that check saved jobs could be taken for applied ones.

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
NEXT = re.compile(r"^\s*((go to )?(the )?next( page)?|(load|show|view|see) more( (applied )?jobs)?)\s*[›»>→]?\s*$", re.IGNORECASE)
# "Applied", "Applied on Dec 23", "Applied 2 days ago", but not a title such as "Applied AI Engineer".
APPLIED = re.compile(r"^\s*(you(['’]ve| have)? )?(already )?applied\s*($|[:|•·\d]|(on|today|yesterday|about|an?|just|"
                     r"jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec)\b)", re.IGNORECASE | re.MULTILINE)
GUID = re.compile(r"/job-detail/([0-9a-f-]{36})", re.IGNORECASE)
MAX_PAGES = 25
READ_SECONDS = 200   # main.py stops a sync after 300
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
            item = found.nth(i)
            if item.is_visible() and item.is_enabled() and item.get_attribute("aria-disabled") != "true":
                item.click(timeout=10_000)
                return True
    return False


def _turn_page(page, number: int) -> bool:
    """Go to the next page of the list: a "Next" or "Show more" control, else the page's number."""
    return _click(page, NEXT) or _click(page, re.compile(rf"^\s*((go to )?page )?{number}\s*$", re.IGNORECASE))


def _total(page) -> int:
    """How many applied jobs the tab says there are ("Applied Jobs (65)"), 0 if it doesn't."""
    for role in ("tab", "link", "button"):
        for name in page.get_by_role(role, name=TAB).all_inner_texts():
            if m := re.search(r"\d+", name):
                return int(m.group())
    return 0


def _note_page(page, what: str) -> None:
    """Names of the page's tabs and buttons only: they are needed to fix this script, and hold nothing private."""
    try:
        names = page.eval_on_selector_all("[role=tab], main button, main nav a, [aria-label*=page i], [class*=paginat i] *",
                                          "els => els.map(e => (e.innerText || e.getAttribute('aria-label') || '').trim().slice(0, 40)).filter((x, i, a) => x && a.indexOf(x) === i).slice(0, 25)")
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
    counts, pages, stop = [], 0, time.monotonic() + READ_SECONDS
    while pages < MAX_PAGES and time.monotonic() < stop:
        pages += 1
        before, still = len(jobs), 0
        for _ in range(40):   # lists that grow while you scroll, in the window or in a box of their own
            seen = len(jobs)
            jobs.update({j["id"]: j for j in page.evaluate(READ_JS) if j["id"] not in jobs})
            still = still + 1 if len(jobs) == seen else 0
            if still == 2 or time.monotonic() > stop:
                break
            page.evaluate("""() => { const a = [...document.querySelectorAll('a[href*="/job-detail/"]')].pop();
                                     if (a) a.scrollIntoView(); window.scrollTo(0, document.body.scrollHeight); }""")
            time.sleep(1)
        counts.append(len(jobs) - before)
        if len(jobs) == before or not _turn_page(page, pages + 1):
            break
        end = time.monotonic() + WAIT_SECONDS   # the server is slow: wait until the page shows other jobs
        while time.monotonic() < end and all(j["id"] in jobs for j in page.evaluate(READ_JS)):
            time.sleep(1)
    total = _total(page)
    if not jobs:
        _note_page(page, "no jobs listed")
        return "no_applications", [], "Dice lists no applied jobs"
    sent = {i for i, row in log.items() if row.get("Status") == "SUBMITTED"}
    submitted = len(sent & set(jobs))
    says_applied = {i for i, j in jobs.items() if APPLIED.search(j["card"])}
    applied_list = submitted * 2 >= len(jobs)
    kept = [j for i, j in jobs.items() if applied_list or i in says_applied]
    _note_page(page, f"{len(jobs)} listed, new per page {counts}, tab says {total or 'no number'}, {submitted} known as submitted, "
                     f"{len(says_applied)} say applied, {len(kept)} kept")
    if not kept:
        return "other_page", [], "Dice's list could not be recognized as your applied jobs (see logs/dice_applied.log)"
    return "applied_jobs", kept, (f"{len(kept)}{f' of {total}' if total > len(kept) else ''} applied jobs read from {pages} page(s)")


NOT_THERE = re.compile(r"job not found|no longer (?:available|active|accepting)|(?:job|position|posting) (?:has |is )?(?:been )?(?:expired|closed|filled|removed)", re.IGNORECASE)
APPLY = re.compile(r"^\s*(easy )?apply( now)?\s*$", re.IGNORECASE)
SAYS_SENT = re.compile(r"application submitted|already applied|you(?:['’]ve| have)? applied", re.IGNORECASE)


def job_page(page, job_id: str) -> str:
    """What Dice shows on the page of one job, for an application that isn't on the list. Only looks."""
    page.goto(f"https://www.dice.com/job-detail/{job_id}", wait_until="domcontentloaded", timeout=120_000)
    end = time.monotonic() + WAIT_SECONDS
    while True:
        text = page.title() + "\n" + page.evaluate("document.body.innerText").split("Job Details")[0]   # not the job's own text
        if NOT_THERE.search(text):
            return "closed"
        if SAYS_SENT.search(text) or APPLIED.search(text):
            return "applied"
        # Dice draws the Apply button first and changes it once it knows you, so wait before believing it.
        if time.monotonic() > end:
            button = any(page.get_by_role(role, name=APPLY).count() for role in ("button", "link"))
            return "open, shows Apply" if button else "can't tell"
        time.sleep(1)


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
