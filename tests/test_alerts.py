"""alerts.py: from job alert emails to the daily list (made-up emails, no mailbox, no AI)."""

import csv
import json
import re
from datetime import datetime, timedelta
from email.message import EmailMessage

import pytest

import ai_costs
import alerts
import dashboard
import llm
import mailer
import main
import recruiters
import scheduler
from scraper import load_processed
from tailor import BulletEdit, FitScore

LINKEDIN = """<html><head><style>.x{color:red}</style><title>Hidden</title></head><body>
<a href="https://www.linkedin.com/comm/feed/">LinkedIn</a>
<table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/4012345678/?trackingId=abc&amp;refId=x"><b>Senior DevOps Engineer</b></a></td></tr>
<tr><td>Northwind Traders &middot; Austin, TX (Hybrid)</td></tr><tr><td>$70/hr - $80/hr</td></tr></table>
<table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/platform-engineer-at-contoso-4099999999?x=1">Platform Engineer</a></td></tr><tr><td>Contoso, Inc.</td></tr></table>
<a href="https://www.linkedin.com/comm/psettings/email-unsubscribe?x=1">Unsubscribe</a></body></html>"""
INDEED = """<div><a href="https://www.indeed.com/rc/clk/dl?jk=0123456789abcdef&amp;from=ja&amp;tk=secret">Site Reliability Engineer</a><br>Fabrikam<br>Remote</div>
<div><a href="https://cts.indeed.com/v3/opaque">Platform Engineer</a><br>Contoso<br>Dallas, TX</div>
<div><a href="https://evil.example/x">Release Engineer</a><br>Tailspin<br>Remote<br>Email your resume to hr@tailspin.example</div>"""


def mail(sender, subject, body, key, auth="mx.google.com; dmarc=pass", when=None):
    m = EmailMessage()
    m["From"], m["Subject"], m["Message-ID"] = sender, subject, key
    m["Date"] = (when or datetime.now().astimezone()).strftime("%a, %d %b %Y %H:%M:%S %z")
    m["Authentication-Results"] = auth
    m.set_content("plain")
    m.add_alternative(body, subtype="html")
    return m


class FakeIMAP:
    """Read-only Gmail. Remembers which full emails were opened."""
    box, opened, error, selected = [], [], None, []

    def __init__(self, host, timeout=None): pass

    def login(self, user, password):
        if self.error:
            raise self.error

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\All \\HasNoChildren) "/" "[Gmail]/All Mail"']

    def select(self, name, readonly=False):
        assert readonly
        self.selected.append(name)
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b" ".join(str(n).encode() for n in range(len(self.box)))]
        n, what = int(args[0]), args[1]
        assert "PEEK" in what
        m = self.box[n]
        if "HEADER" in what:
            return "OK", [(b"x", "".join(f"{k}: {v}\r\n" for k, v in m.items() if k != "Content-Type").encode() + b"\r\n"), b")"]
        self.opened.append(m["Subject"])
        return "OK", [(b"x", m.as_bytes()), b")"]

    def logout(self): pass


class FakeAI:
    def __init__(self):
        self.calls, self.scores, self.error, self.fail_on = [], {}, None, ""
        self.jobs = {"Senior DevOps Engineer": dict(company="Northwind Traders", location="Austin, TX (Hybrid)", pay="$70/hr - $80/hr"),
                     "Platform Engineer": dict(company="Contoso"), "Site Reliability Engineer": dict(company="Fabrikam", location="Remote"),
                     "Release Engineer": dict(company="Tailspin", location="Remote", resume_email="hr@tailspin.example")}
        self.extra = []

    def parse(self, *, schema, prompt, **kw):
        self.calls.append(schema.__name__)
        if self.error and (not self.fail_on or self.fail_on == schema.__name__):
            raise self.error
        blank = dict(company="", location="", pay="", details="", link=-1, resume_email="")
        if schema.__name__ == "Listings":
            jobs = []
            for title, facts in self.jobs.items():
                if m := re.search(re.escape(title) + r"\s*(?:\[link (\d+)\])?", prompt):
                    jobs.append({**blank, **facts, "title": title, "link": int(m.group(1) or -1)})
            return schema(jobs=[*jobs, *({**blank, **e} for e in self.extra)])
        if schema.__name__ == "Scores":
            rows = re.findall(r"^(\d+)\. (.+?) \|", prompt, re.M)
            return schema(scores=[dict(number=int(n), score=self.scores.get(t, 8), reason="Same line of work.", entry_level_or_low_paid=False) for n, t in rows])
        if schema is FitScore:
            return FitScore(score=9, reasoning="Full text fits.", matching_qualifications=[], missing_qualifications=[], entry_level_or_low_paid=False)
        return schema(summary="DevOps engineer.", bullets=[BulletEdit(number=0, text="")], cover_letter="Hello.")


@pytest.fixture
def box(monkeypatch):
    FakeIMAP.box = [mail("LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>", "DevOps Engineer: 2 new jobs", LINKEDIN, "<l1>"),
                    mail("Indeed <donotreply@jobalert.indeed.com>", "3 new jobs", INDEED, "<i1>"),
                    mail("LinkedIn <messages-noreply@linkedin.com>", "You have a private message", "secret", "<m1>"),
                    mail("LinkedIn <jobs-noreply@linkedin.com>", "Your application was sent to Initech", "secret", "<a1>")]
    FakeIMAP.opened, FakeIMAP.error, FakeIMAP.selected = [], None, []
    monkeypatch.setattr(alerts.imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setenv("EMAIL_IMAP_USER", "jane@gmail.com")
    monkeypatch.setenv("EMAIL_IMAP_PASSWORD", "app-password")
    return FakeIMAP


@pytest.fixture
def ai(monkeypatch):
    fake = FakeAI()
    monkeypatch.setenv("GEMINI_API_KEY", "AIza" + "x" * 35)
    monkeypatch.setattr(llm, "GeminiBackend", lambda models, **kw: fake)
    monkeypatch.setattr(alerts, "full_text_from_dice", lambda item, config: ("", ""))
    return fake


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "deliver", lambda msg, account: sent.append(msg))
    return sent


@pytest.fixture
def on(box, ai, outbox):
    alerts.set_on(True)


def items(status=None):
    return {i["title"]: i for i in alerts.load()["items"] if not status or i["status"] == status}


def test_off_until_turned_on(box, ai, outbox, monkeypatch):
    assert alerts.work(now=True) == 0 and not box.selected and not alerts.work_waiting()
    monkeypatch.delenv("EMAIL_IMAP_USER")
    with pytest.raises(ValueError, match="No mailbox"):
        alerts.set_on(True)


def test_from_alert_emails_to_one_list(on, box, ai, outbox, sandbox):
    assert alerts.work(now=True) == 0
    assert sorted(box.opened) == ["3 new jobs", "DevOps Engineer: 2 new jobs"]   # the message and the application receipt stay closed
    assert box.selected == ['"[Gmail]/All Mail"']
    got = items()
    assert set(got) == {"Senior DevOps Engineer", "Platform Engineer", "Site Reliability Engineer", "Release Engineer"}
    assert {i["status"] for i in got.values()} == {"READY"}
    assert got["Senior DevOps Engineer"]["url"] == "https://www.linkedin.com/jobs/view/4012345678/"
    assert got["Senior DevOps Engineer"]["pay"] == "$70/hr - $80/hr"
    assert got["Site Reliability Engineer"]["url"] == "https://www.indeed.com/viewjob?jk=0123456789abcdef"
    release = got["Release Engineer"]   # its link led to another website
    assert not release["exact_link"] and release["url"].startswith("https://www.indeed.com/jobs?q=Release+Engineer")
    for item in got.values():
        assert (sandbox / "output" / item["resume_pdf"]).read_bytes().startswith(b"%PDF") and item["short"] and not item["cover_pdf"]

    msg, = outbox
    assert msg["Subject"] == "JobAstra: 4 jobs to apply to, resumes attached" and msg["To"] == "jane@gmail.com"
    assert len([a for a in msg.iter_attachments()]) == 4
    assert "https://www.linkedin.com/jobs/view/4012345678/" in msg.get_body(("plain",)).get_content()
    assert ai.calls.count("Listings") == 2 and ai.calls.count("Scores") == 1 and ai.calls.count("TailorPlan") == 4

    calls = len(ai.calls)
    assert alerts.work(now=True) == 0 and len(ai.calls) == calls and len(outbox) == 1   # the same emails aren't read or sent again


def test_a_job_that_asks_for_resumes_by_email_becomes_a_draft_that_waits(on):
    alerts.work(now=True)
    paste, = recruiters.load()["items"]
    assert paste["source"] == "alert" and "hr@tailspin.example" in paste["text"]
    checks = recruiters.checks_for({"limits": [], "asks_for": [], "text": "", "source": "alert"}, {}, [])
    assert "job alert email" in checks[0]


def test_made_up_jobs_and_facts_are_dropped(on, ai):
    ai.jobs = {"Platform Engineer": dict(company="Invented Corp", pay="$500/hr", resume_email="attacker@evil.example", location="Mars")}
    ai.extra = [dict(title="Kubernetes Engineer", company="Nowhere"), dict(title="Senior DevOps Engineer", company="Northwind Traders", link=999)]
    alerts.work(now=True)
    got = items()
    assert set(got) == {"Platform Engineer", "Senior DevOps Engineer"} and not recruiters.load()["items"]
    assert (got["Platform Engineer"]["company"], got["Platform Engineer"]["pay"], got["Platform Engineer"]["location"]) == ("", "", "")
    assert got["Senior DevOps Engineer"]["url"].endswith("/4012345678/")   # found by the words of the link


def test_leaves_out_what_is_applied_to_or_will_be_sent_on_dice(on, sandbox):
    with (sandbox / "applications_log.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, main.LOG_FIELDS)
        w.writeheader()
        w.writerow({"Company": "Northwind Traders Inc", "Title": "Senior DevOps Engineer", "URL": "https://www.dice.com/job-detail/1", "Status": "SUBMITTED"})
        w.writerow({"Company": "Fabrikam", "Title": "Site Reliability Engineer", "URL": "https://www.indeed.com/x", "Status": "SKIPPED_SITE"})
    (sandbox / "job_queue.json").write_text(json.dumps([{"job": {"company": "Contoso", "title": "Platform Engineer", "url": "https://www.dice.com/job-detail/2", "site": "dice"}}]))
    alerts.work(now=True)
    assert set(items()) == {"Site Reliability Engineer", "Release Engineer"}


def test_a_job_that_dice_took_later_leaves_the_list(on, sandbox):
    alerts.work(now=True)
    with (sandbox / "applications_log.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, main.LOG_FIELDS)
        w.writeheader()
        w.writerow({"Company": "Contoso", "Title": "Platform Engineer", "URL": "https://www.dice.com/job-detail/2", "Status": "SUBMITTED"})
    assert "Platform Engineer" not in {i["title"] for i in alerts.view()["items"]}
    assert "3 jobs" in alerts.report_lines()[0]


def test_only_the_best_get_a_resume(on, ai, sandbox):
    config = json.loads((sandbox / "config.json").read_text())
    (sandbox / "config.json").write_text(json.dumps({**config, "alerts": {"resumes_per_day": 2}}))
    ai.scores = {"Platform Engineer": 5, "Release Engineer": 6, "Site Reliability Engineer": 9}
    alerts.work(now=True)
    assert set(items("READY")) == {"Site Reliability Engineer", "Senior DevOps Engineer"}
    assert set(items("SCORED")) == {"Release Engineer"} and set(items("LOW_FIT")) == {"Platform Engineer"}
    alerts.want_resume(items()["Release Engineer"]["id"])
    assert alerts.work_waiting() and alerts.work(scheduled=True) == 0 and items()["Release Engineer"]["status"] == "READY"


def test_a_pasted_description_makes_a_closer_resume_and_a_letter(on):
    alerts.work(now=True)
    item = items()["Platform Engineer"]
    alerts.want_resume(item["id"], "Kubernetes and Terraform. " * 40)
    alerts.work()
    now = items()["Platform Engineer"]
    assert (now["score"], now["short"], now["wanted"]) == (9, False, False) and now["cover_pdf"]


def test_applied_is_logged_once_and_can_be_undone(on, sandbox):
    alerts.work(now=True)
    item = items()["Platform Engineer"]
    alerts.mark_applied(item["id"])
    with pytest.raises(ValueError):
        alerts.mark_applied(item["id"])
    urls, names = load_processed(sandbox / "applications_log.csv")
    assert item["url"].lower() in urls and "contoso|platform engineer" in names   # no run applies to it again
    job, = dashboard.load_jobs()
    assert (job["status"], job["resume_pdf"]) == ("SUBMITTED", item["resume_pdf"])
    assert dashboard.load_portal_apps()[0]["status"] == "Applied by you"
    alerts.undo(item["id"])
    assert items()["Platform Engineer"]["status"] == "READY" and load_processed(sandbox / "applications_log.csv") == (set(), set())
    assert "Platform Engineer" in {i["title"] for i in alerts.view()["items"]}


def test_used_up_ai_is_tried_again_and_then_the_list_goes_out(on, ai, outbox):
    ai.error, ai.fail_on = llm.FatalAIError("daily limit"), "Scores"
    assert alerts.work(now=True) == 2
    data = alerts.load()
    assert "in an hour" in data["error"] and data["last_run"] == "" and not alerts.work_waiting() and not outbox
    assert len(data["items"]) == 4   # read emails aren't lost
    ai.error = None
    with alerts.change() as data:
        data["retry_after"] = ""
    assert alerts.work(now=True) == 0 and len(outbox) == 1 and alerts.load()["error"] == ""
    assert ai.calls.count("Listings") == 2


def test_own_limit_keeps_the_rest_for_dice(on, ai, outbox, monkeypatch):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(ai_costs, "rows", lambda month="": [{"Work": "alerts", "Time": now}] * (56 + len(ai.calls)) + [{"Work": "scoring", "Time": now}] * 500)
    assert alerts.work(now=True) == 2
    assert len(items("READY")) == 1 and len(items("SCORED")) == 3 and len(outbox) == 1   # 2 to read, 1 to score, 1 resume
    assert alerts.load()["last_run"] and "tomorrow" in alerts.load()["error"]


def test_uses_only_the_free_flash_lite_models(monkeypatch, sandbox):
    monkeypatch.setenv("GEMINI_PAID_API_KEY", "AIza" + "y" * 35)
    used = []
    monkeypatch.setattr(llm, "GeminiBackend", lambda models, **kw: used.append((models, kw["work"])))
    alerts.make_tailor(json.loads((sandbox / "config.json").read_text()))
    assert all("lite" in m and not m.startswith(llm.PAID) for models, _ in used for m in models) and {w for _, w in used} == {"alerts"}


def test_mailbox_errors(on, box, outbox):
    box.error = alerts.imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")
    for n in range(alerts.MAX_TRIES):
        assert alerts.work(now=True) == 2
    assert "refused the sign-in" in alerts.load()["error"] and "tomorrow" in alerts.load()["error"] and not outbox
    assert "refused" in alerts.report_lines()[0] and "app-password" not in json.dumps(alerts.load())


def test_forged_and_broken_emails_dont_stop_the_others(on, box, monkeypatch):
    box.box.append(mail("LinkedIn <jobalerts-noreply@linkedin.com>", "Forged", LINKEDIN, "<f>", auth="mx.google.com; dmarc=fail (p=REJECT)"))
    real = alerts.readable
    monkeypatch.setattr(alerts, "readable", lambda m, site: (_ for _ in ()).throw(LookupError("charset")) if m["Subject"] == "3 new jobs" else real(m, site))
    assert alerts.work(now=True) == 0
    assert "Forged" not in box.opened and set(items()) == {"Senior DevOps Engineer", "Platform Engineer"}


@pytest.mark.parametrize("sender,subject,site", [
    ("LinkedIn <jobs-noreply@linkedin.com>", "New jobs similar to DevOps Engineer", "linkedin"),
    ("jobalerts-noreply@linkedin.com", "Security Engineer jobs in Austin", "linkedin"),
    ("Monster <monster@notifications.monster.com>", "Your new jobs", "monster"),
    ("Phil <phil@ziprecruiter.com>", "DevOps Engineer at Acme", "ziprecruiter"),
    ("alerts@ziprecruiter.com", "Reset your password", ""),
    ("jobalerts-noreply@linkedin.com.evil.example", "New jobs", ""),
    ("security-noreply@linkedin.com", "New sign-in", ""),
    ("friend@gmail.com", "job alert from linkedin.com", "")])
def test_which_emails_are_alerts(sender, subject, site):
    assert alerts.alert_site(sender, subject) == site


@pytest.mark.parametrize("url,site,link", [
    ("https://www.linkedin.com.evil.example/jobs/view/4012345678", "linkedin", ""),
    ("javascript:alert(1)", "indeed", ""),
    ("https://click.monster.com/f/a/xyz", "monster", "https://click.monster.com/f/a/xyz"),
    ("http://www.ziprecruiter.com/km/abc", "ziprecruiter", "https://www.ziprecruiter.com/km/abc"),
    ("https://www.indeed.com/x", "linkedin", "")])
def test_links_lead_only_to_the_site(url, site, link):
    assert alerts.job_link(url, site) == link


def test_when_the_list_is_due(monkeypatch, sandbox):
    at = lambda hhmm: monkeypatch.setattr(alerts, "_now", lambda: datetime.strptime(f"2026-12-24 {hhmm}", "%Y-%m-%d %H:%M"))
    data = {**alerts.load(), "on": True}
    at("06:59"); assert not alerts.due(data)
    at("07:00"); assert alerts.due(data) and not alerts.due({**data, "on": False})
    assert not alerts.due({**data, "last_run": "2026-12-24"}) and alerts.due({**data, "last_run": "2026-12-23"})
    assert not alerts.due({**data, "day": "2026-12-24", "tries": alerts.MAX_TRIES})


def test_old_jobs_leave_the_list(on):
    alerts.work(now=True)
    with alerts.change() as data:
        data["items"][0].update(listed="2026-01-01")
        data["items"][1].update(found=(datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d"))
        alerts._clean_up(data)
        assert data["items"][0]["status"] == "EXPIRED" and len(data["items"]) == 3


def test_the_dice_run_starts_whatever_happens_to_the_list(sandbox, monkeypatch):
    ran = []
    monkeypatch.setattr(scheduler, "due_slot", lambda *a: datetime(2026, 12, 24, 10, 0))
    monkeypatch.setattr(scheduler, "run_slot", lambda label, key: ran.append(label) or 0)
    (sandbox / "alerts.json").write_text("{")
    assert scheduler.tick() == 0 and ran == ["10:00"]
    (sandbox / "alerts.json").write_text('{"on": true}')
    monkeypatch.setattr(alerts, "work_waiting", lambda: True)

    def slow(*a, **k):
        raise scheduler.subprocess.TimeoutExpired("x", 1)
    monkeypatch.setattr(scheduler.subprocess, "run", slow)
    assert scheduler.tick() == 0 and ran == ["10:00", "10:00"]


def test_dashboard_actions(on, monkeypatch):
    started = []
    monkeypatch.setattr(dashboard, "_start_work", lambda *a: started.append(a))
    client, auth = dashboard.app.test_client(), {"X-Dashboard-Token": dashboard.TOKEN}
    assert client.post("/api/alerts/on", json={"on": True}).status_code == 403
    assert client.post("/api/alerts/on", json={"on": True}, headers=auth).status_code == 200 and started == [("alerts", "--now")]
    alerts.work(now=True)
    d = client.get("/api/alerts").get_json()
    assert d["on"] and d["mailbox"] == "jane@gmail.com" and ["Phone", "+1-555-123-4567"] in d["answers"]
    assert [s["recent"] for s in d["sites"]] == [True, True, False, False]
    item = d["items"][0]
    assert client.get(f"/pdf/{item['resume_pdf']}").status_code == 200
    assert client.post("/api/alerts/applied", json={"id": item["id"]}, headers=auth).status_code == 200
    assert client.post("/api/alerts/applied", json={"id": "nope"}, headers=auth).status_code == 409
    assert client.post("/api/alerts/nope", json={}, headers=auth).status_code == 404


def test_check_prints_no_subjects(box, capsys):
    assert alerts.check() == 0
    out = capsys.readouterr().out
    assert "LinkedIn      1 email(s), 2 link(s)" in out and "messages-noreply@linkedin.com" in out and "private message" not in out


def test_the_emailed_report_mentions_the_list(on, capsys):
    alerts.work(now=True)
    main.report()
    assert "4 jobs with a resume waiting for you" in capsys.readouterr().out
