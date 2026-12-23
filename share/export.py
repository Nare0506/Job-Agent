#!/usr/bin/env python3
"""
export.py - Writes the data for the view-only page: a small JSON file with job results.

    python3 export.py <job-agent folder> <output file>

It is an allow-list. Only the fields in ROW_FIELDS leave the server: when, company, job title,
match score, job site and a plain status. Everything else in applications_log.csv stays private,
in particular Notes, which quotes your resume, and the URLs. It never opens your resume, profile,
.env or the PDFs. Plain standard library.
"""

from __future__ import annotations

import csv
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROW_FIELDS = ("when", "company", "title", "score", "site", "status")

SITES = {"linkedin": "LinkedIn", "indeed": "Indeed", "dice": "Dice", "monster": "Monster",
         "ziprecruiter": "ZipRecruiter", "glassdoor": "Glassdoor", "google": "Google Jobs"}

# Status codes in applications_log.csv -> what your friend sees. Any other code shows as "Not submitted".
STATUSES = {"SUBMITTED": "Submitted", "SUBMITTED_WITHOUT_APPROVAL": "Submitted",
            "APPROVED_UNCONFIRMED": "Sent, not confirmed",
            "TAILORED_DRY_RUN": "Resume ready", "SKIPPED_LOW_SCORE": "Not a match", "JOB_CLOSED": "Job closed"}


def _when(text: str) -> int | None:
    """The log has the server's local time. Seconds since 1970 let the page show the reader's own."""
    try:
        return int(datetime.strptime(text.strip(), "%Y-%m-%d %H:%M").timestamp())
    except ValueError:
        return None


def _score(text: str) -> int | None:
    try:
        return int(float(text))
    except (ValueError, OverflowError):
        return None


def public_rows(log: Path) -> list[dict]:
    """One row per job (its latest result), newest first."""
    if not log.exists():
        return []
    latest: dict[str, dict] = {}
    with log.open(newline="", encoding="utf-8", errors="replace") as f:
        for i, row in enumerate(csv.DictReader(f)):
            row = {k: v or "" for k, v in row.items() if isinstance(k, str)}
            key = row.get("URL", "").strip().lower() or f"row-{i}"
            latest.pop(key, None)
            latest[key] = {
                "when": _when(row.get("Date", "")),
                "company": row.get("Company", "")[:120],
                "title": row.get("Title", "")[:200],
                "score": _score(row.get("Match Score", "")),
                "site": SITES.get(row.get("Site", "").strip().lower(), ""),
                "status": STATUSES.get(row.get("Status", "").strip().upper(), "Not submitted"),
            }
    return list(latest.values())[::-1]


def export(agent_dir: Path, target: Path) -> int:
    rows = public_rows(agent_dir / "applications_log.csv")
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_text(json.dumps({"updated": int(time.time()), "jobs": rows}, ensure_ascii=False), encoding="utf-8")
    tmp.chmod(0o644)
    os.replace(tmp, target)
    return len(rows)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: export.py <job-agent folder> <output file>")
    print(f"{export(Path(sys.argv[1]), Path(sys.argv[2]))} jobs exported")
