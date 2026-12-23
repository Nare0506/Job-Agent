"""The view-only dashboard must never receive private details, and must have nothing that acts."""
import csv
import importlib.util
import json
from pathlib import Path

import pytest

SHARE = Path(__file__).resolve().parent.parent / "share"
spec = importlib.util.spec_from_file_location("share_export", SHARE / "export.py")
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)


def write(path, rows):
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def job(n, status="SUBMITTED", **extra):
    return {"Date": "2026-12-22 02:10", "Company": f"Company {n}", "Title": "Data Engineer",
            "URL": f"https://www.dice.com/job-detail/{n}?token=PRIVATE", "Match Score": "8", "Status": status,
            "Notes": "PDF: PRIVATE/PRIVATE_Resume.pdf | Reason: PRIVATE | PRIVATE", "Site": "dice",
            "Apply URL": "https://jobs.acme.test/PRIVATE?token=PRIVATE", **extra}


def test_nothing_private_leaves_the_server(tmp_path):
    (tmp_path / "output" / "PRIVATE").mkdir(parents=True)
    (tmp_path / "output" / "PRIVATE" / "PRIVATE_Resume.pdf").write_text("PRIVATE")
    write(tmp_path / "applications_log.csv", [job(1), job(2, "PRIVATE: odd text")])
    write(tmp_path / "runs_log.csv", [{"Started": "2026-12-22 02:00", "Label": "04:00", "Submitted": "1", "Submitted Jobs": "Company 1",
                                       "Result": "stopped: PRIVATE", "New Column": "PRIVATE"}])
    write(tmp_path / "portal_applications.csv", [{"Portal": "indeed", "Company": "Acme", "Title": "SRE", "Location": "Remote",
                                                  "Date Applied": "2026-12-01", "Status": "Applied", "URL": "https://my.indeed.com/PRIVATE",
                                                  "First Seen": "PRIVATE", "Last Synced": "2026-12-20 10:00"}])
    (tmp_path / "portal_sync_state.json").write_text(json.dumps(
        {"indeed": {"result": "applied_jobs", "last_sync": "2026-12-20 10:00", "note": "PRIVATE"}, "PRIVATE": {}}))
    (tmp_path / "config.json").write_text(json.dumps({"agent_name": "Astra", "tailoring": {"min_match_score": 5}, "x": "PRIVATE"}))
    out = tmp_path / "data.json"
    assert export.export(tmp_path, out) == 2
    text = out.read_text(encoding="utf-8")
    assert "PRIVATE" not in text
    data = json.loads(text)
    assert (data["name"], data["min_score"]) == ("Astra", 5)
    first = data["jobs"][0]
    assert first["url"] == "https://www.dice.com/job-detail/1" and first["has_resume"] is True
    assert first["apply_where"] == "jobs.acme.test"
    assert data["jobs"][1]["status"] == "OTHER"
    assert data["runs"]["runs"][0]["Result"] == "stopped"
    assert data["portal"]["state"] == {"indeed": {"result": "applied_jobs", "last_sync": "2026-12-20 10:00"}}


@pytest.mark.parametrize("url, link", [
    ("https://www.indeed.com/viewjob?jk=0123456789abcdef&from=PRIVATE", "https://www.indeed.com/viewjob?jk=0123456789abcdef"),
    ("https://www.linkedin.com/jobs/view/42/?trk=x", "https://www.linkedin.com/jobs/view/42/"),
    ("https://www.linkedin.com/in/someone", ""), ("javascript:alert(1)", ""), ("https://dice.com.evil.test/job-detail/1", ""),
    ("https://user:pw@www.dice.com/job-detail/1", "https://www.dice.com/job-detail/1"), ("http://[bad", ""), ("", ""),
])
def test_only_public_postings_are_linked(url, link):
    assert export.posting_link(url) == link


def test_latest_result_per_job_and_half_written_rows(tmp_path):
    assert export.jobs(tmp_path) == []
    log = tmp_path / "applications_log.csv"
    write(log, [job(1, "ERROR"), job(2, **{"Match Score": ""}), job(1)])
    with log.open("a", encoding="utf-8") as f:
        f.write("2026-12-23 02:1")
    rows = export.jobs(tmp_path)
    assert [(r["company"], r["status"], r["score"]) for r in rows] == [("Company 2", "SUBMITTED", None), ("Company 1", "SUBMITTED", 8), ("", "OTHER", None)]


def test_same_rows_as_the_dashboard(tmp_path, monkeypatch):
    import dashboard
    import sites
    monkeypatch.setattr(dashboard, "LOG_PATH", tmp_path / "applications_log.csv")
    monkeypatch.setattr(sites, "PORTAL_STATE_PATH", tmp_path / "none.json")
    write(tmp_path / "applications_log.csv", [job(1, "ERROR"), job(2, "BLOCKED", **{"Apply URL": "https://www.dice.com/apply/2"}), job(1)])
    same = ("date", "company", "title", "score", "status", "site", "site_name", "apply_where")
    assert [{k: r[k] for k in same} for r in export.jobs(tmp_path)] == [{k: r[k] for k in same} for r in dashboard.load_jobs()]


def test_page_has_nothing_that_acts():
    page = (SHARE / "index.html").read_text(encoding="utf-8")
    assert page.count("fetch(") == 1 and 'fetch("data.json"' in page
    for word in ("POST", "/api/", "/pdf/", "<form", "{{", "{%", "innerHTML", "insertAdjacentHTML", "XMLHttpRequest"):
        assert word not in page, word
