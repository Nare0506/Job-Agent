"""The shared page must follow the dashboard by itself, never show private details, and have nothing that acts."""
import csv
import importlib.util
import json
import re
from pathlib import Path

import pytest

import alerts
import dashboard
import recruiters
import sites

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("share_export", ROOT / "share" / "export.py")
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)
TEMPLATE = (ROOT / "templates" / "dashboard.html").read_text(encoding="utf-8")


def write(path, rows):
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


@pytest.fixture
def agent(tmp_path, monkeypatch):
    """An agent folder where everything that must stay private says PRIVATE."""
    for module in (dashboard, alerts, recruiters):
        monkeypatch.setattr(module, "BASE_DIR", tmp_path)
    for name, file in (("LOG_PATH", "applications_log.csv"), ("RUNS_PATH", "runs_log.csv"), ("OUTPUT_DIR", "output"),
                       ("PORTAL_APPS_PATH", "portal_applications.csv"), ("PORTAL_STATE_PATH", "portal_sync_state.json")):
        monkeypatch.setattr(dashboard, name, tmp_path / file)
    monkeypatch.setattr(sites, "PORTAL_STATE_PATH", tmp_path / "portal_sync_state.json")
    monkeypatch.setattr(recruiters, "smtp", lambda: {"user": "PRIVATE@mail.test"})
    monkeypatch.setattr(alerts, "mailbox", lambda: {"user": "PRIVATE@mail.test"})
    (tmp_path / "output" / "PRIVATE").mkdir(parents=True)
    (tmp_path / "output" / "PRIVATE" / "PRIVATE_Resume.pdf").write_text("PRIVATE")
    write(tmp_path / "applications_log.csv", [
        {"Date": "2026-12-22 02:10", "Company": f"Company {n}", "Title": "Data Engineer", "URL": f"https://www.dice.com/job-detail/{n}?t=PRIVATE",
         "Match Score": "8", "Status": status, "Notes": "PDF: PRIVATE/PRIVATE_Resume.pdf | Reason: PRIVATE | PRIVATE", "Site": "dice",
         "Apply URL": "https://jobs.acme.test/PRIVATE?token=PRIVATE"} for n, status in ((1, "SUBMITTED"), (2, "PRIVATE: odd text"))])
    write(tmp_path / "runs_log.csv", [{"Started": "2026-12-22 02:00", "Label": "04:00", "Submitted": "1", "Needs You": "0", "New Jobs": "2",
                                       "Duplicates Skipped": "0", "Submitted Jobs": "Company 1", "Result": "stopped: PRIVATE", "New": "PRIVATE"}])
    write(tmp_path / "portal_applications.csv", [{"Portal": "indeed", "Company": "Acme", "Title": "SRE", "Location": "Remote", "Date Applied": "2026-12-01",
                                                  "Status": "Applied", "URL": "https://my.indeed.com/PRIVATE", "Last Synced": "2026-12-20 10:00"}])
    (tmp_path / "portal_sync_state.json").write_text(json.dumps({"indeed": {"result": "applied_jobs", "last_sync": "2026-12-20 10:00", "note": "PRIVATE"}}))
    (tmp_path / "candidate_profile.json").write_text(json.dumps({"personal": {"full_name": "PRIVATE Person", "email": "PRIVATE@mail.test"}}))
    (tmp_path / "alerts.json").write_text(json.dumps({"on": True, "error": "PRIVATE", "items": [
        {"id": "a1", "title": "Platform Engineer", "company": "Globex", "location": "Remote", "pay": "$70/hr", "url": "https://www.linkedin.com/jobs/view/7/?trk=PRIVATE",
         "site": "linkedin", "score": 9, "status": "READY", "found": "2026-12-28", "reasoning": "PRIVATE", "note": "PRIVATE", "text": "PRIVATE",
         "resume_pdf": "PRIVATE/PRIVATE_Resume.pdf", "exact_link": False}]}))
    (tmp_path / "recruiters.json").write_text(json.dumps({"details": {"rate": "PRIVATE"}, "items": [
        {"id": f"r{n}", "title": "Cloud Engineer", "company": "Initech", "email": "PRIVATE@recruiter.test", "status": status, "score": 8, "sent": "",
         "added": "2026-12-28 09:00", "note": "PRIVATE", "checks": ["PRIVATE"], "text": "PRIVATE", "subject": "PRIVATE", "body": "PRIVATE"}
        for n, status in enumerate(("READY", "SENT"))]}))
    return tmp_path


def test_nothing_private_leaves_the_server(agent):
    api = export.read_api(dashboard.app.test_client())
    assert set(api) == set(export.PUBLIC)
    assert "PRIVATE" not in json.dumps(api)
    first, second = api["/api/jobs"]
    assert (first["company"], first["url"], first["score"]) == ("Company 1", "https://www.dice.com/job-detail/1", 8)
    assert first["resume_pdf"] == "yes" and second["status"] == "OTHER"
    assert api["/api/runs"]["runs"][0]["Result"] == "stopped"
    assert api["/api/alerts"]["items"][0]["url"] == "https://www.linkedin.com/jobs/view/7/"
    assert [i["status"] for i in api["/api/recruiters"]["items"]] == ["Draft ready", "SENT"]


def test_the_whole_export(agent, tmp_path_factory):
    web = tmp_path_factory.mktemp("web")
    (agent / "static").mkdir()
    (agent / "static" / "jobastra-icon.svg").write_text("<svg/>")
    export.export(agent, web)
    data = json.loads((web / "data.json").read_text(encoding="utf-8"))
    page = (web / "index.html").read_text(encoding="utf-8")
    assert set(data["api"]) == set(export.PUBLIC) and data["page"]
    assert dashboard.TOKEN not in page and 'let TOKEN = "";' in page
    assert (web / "static" / "jobastra-icon.svg").exists()
    assert not list(web.rglob("*.pdf")) and "PRIVATE" not in page


def test_contact_details_and_secrets_are_blotted_out_even_if_one_slips_through(agent):
    (agent / ".env").write_text("# note\nEMAIL_IMAP_HOST=imap.gmail.com\nGEMINI_API_KEY='AIzaVerySecret'\nSHORT=abc\n")
    values = export.private_values(agent)
    assert export.scrub('{"a": "private person, AIzaVerySecret, abc"}', values) == '{"a": "•••, •••, abc"}'


def test_a_section_without_data_is_hidden_with_its_menu_entry():
    page = export.make_page(TEMPLATE, {"/api/jobs": [], "/api/runs": {}})
    style = page[page.rindex("<style>"):page.rindex("</style>")]
    assert ", #daily, #jobs)" in style and "#recruiters)" not in style
    assert '"jobs"' in page and '"recruiters": "Job postings' not in page


def test_every_dashboard_section_is_either_shared_or_hidden():
    """If this fails, you added something to the dashboard. In share/export.py, either add it to SECTIONS and PUBLIC
    (picking only fields a stranger may see), or to HIDDEN or PRIVATE."""
    assert set(re.findall(r'<section class="card" id="([\w-]+)"', TEMPLATE)) == set(export.SECTIONS) | export.HIDDEN
    read = {p.split("?")[0] for p in re.findall(r'fetch\("(/[^"]*)"', TEMPLATE)}
    assert read <= set(export.PUBLIC) | export.PRIVATE, read


def test_a_newer_copy_in_the_agent_folder_takes_over(tmp_path):
    (tmp_path / "share").mkdir()
    copy = tmp_path / "share" / "export.py"
    assert export.newer_copy(tmp_path) is None
    copy.write_text("# the first version had no number\n")
    assert export.newer_copy(tmp_path) is None
    copy.write_text(f"VERSION = {export.VERSION}\n")
    assert export.newer_copy(tmp_path) == copy


@pytest.mark.parametrize("url, link", [
    ("https://www.indeed.com/viewjob?jk=0123456789abcdef&from=PRIVATE", "https://www.indeed.com/viewjob?jk=0123456789abcdef"),
    ("https://www.linkedin.com/jobs/view/42/?trk=x", "https://www.linkedin.com/jobs/view/42/"),
    ("https://www.linkedin.com/in/someone", ""), ("javascript:alert(1)", ""), ("https://dice.com.evil.test/job-detail/1", ""),
    ("https://user:pw@www.dice.com/job-detail/1", "https://www.dice.com/job-detail/1"), ("http://[bad", ""), ("", ""), (None, ""),
])
def test_only_public_postings_are_linked(url, link):
    assert export.posting_link(url) == link
