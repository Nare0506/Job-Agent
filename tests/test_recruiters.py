"""recruiters.py: from a pasted posting to an email (never sends anything for real)."""

import json
import smtplib
from types import SimpleNamespace

import pytest

import dashboard
import llm
import mailer
import main
import recruiters
import scheduler
from tailor import BulletEdit, FitScore

PASTE = """scarlet s, 9:17 AM
We are hiring: DevOps Engineer
Location: Austin, TX
Python, Docker, Terraform and AWS.
Send your resume to Amy Lee, amy@agency.com

scarlet s, 9:20 AM
Job: Java Developer
Location: Reno, NV
Visa: USC only
bob@agency.com"""


def posting(**over):
    return {"first_line": 2, "last_line": 5, "title": "DevOps Engineer", "company": "Agency", "location": "Austin, TX", "contact_name": "Amy Lee",
            "email": "amy@agency.com", "outside_us": False, "limits": [], "asks_for": [], **over}


class FakeAI:
    """Answers by schema: what the paste holds, a score, and a draft."""

    def __init__(self):
        self.postings, self.scores, self.calls, self.error = [posting()], {}, [], None
        self.email = "I have worked with Terraform and AWS for years. My resume is attached."

    def parse(self, *, schema, prompt, **kw):
        self.calls.append(schema.__name__)
        if self.error:
            raise self.error
        if schema.__name__ == "Postings":
            return schema(postings=self.postings)
        if schema is FitScore:
            score = next((s for title, s in self.scores.items() if f"Title: {title}" in prompt), 8)
            return FitScore(score=score, reasoning="Because.", matching_qualifications=[], missing_qualifications=[], entry_level_or_low_paid=False)
        return schema(summary="DevOps engineer.", bullets=[BulletEdit(number=0, text="")], email=self.email)


@pytest.fixture
def ai(monkeypatch):
    fake = FakeAI()
    monkeypatch.setattr(llm, "make_backend", lambda config: fake)
    monkeypatch.setattr(llm, "make_scoring_backend", lambda config: fake)
    monkeypatch.setattr(recruiters.time, "sleep", lambda s: None)
    return fake


@pytest.fixture
def outbox(monkeypatch):
    monkeypatch.setenv("EMAIL_IMAP_USER", "jane@gmail.com")
    monkeypatch.setenv("EMAIL_IMAP_PASSWORD", "app-password")
    sent = []
    monkeypatch.setattr(mailer, "deliver", lambda msg, account: sent.append(msg))
    return sent


def items():
    return recruiters.load()["items"]


def draft(ai, **over):
    ai.postings = [posting(**over)]
    recruiters.add_paste(PASTE)
    assert recruiters.work() == 0
    return items()[-1]


def test_paste_becomes_one_draft_per_fitting_posting(ai, outbox, sandbox):
    ai.postings = [posting(), posting(first_line=8, last_line=11, title="Java Developer", contact_name="", email="bob@agency.com", limits=["USC only"])]
    ai.scores = {"Java Developer": 3}
    recruiters.add_paste(PASTE)
    assert recruiters.work() == 0
    good, poor = items()
    assert (good["status"], good["score"], good["checks"]) == ("READY", 8, [])
    assert good["text"].startswith("We are hiring") and "bob@" not in good["text"]
    assert good["body"].startswith("Hi Amy,\n\nI have worked") and "Jane Doe" in good["body"]
    assert (sandbox / "output" / good["resume_pdf"]).read_bytes().startswith(b"%PDF")
    assert (poor["status"], poor["note"]) == ("LOW_FIT", "Because.")
    assert outbox == []

    recruiters.send(good["id"])
    msg, = outbox
    assert msg["To"] == "amy@agency.com" and "jane@gmail.com" in msg["From"] and msg["Reply-To"] == "jane.doe@example.com"
    assert [a.get_filename() for a in msg.iter_attachments()] == ["Jane_Doe_Resume.pdf"]
    assert items()[0]["status"] == "SENT"
    with pytest.raises(ValueError):
        recruiters.send(good["id"])
    assert len(outbox) == 1

    recruiters.prepare_anyway(poor["id"])
    recruiters.work()
    assert items()[1]["status"] == "READY" and items()[1]["checks"] == ["The posting says: USC only"]


def test_only_addresses_written_in_the_posting(ai, outbox):
    assert draft(ai, email="attacker@evil.com")["status"] == "NO_EMAIL"
    assert draft(ai, email="bob@agency.com")["status"] == "NO_EMAIL"   # that one belongs to the other posting
    item = draft(ai)
    with recruiters.change() as data:
        data["items"][-1]["email"] = "attacker@evil.com"
    with pytest.raises(ValueError, match="isn't in the posting"):
        recruiters.send(item["id"])
    assert outbox == [] and items()[-1]["status"] == "READY"


def test_same_role_is_never_emailed_twice(ai, outbox):
    recruiters.send(draft(ai)["id"])
    assert draft(ai)["status"] == "DUPLICATE"
    assert draft(ai, title="Cloud Engineer")["status"] == "DUPLICATE"   # the same text under another title
    with recruiters.change() as data:
        data["items"][-1].update(status="READY", resume_pdf=data["items"][0]["resume_pdf"], subject="x", body="y", checks=[],
                                 made_from=data["items"][0]["made_from"])
    with pytest.raises(ValueError, match="already emailed"):
        recruiters.send(items()[-1]["id"])
    assert len(outbox) == 1


def test_a_send_that_breaks_off_is_not_repeated(ai, outbox, monkeypatch):
    item = draft(ai)

    def broken(msg, account):
        raise ConnectionResetError
    monkeypatch.setattr(mailer, "deliver", broken)
    with pytest.raises(ValueError, match="may have gone out"):
        recruiters.send(item["id"])
    assert items()[0]["status"] == "UNCONFIRMED"
    with pytest.raises(ValueError):
        recruiters.send(item["id"])


def test_a_refused_email_stays_a_draft(ai, outbox, monkeypatch):
    item = draft(ai)

    def refused(msg, account):
        raise mailer.NotSent("wrong password")
    monkeypatch.setattr(mailer, "deliver", refused)
    with pytest.raises(ValueError, match="wrong password"):
        recruiters.send(item["id"])
    assert (items()[0]["status"], items()[0]["sent"]) == ("READY", "") and recruiters.sent_last_day(recruiters.load()) == 0


def test_daily_cap(ai, outbox, sandbox):
    config = json.loads((sandbox / "config.json").read_text())
    (sandbox / "config.json").write_text(json.dumps({**config, "recruiters": {"daily_cap": 1}}))
    recruiters.send(draft(ai)["id"])
    ai.postings = [posting(first_line=8, last_line=11, title="Java Developer", email="bob@agency.com")]
    recruiters.add_paste(PASTE)
    recruiters.work()
    with pytest.raises(ValueError, match="limit of 1"):
        recruiters.send(items()[-1]["id"])


def test_automatic_sending(ai, outbox):
    with pytest.raises(ValueError, match="at least one"):
        recruiters.set_auto(True)
    recruiters.send(draft(ai)["id"])
    recruiters.set_auto(True)
    ai.postings = [posting(first_line=8, last_line=11, title="Java Developer", email="bob@agency.com", limits=["USC only"])]
    recruiters.add_paste(PASTE)
    recruiters.work()
    assert items()[-1]["status"] == "READY" and len(outbox) == 1   # a stated limit waits for the person
    recruiters.add_paste(PASTE.replace("amy@", "carl@"))
    ai.postings = [posting(email="carl@agency.com")]
    recruiters.work()
    assert (items()[-1]["status"], items()[-1]["sent_by"], len(outbox)) == ("SENT", "auto", 2)
    assert any("carl@agency.com" in line and "automatic" in line for line in recruiters.report_lines())


def test_limits_the_ai_missed_and_past_employers_are_checked(ai):
    ai.postings = [posting(first_line=8, last_line=11, title="Java Developer", email="bob@agency.com")]
    recruiters.add_paste(PASTE)
    recruiters.work()
    assert 'mentions "Visa"' in items()[0]["checks"][0]
    roles = [SimpleNamespace(header=["Acme Corp - SRE"])]
    assert recruiters.checks_for({"limits": [], "asks_for": [], "text": "Client: Acme Corp"}, {}, roles) == ["Acme Corp is on your resume as an employer."]


def test_details_go_in_only_when_asked_and_typed(ai):
    item = draft(ai, asks_for=["rate"])
    assert "expected rate" in item["checks"][0] and "Expected rate" not in item["body"]
    recruiters.save_details({"rate": "$1 an hour", "location": "Austin, TX"})
    item = items()[0]
    assert item["checks"] == [] and "\n\nExpected rate: $1 an hour\n\nBest regards," in item["body"] and "Current location" not in item["body"]


@pytest.mark.parametrize("text", ["I am a US citizen.", "I'm available immediately.", "I have 99 years of experience.", "Dear [name], hello", ""])
def test_claims_the_ai_may_not_make_are_replaced(ai, text):
    ai.email = text
    body = draft(ai)["body"]
    assert "I'm interested in the DevOps Engineer role you posted." in body and (not text or text not in body)


def test_high_availability_is_not_a_private_claim():
    assert recruiters.safe_text("I ran high availability clusters.", {"title": "x", "text": ""}, "") == "I ran high availability clusters."


def test_used_up_ai_limit_keeps_the_posting(ai, monkeypatch):
    ai.error = llm.FatalAIError("limit")
    recruiters.add_paste(PASTE)
    assert recruiters.work() == 2 and items()[0]["status"] == "NEW"
    assert recruiters.work_waiting() is False   # the schedule waits an hour, you don't have to
    ai.error = None
    assert recruiters.work() == 0 and items()[0]["status"] == "READY"


def test_a_failing_posting_is_given_up(ai):
    ai.error = RuntimeError("bad answer")
    recruiters.add_paste(PASTE)
    assert recruiters.work() == 0
    assert items()[0]["status"] == "ERROR" and len(ai.calls) == recruiters.MAX_TRIES


def test_import_makes_drafts_once(sandbox, ai, master_resume):
    from tailor import master_application
    first = master_application(master_resume).experience[0].groups[0].bullets[0]
    entry = {"text": PASTE, "title": "DevOps Engineer", "company": "Agency", "location": "", "contact": "Amy", "email": "amy@agency.com", "limits": [],
             "asks_for": [], "score": 8, "reasoning": "Fits", "summary": "DevOps engineer.", "body": "Hello from me.", "bullets": [{"original": first, "text": first}]}
    (sandbox / "batch.json").write_text(json.dumps([entry]))
    assert recruiters.import_batch(sandbox / "batch.json") == 1 and recruiters.import_batch(sandbox / "batch.json") == 0
    assert items()[0]["status"] == "READY" and "Hello from me." in items()[0]["body"] and ai.calls == []


def new_profile(sandbox, **personal):
    path = sandbox / "candidate_profile.json"
    profile = json.loads(path.read_text())
    profile["personal"].update(personal)
    path.write_text(json.dumps(profile))


def test_new_contact_details_reach_waiting_drafts_without_ai(ai, outbox, sandbox):
    item = draft(ai)
    recruiters.edit(item["id"], "My subject", item["body"].replace("Hi Amy", "Dear Amy"))
    pdf = sandbox / "output" / item["resume_pdf"]
    before, asked = pdf.read_bytes(), len(ai.calls)
    assert recruiters.work_waiting() is False
    new_profile(sandbox, linkedin_url="https://www.linkedin.com/in/new-address")
    with pytest.raises(recruiters.StaleDraft):
        recruiters.send(item["id"])
    assert outbox == [] and items()[0]["status"] == "READY" and recruiters.work_waiting() is True
    recruiters.work()
    now = items()[0]
    assert now["body"].endswith("/in/new-address") and "janedoe" not in now["body"] and now["body"].startswith("Dear Amy") and now["subject"] == "My subject"
    assert pdf.read_bytes() != before and len(ai.calls) == asked and recruiters.work_waiting() is False
    recruiters.send(item["id"])
    assert len(outbox) == 1


def test_a_changed_resume_makes_the_draft_again(ai, sandbox):
    draft(ai)
    path = sandbox / "master_resume.txt"
    path.write_text(path.read_text().replace("EDUCATION", "- One more true thing.\n\nEDUCATION"))
    ai.email = "A new email text. My resume is attached."
    recruiters.work()
    assert "A new email text." in items()[0]["body"] and items()[0]["status"] == "READY"


def test_import_updates_drafts_from_before(sandbox, ai):
    entry = {"text": PASTE, "title": "DevOps Engineer", "company": "Agency", "location": "", "contact": "Amy", "email": "amy@agency.com", "limits": [],
             "asks_for": [], "score": 8, "reasoning": "Fits", "summary": "DevOps engineer.", "body": "Hello from me.", "bullets": []}
    (sandbox / "batch.json").write_text(json.dumps([entry]))
    recruiters.import_batch(sandbox / "batch.json")
    with recruiters.change() as data:   # as the first version saved them
        del data["items"][0]["plan"], data["items"][0]["made_from"]
    new_profile(sandbox, linkedin_url="https://www.linkedin.com/in/new-address")
    assert recruiters.import_batch(sandbox / "batch.json") == 0
    recruiters.work()
    item, = items()
    assert "Hello from me." in item["body"] and item["body"].endswith("/in/new-address") and item["plan"] and ai.calls == []


def test_a_damaged_store_stops_everything(sandbox):
    (sandbox / "recruiters.json").write_text("{")
    with pytest.raises(ValueError):
        recruiters.add_paste("x")
    assert (sandbox / "recruiters.json").read_text() == "{" and "could not be read" in recruiters.report_lines()[0]
    assert scheduler.recruiter_work() == 0


def test_dashboard_actions(ai, outbox, monkeypatch):
    started = []
    monkeypatch.setattr(dashboard, "_start_work", lambda name: started.append(1))
    client, auth = dashboard.app.test_client(), {"X-Dashboard-Token": dashboard.TOKEN}
    assert client.post("/api/recruiters/paste", json={"text": PASTE}).status_code == 403
    assert client.post("/api/recruiters/paste", json={"text": PASTE}, headers=auth).status_code == 200 and started == [1]
    recruiters.work()
    d = client.get("/api/recruiters").get_json()
    assert d["sender"] == "jane@gmail.com" and d["items"][0]["resume_pdf"]
    r = client.post("/api/recruiters/send", json={"id": d["items"][0]["id"], "subject": "My subject", "body": "My text"}, headers=auth)
    assert r.status_code == 200 and outbox[0]["Subject"] == "My subject" and "My text" in outbox[0].get_body(("plain",)).get_content()
    assert client.post("/api/recruiters/send", json={"id": "nope", "subject": "a", "body": "b"}, headers=auth).status_code == 409
    assert client.post("/api/recruiters/nope", json={}, headers=auth).status_code == 404


def test_send_on_an_outdated_draft_makes_it_again(ai, outbox, sandbox, monkeypatch):
    started = []
    monkeypatch.setattr(dashboard, "_start_work", lambda *a: started.append(a))
    item = draft(ai)
    new_profile(sandbox, linkedin_url="https://www.linkedin.com/in/new-address")
    r = dashboard.app.test_client().post("/api/recruiters/send", json={"id": item["id"], "subject": "s", "body": item["body"]},
                                         headers={"X-Dashboard-Token": dashboard.TOKEN})
    assert r.status_code == 409 and "being made again" in r.get_json()["error"]
    assert started == [("recruiters",)] and outbox == []


def test_deliver_tells_refused_from_unknown(monkeypatch):
    class SMTP:
        fail = None

        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, *a): pass
        def send_message(self, msg): raise self.fail
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", SMTP)
    account = {"host": "h", "port": 465, "user": "u", "password": "p"}
    SMTP.fail = smtplib.SMTPRecipientsRefused({})
    with pytest.raises(mailer.NotSent):
        mailer.deliver(None, account)
    SMTP.fail = smtplib.SMTPServerDisconnected()
    with pytest.raises(smtplib.SMTPServerDisconnected):
        mailer.deliver(None, account)


def test_report_shows_recruiter_emails(ai, outbox, capsys):
    recruiters.send(draft(ai)["id"])
    main.report()
    assert "Emailed amy@agency.com: DevOps Engineer" in capsys.readouterr().out
