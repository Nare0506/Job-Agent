#!/usr/bin/env python3
"""
export.py - Writes data.json for the view-only dashboard (index.html).

    python3 export.py <job-agent folder> <output file>

It is an allow-list: only the values named in this file leave the server. Left out on purpose:
Notes and match reasons (they quote your resume and your answers), the resume and cover letter
PDFs, run output and error texts, sync notes, and any link that isn't a public job posting. It
never opens your resume, profile, saved answers or .env. Plain standard library.
"""

from __future__ import annotations

import csv
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SITES = {"linkedin": "LinkedIn", "indeed": "Indeed", "dice": "Dice", "monster": "Monster",
         "ziprecruiter": "ZipRecruiter", "glassdoor": "Glassdoor", "google": "Google Jobs"}
PORTALS = ("linkedin", "indeed", "dice", "monster", "ziprecruiter")
# Pages anyone can open. Other addresses can carry application ids or sign-in tokens.
POSTING_PATHS = {"linkedin": "/jobs/view/", "dice": "/job-detail/", "ziprecruiter": "/c/", "monster": "/job-openings/",
                 "glassdoor": "/job-listing/"}
SYNC_RESULTS = {"applied_jobs", "no_applications", "login_required", "captcha_or_blocked", "other_page", "error"}
RUN_FIELDS = ("Started", "Label", "Submitted", "Needs You", "New Jobs", "Duplicates Skipped", "Submitted Jobs")


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8", errors="replace") as f:
        return [{k: v or "" for k, v in row.items() if isinstance(k, str)} for row in csv.DictReader(f)]


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _url(url: str):
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower()
    except ValueError:
        return None, ""
    return parsed, host[4:] if host.startswith("www.") else host


def _site(url: str, site: str = "") -> str:
    site = site.strip().lower()
    if site in SITES:
        return site
    parts = _url(url)[1].split(".")
    return next((key for key in SITES if key in parts), "")


def posting_link(url: str) -> str:
    """The public job posting, without tracking, or "" when the address is anything else."""
    parsed, host = _url(url)
    key = next((k for k in SITES if host == f"{k}.com" or host.endswith(f".{k}.com")), "")
    if not key or parsed.scheme not in {"http", "https"}:
        return ""
    if key == "indeed":
        job = parse_qs(parsed.query).get("jk", [""])[0]
        return f"https://{parsed.hostname}/viewjob?jk={job}" if re.fullmatch(r"[0-9a-f]{8,32}", job) else ""
    path = POSTING_PATHS.get(key)
    return f"https://{parsed.hostname}{parsed.path}" if path and parsed.path.startswith(path) else ""


def _score(text: str) -> int | None:
    try:
        return int(float(text))
    except (ValueError, OverflowError):
        return None


def jobs(agent_dir: Path) -> list[dict]:
    """One row per job (its latest result), like the dashboard's own list."""
    latest: dict[str, dict] = {}
    for i, row in enumerate(_rows(agent_dir / "applications_log.csv")):
        url, apply_url = row.get("URL", "").strip(), row.get("Apply URL", "").strip()
        site = _site(url, row.get("Site", ""))
        apply_host = _url(apply_url)[1]
        on_board = apply_url == url or (site and site in apply_host.split("."))
        status = row.get("Status", "").strip()
        pdf = re.match(r"PDF: ([^|]+?\.pdf)", row.get("Notes", ""))
        key = url.lower() or f"row-{i}"
        latest.pop(key, None)
        latest[key] = {
            "id": i,
            "date": row.get("Date", "")[:16],
            "company": row.get("Company", "")[:120],
            "title": row.get("Title", "")[:200],
            "url": posting_link(url),
            "score": _score(row.get("Match Score", "")),
            "status": status if re.fullmatch(r"[A-Z_]{1,40}", status) else "OTHER",
            "site": site,
            "site_name": SITES.get(site, "Unknown site"),
            "apply_where": "" if not apply_url else SITES[site] if on_board and site in PORTALS else apply_host,
            "has_resume": bool(pdf and (agent_dir / "output" / pdf[1]).is_file()),   # yes or no, never the name
        }
    return list(latest.values())


def runs(agent_dir: Path) -> dict:
    today = time.strftime("%Y-%m-%d")
    sent = sum(1 for r in _rows(agent_dir / "applications_log.csv")
               if r.get("Date", "").startswith(today) and r.get("Status", "").upper() in {"SUBMITTED", "APPROVED_UNCONFIRMED"})
    latest = []
    for row in _rows(agent_dir / "runs_log.csv")[-15:][::-1]:
        result = re.match(r"ok|stopped|interrupted", row.get("Result", ""))   # the rest can be an error text
        latest.append({**{k: row.get(k, "") for k in RUN_FIELDS}, "Result": result[0] if result else ""})
    return {"submitted_today": sent, "runs": latest}


def portals(agent_dir: Path) -> dict:
    apps = [{
        "id": i,
        "portal": row.get("Portal", "") if row.get("Portal", "") in PORTALS else "",
        "company": row.get("Company", "")[:120],
        "title": row.get("Title", "")[:200],
        "location": row.get("Location", "")[:80],
        "date": row.get("Date Applied", "")[:30],
        "status": row.get("Status", "")[:60],
        "url": posting_link(row.get("URL", "")),
        "synced": row.get("Last Synced", "")[:16],
    } for i, row in enumerate(_rows(agent_dir / "portal_applications.csv"))]
    state = {}
    for key, value in _json(agent_dir / "portal_sync_state.json").items():
        if key in PORTALS and isinstance(value, dict):
            result = value.get("result")
            state[key] = {"result": result if result in SYNC_RESULTS else "other_page", "last_sync": str(value.get("last_sync", ""))[:16]}
    return {"apps": apps, "state": state, "portals": {k: SITES[k] for k in PORTALS}}


def snapshot(agent_dir: Path) -> dict:
    config = _json(agent_dir / "config.json")
    try:
        min_score = int(config["tailoring"]["min_match_score"])
    except (KeyError, TypeError, ValueError):
        min_score = 7
    return {"updated": int(time.time()), "name": str(config.get("agent_name") or "").strip() or "JobAstra",
            "min_score": min_score, "jobs": jobs(agent_dir), "runs": runs(agent_dir), "portal": portals(agent_dir)}


def export(agent_dir: Path, target: Path) -> int:
    data = snapshot(agent_dir)
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.chmod(0o644)
    os.replace(tmp, target)
    return len(data["jobs"])


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: export.py <job-agent folder> <output file>")
    print(f"{export(Path(sys.argv[1]), Path(sys.argv[2]))} jobs exported")
