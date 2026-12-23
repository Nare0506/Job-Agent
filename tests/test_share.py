"""The view-only page must never receive anything beyond the allow-listed fields."""
import csv
import importlib.util
import json
from pathlib import Path

SHARE = Path(__file__).resolve().parent.parent / "share"
spec = importlib.util.spec_from_file_location("share_export", SHARE / "export.py")
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)

FIELDS = ["Date", "Company", "Title", "URL", "Match Score", "Status", "Notes", "Site", "Apply URL"]


def write_log(folder, *rows):
    with (folder / "applications_log.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


def job(n, status="SUBMITTED", **extra):
    return {"Date": "2026-12-22 02:10", "Company": f"Company {n}", "Title": "Data Engineer", "URL": f"https://dice.com/PRIVATE{n}",
            "Match Score": "8", "Status": status, "Notes": "PDF: PRIVATE_Resume.pdf | Reason: PRIVATE", "Site": "dice",
            "Apply URL": "https://x.test/?token=PRIVATE", **extra}


def test_only_allowed_fields_leave_the_server(tmp_path):
    write_log(tmp_path, job(1), job(2, "SOME_NEW_PRIVATE_CODE"))
    out = tmp_path / "data.json"
    assert export.export(tmp_path, out) == 2
    text = out.read_text(encoding="utf-8")
    assert "PRIVATE" not in text
    data = json.loads(text)
    assert set(data) == {"updated", "jobs"}
    assert all(set(row) == set(export.ROW_FIELDS) for row in data["jobs"])
    assert [row["status"] for row in data["jobs"]] == ["Not submitted", "Submitted"]


def test_latest_result_per_job_newest_first(tmp_path):
    write_log(tmp_path, job(1, "ERROR"), job(2), job(1, "SUBMITTED"))
    rows = export.public_rows(tmp_path / "applications_log.csv")
    assert [(r["company"], r["status"]) for r in rows] == [("Company 1", "Submitted"), ("Company 2", "Submitted")]


def test_missing_log_and_half_written_rows(tmp_path):
    log = tmp_path / "applications_log.csv"
    assert export.public_rows(log) == []
    write_log(tmp_path, job(1, **{"Match Score": "", "Date": "soon"}))
    with log.open("a", encoding="utf-8") as f:
        f.write("2026-12-23 02:1")
    rows = export.public_rows(log)
    assert rows[1]["score"] is None and rows[1]["when"] is None and rows[0]["company"] == ""


def test_page_never_builds_html_from_job_text():
    page = (SHARE / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in page and "insertAdjacentHTML" not in page
