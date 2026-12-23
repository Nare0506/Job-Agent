import csv
import re
import sys
import time

import pytest

import dashboard


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(dashboard, "current_run", None)
    dashboard.app.config["TESTING"] = True
    return dashboard.app.test_client()


def auth():
    return {"X-Dashboard-Token": dashboard.TOKEN}


def write_log(sandbox, rows):
    with (sandbox / "applications_log.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["Date", "Company", "Title", "URL", "Match Score", "Status", "Notes", "Site", "Apply URL"])
        w.writeheader()
        w.writerows(rows)


def test_page_renders_with_token_and_name(client):
    r = client.get("/")
    assert r.status_code == 200
    assert dashboard.TOKEN.encode() in r.data and b"<title>JobAstra</title>" in r.data


def test_logo_files_linked_from_the_page_are_served(client):
    paths = set(re.findall(r'(?:src|href)="(/static/[^"]+)"', client.get("/").get_data(as_text=True)))
    assert paths == {"/static/jobastra-icon.svg", "/static/jobastra-icon-180.png"}
    for path in paths:
        assert client.get(path).status_code == 200


def test_page_uses_the_configured_match_threshold(client, sandbox):
    import json
    config = json.loads((sandbox / "config.json").read_text())
    config["tailoring"]["min_match_score"] = 8
    (sandbox / "config.json").write_text(json.dumps(config))
    assert dashboard.min_match_score() == 8
    assert b"const MIN_SCORE = 8;" in client.get("/").data
    (sandbox / "config.json").write_text("not json")
    assert dashboard.min_match_score() == 7


def test_other_hosts_are_refused(client):
    assert client.get("/", headers={"Host": "evil.example.com"}).status_code == 403
    assert client.get("/", headers={"Host": "localhost:8765"}).status_code == 200


@pytest.mark.parametrize("path", ["/api/run", "/api/run/input", "/api/run/stop", "/api/portals/sync", "/api/open-output"])
def test_actions_need_the_token(client, path):
    assert client.post(path, json={}).status_code == 403
    assert client.post(path, json={}, headers={"X-Dashboard-Token": "wrong"}).status_code == 403


def test_jobs_show_latest_row_per_job_with_pdfs(client, sandbox):
    folder = sandbox / "output" / "2026-12-19_Acme_SRE"
    folder.mkdir(parents=True)
    (folder / "Jane_Doe_Resume.pdf").write_bytes(b"%PDF-1.4")
    (folder / "Jane_Doe_Cover_Letter.pdf").write_bytes(b"%PDF-1.4")
    write_log(sandbox, [
        {"Company": "Acme", "Title": "SRE", "URL": "https://www.indeed.com/1", "Status": "ERROR", "Notes": "Scoring failed"},
        {"Company": "Acme", "Title": "SRE", "URL": "https://www.indeed.com/1", "Match Score": "8", "Status": "SUBMITTED",
         "Notes": "PDF: 2026-12-19_Acme_SRE/Jane_Doe_Resume.pdf | Reason: Strong fit | Confirmation seen",
         "Site": "indeed", "Apply URL": "https://acme.com/apply"},
        {"Company": "Beta", "Title": "Dev", "URL": "javascript:alert(1)", "Match Score": "n/a",
         "Status": "SKIPPED_LOW_SCORE", "Notes": "Needs Java"},
    ])
    jobs = client.get("/api/jobs").get_json()
    assert len(jobs) == 2
    acme = next(j for j in jobs if j["company"] == "Acme")
    assert (acme["status"], acme["score"], acme["reason"], acme["notes"]) == ("SUBMITTED", 8, "Strong fit", "Confirmation seen")
    assert acme["resume_pdf"] == "2026-12-19_Acme_SRE/Jane_Doe_Resume.pdf"
    assert acme["cover_pdf"] == "2026-12-19_Acme_SRE/Jane_Doe_Cover_Letter.pdf"
    assert acme["apply_where"] == "acme.com" and acme["needs_login"] is False
    beta = next(j for j in jobs if j["company"] == "Beta")
    assert beta["url"] == "" and beta["score"] is None and beta["reason"] == "Needs Java"

    r = client.get("/pdf/2026-12-19_Acme_SRE/Jane_Doe_Resume.pdf")
    assert r.status_code == 200 and r.mimetype == "application/pdf"


@pytest.mark.parametrize("path", ["/pdf/../config.json", "/pdf/..%2fconfig.json", "/pdf/../candidate_profile.pdf",
                                  "/pdf/x.txt"])
def test_pdf_route_cannot_leave_output_folder(client, sandbox, path):
    (sandbox / "candidate_profile.pdf").write_bytes(b"secret")
    assert client.get(path).status_code == 404


def test_runs_counts_submitted_today(client, sandbox):
    today = time.strftime("%Y-%m-%d")
    write_log(sandbox, [{"Date": f"{today} 04:10", "Status": "SUBMITTED"},
                        {"Date": f"{today} 04:20", "Status": "APPROVED_UNCONFIRMED"},
                        {"Date": "2020-01-01 04:20", "Status": "SUBMITTED"},
                        {"Date": f"{today} 04:30", "Status": "BLOCKED"}])
    assert client.get("/api/runs").get_json()["submitted_today"] == 2


def test_start_run_builds_the_command(client, monkeypatch):
    started = []

    class FakeRun:
        def __init__(self, cmd):
            started.append(cmd)
            self.running = True

    monkeypatch.setattr(dashboard, "Run", FakeRun)
    r = client.post("/api/run", json={"dry_run": True, "max_apps": 2, "hours_old": 48, "auto": True, "yes": True},
                    headers=auth())
    assert r.status_code == 200
    cmd = started[0]
    assert cmd[2].endswith("main.py")
    assert cmd[3:] == ["--dry-run", "--max-apps", "2", "--hours-old", "48", "--yes"]  # no --auto on a dry run
    # A second run while one is going is refused.
    assert client.post("/api/run", json={}, headers=auth()).status_code == 409


def test_bad_numbers_are_a_400_not_a_crash(client, monkeypatch):
    monkeypatch.setattr(dashboard, "Run", lambda cmd: pytest.fail("must not start"))
    assert client.post("/api/run", json={"max_apps": "lots"}, headers=auth()).status_code == 400


def test_portal_actions(client, monkeypatch):
    started = []
    monkeypatch.setattr(dashboard, "Run", lambda cmd: started.append(cmd) or type("R", (), {"running": True})())
    assert client.post("/api/portals/hack", json={}, headers=auth()).status_code == 404
    assert client.post("/api/portals/sync", json={"portal": "myspace"}, headers=auth()).status_code == 400
    assert client.post("/api/portals/sync", json={"portal": "dice"}, headers=auth()).status_code == 200
    assert started[0][-3:] == ["sync", "--portal", "dice"]


def test_input_without_a_run(client):
    assert client.post("/api/run/input", json={"text": "y"}, headers=auth()).status_code == 409


def test_real_run_relays_prompts_and_answers(sandbox):
    """Run a tiny script that prints the agent's prompts and reads answers, the way main.py does."""
    script = sandbox / "fake_main.py"
    script.write_text(
        "a = input('   Open browser and apply? Review the PDFs first. [y/N/q]: ')\n"
        "print('=' * 10)\nprint('READY TO SUBMIT - review')\n"
        "b = input('> ')\nprint(f'got {a} {b}')\n", encoding="utf-8")
    run = dashboard.Run([sys.executable, "-u", str(script)])
    try:
        wait_for(lambda: run.pending_prompt() == "apply")
        run.send("y")
        wait_for(lambda: run.pending_prompt() == "submit")
        run.send("y\nextra")  # newlines can't sneak in a second answer
        wait_for(lambda: not run.running)
        time.sleep(0.2)
        assert "got y y extra" in run.output
        assert run.pending_prompt() is None
        with pytest.raises(RuntimeError):
            run.send("y")
    finally:
        if run.running:
            run.proc.kill()


def wait_for(cond, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_portal_apps_endpoint(client, sandbox):
    with (sandbox / "portal_applications.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["Portal", "Company", "Title", "URL", "Status"])
        w.writeheader()
        w.writerow({"Portal": "dice", "Company": "Acme", "Title": "SRE", "URL": "https://dice.com/1", "Status": "Applied"})
    data = client.get("/api/portal-apps").get_json()
    assert data["apps"][0]["company"] == "Acme" and data["portals"]["dice"] == "Dice"


def test_finish_run_never_submits_by_itself(client, monkeypatch):
    started = []
    monkeypatch.setattr(dashboard, "_start_run", lambda cmd: started.append(cmd) or dashboard.jsonify({}))
    client.post("/api/run", json={"finish": True, "auto": True}, headers=auth())
    assert started[0][-1] == "--finish" and "--auto" not in started[0]


def test_sites_show_what_the_agent_sent_there_without_a_sync(client, sandbox):
    dice = lambda n, company, status: {"Date": "2026-12-22 16:00", "Company": company, "Title": "SRE", "Status": status, "Site": "dice",
                                       "URL": f"https://www.dice.com/job-detail/{n}", "Apply URL": f"https://www.dice.com/job-detail/{n}"}
    write_log(sandbox, [dice(1, "Acme", "SUBMITTED"), dice(2, "Beta", "SUBMITTED"), dice(3, "Gamma", "BLOCKED"),
                        {"Company": "Own Site", "Title": "SRE", "Status": "SUBMITTED", "Site": "indeed",
                         "URL": "https://www.indeed.com/viewjob?jk=1", "Apply URL": "https://own.com/1"}])
    with (sandbox / "portal_applications.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["Portal", "Company", "Title", "URL", "Status"])
        w.writeheader()
        w.writerow({"Portal": "dice", "Company": "Acme", "Title": "SRE", "URL": "", "Status": "Viewed"})
    apps = client.get("/api/portal-apps").get_json()["apps"]
    assert [(a["portal"], a["company"], a["status"]) for a in apps] == [("dice", "Acme", "Viewed"), ("dice", "Beta", "Sent, not seen on Dice yet")]
