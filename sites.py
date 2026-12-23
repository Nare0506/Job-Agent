"""
sites.py - Which job site a job came from, where its application opens, and whether you
need to be logged in there. Plain standard library, so the dashboard can use it too.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
PORTAL_STATE_PATH = BASE_DIR / "portal_sync_state.json"

LOG_FIELDS = ["Date", "Company", "Title", "URL", "Match Score", "Status", "Notes", "Site", "Apply URL"]   # applications_log.csv

SITE_NAMES = {
    "linkedin": "LinkedIn",
    "indeed": "Indeed",
    "dice": "Dice",
    "monster": "Monster",
    "ziprecruiter": "ZipRecruiter",
    "glassdoor": "Glassdoor",
    "google": "Google Jobs",
}

# Sites where you send the application yourself. Indeed's terms prohibit automating Indeed Apply and LinkedIn's
# and Monster's prohibit bots, and each site can restrict your account for it.
# The agent still finds these jobs and makes the resume.
APPLY_YOURSELF_SITES = ("linkedin", "indeed", "monster")


_COMPANY_SUFFIX = re.compile(r"\b(inc|llc|ltd|corp|corporation|co|company|plc|lp|the)\b")


def job_identity(company: str, title: str) -> str:
    c = re.sub(r"[^a-z0-9]+", " ", (company or "").lower())
    c = re.sub(r"\s+", " ", _COMPANY_SUFFIX.sub(" ", c)).strip()
    t = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9+#]+", " ", (title or "").lower())).strip()
    return f"{c}|{t}" if c and t else ""


def _host(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def site_key(url: str = "", site: str = "") -> str:
    """'indeed', 'linkedin', ... from jobspy's site name, else from the listing URL."""
    site = (site or "").strip().lower()
    if site in SITE_NAMES:
        return site
    host = _host(url)
    parts = host.split(".")
    for key in SITE_NAMES:
        if key in parts:
            return key
    return ""


def site_name(key: str) -> str:
    return SITE_NAMES.get(key, key.title() if key else "Unknown site")


def apply_yourself(url: str, apply_url: str = "") -> str:
    """Name of the job site if the application opens on one where the agent must not apply, else ""."""
    parts = _host(apply_url or url).split(".")
    return next((site_name(key) for key in APPLY_YOURSELF_SITES if key in parts), "")


# Workday, iCIMS, Taleo and SuccessFactors usually want an account with a password, and Lever shows a CAPTCHA to
# applicants it doubts. The agent stops at both, so these jobs come after the other company sites.
_OFTEN_STOPS = ("myworkdayjobs.com", "myworkdaysite.com", "icims.com", "taleo.net", "successfactors.com", "lever.co")


def often_stops_the_agent(apply_url: str) -> bool:
    return f".{_host(apply_url)}".endswith(tuple(f".{h}" for h in _OFTEN_STOPS))


def _login_state(key: str) -> str:
    """What the last `portals.py sync` saw on that site: 'yes', 'no' or 'unknown'."""
    try:
        state = json.loads(PORTAL_STATE_PATH.read_text(encoding="utf-8")).get(key) or {}
    except Exception:
        return "unknown"
    result = state.get("result", "")
    if result == "login_required":
        return "no"
    if result in {"applied_jobs", "no_applications"}:
        return "yes"
    return "unknown"


def describe(url: str, apply_url: str | None = "", site: str = "") -> dict:
    """Where a job came from and what the application needs, for the terminal and dashboard.
    apply_url=None means it wasn't recorded (log rows written before this was added)."""
    key = site_key(url, site)
    name = site_name(key)
    if apply_url is None:
        return {"site": key, "site_name": name, "apply_where": "not recorded", "needs_login": None,
                "logged_in": "unknown",
                "hint": f"Found on {name}. Where the application opens wasn't recorded for this older row."}
    apply_host = _host(apply_url or url)
    on_board = not apply_url or apply_url == url or bool(key and key in apply_host.split("."))
    if on_board and key in {"indeed", "linkedin", "dice", "monster", "ziprecruiter"}:
        where = name
        needs_login = True
        logged_in = _login_state(key)
        if logged_in == "no":
            hint = f"Applies on {name}. The last sync found you NOT logged in to {name}: log in there first."
        elif logged_in == "yes":
            hint = f"Applies on {name}. You're logged in to {name} (seen at the last sync)."
        else:
            hint = f"Applies on {name}, so you need to be logged in to {name} (use \"Log in to job sites\")."
        if key in APPLY_YOURSELF_SITES:
            hint += f" You send this one yourself: the agent doesn't apply inside {name}."
    else:
        where = apply_host or "the company site"
        needs_login = False
        logged_in = "n/a"
        hint = (f"Found on {name}; applies on the company's own site ({where}). No {name} login needed, "
                "though the company site may ask you to create an account.")
    return {"site": key, "site_name": name, "apply_where": where, "needs_login": needs_login,
            "logged_in": logged_in, "hint": hint}


def split_notes(notes: str) -> tuple[str, str, str]:
    """Notes look like 'PDF: x.pdf | Reason: ... | agent notes' (older rows: just 'PDF: x.pdf')."""
    pdf, reason, rest = "", "", []
    for part in notes.split(" | "):
        if part.startswith("PDF: ") and not pdf:
            pdf = part[5:].strip()
        elif part.startswith("Reason: ") and not reason:
            reason = part[8:].strip()
        else:
            rest.append(part)
    return pdf, reason, " | ".join(rest).strip()
