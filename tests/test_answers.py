import csv
import json
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime

import pytest

import answers
from answers import AnswerDesk, Decision, find_code


@pytest.mark.parametrize("text,code", [
    ("Your verification code is: 482913", "482913"),
    ("Your code is 482913. It expires in 10 minutes.", "482913"),
    ("Copy and paste this code into the security code field on your application: Xy7Kp9Qa", "Xy7Kp9Qa"),
    ("Enter the security code below. Security code: AB12CD", "AB12CD"),
    ("Your one-time code 739201 expires within 5 minutes", "739201"),
])
def test_find_code(text, code):
    assert find_code(text) == code


@pytest.mark.parametrize("text", [
    "Thanks for applying! We'll be in touch.",
    "Use the code below to continue. Code: please",
    "",
])
def test_find_code_none(text):
    assert find_code(text) == ""


def test_text_of_strips_html():
    msg = EmailMessage()
    msg.set_content("plain")
    msg.add_alternative("<html><style>p{}</style><p>Your <b>code</b> is: 991122</p></html>", subtype="html")
    text = answers._text_of(msg)
    assert "991122" in text and "<b>" not in text and "p{}" not in text


def decision(answer="Yes", confidence="high", reusable=True):
    return Decision(answer=answer, confidence=confidence, reason="Resume shows it", reusable=reusable)


def log_rows(sandbox):
    with (sandbox / "answers_log.csv").open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_answer_asks_claude_then_reuses_saved_answer(fake_claude, sandbox, job, profile, master_resume):
    fake_claude.reply(decision("5"))
    desk = AnswerDesk(job, profile, master_resume, "m")
    first = desk.answer("How many years of Python experience?", "", "text")
    assert first.startswith("5\n(confidence: high")
    assert "Python experience" in fake_claude.calls[0]["messages"][0]["content"]
    saved = json.loads((sandbox / "saved_answers.json").read_text())
    assert saved["how many years of python experience"]["answer"] == "5"

    # Same question, different punctuation and another company: no Claude call, same answer.
    from conftest import make_job
    again = AnswerDesk(make_job(company="Globex"), profile, master_resume, "m").answer("How many years of Python experience")
    assert again == "5"
    assert len(fake_claude.calls) == 1
    assert [r["Source"] for r in log_rows(sandbox)] == ["claude", "saved_answers.json"]


@pytest.mark.parametrize("question", [
    "Why do you want to work here?",
    "What interests you about this role?",
    "What excites you about joining us?",
    "Are you interested in this position?",
    "What motivates you to apply?",
    "Tell us about a project you led.",
])
def test_job_specific_questions_are_never_saved_or_reused(fake_claude, sandbox, job, profile, master_resume, question):
    fake_claude.reply(decision("Because...", reusable=True)).reply(decision("Different", reusable=True))
    desk = AnswerDesk(job, profile, master_resume, "m")
    desk.answer(question)
    assert not (sandbox / "saved_answers.json").exists()
    desk.answer(question)
    assert len(fake_claude.calls) == 2


def test_low_confidence_answers_are_not_saved(fake_claude, sandbox, job, profile, master_resume):
    fake_claude.reply(decision("No", confidence="low"))
    AnswerDesk(job, profile, master_resume, "m").answer("Do you hold a security clearance?")
    assert not (sandbox / "saved_answers.json").exists()


def test_answer_when_claude_fails(fake_claude, sandbox, job, profile, master_resume):
    fake_claude.fail(RuntimeError("boom"))
    ans = AnswerDesk(job, profile, master_resume, "m").answer("Do you know Go?")
    assert ans.startswith("NO ANSWER")
    assert log_rows(sandbox)[0]["Source"] == "error"


def test_corrupt_saved_answers_file_is_ignored(fake_claude, sandbox, job, profile, master_resume):
    (sandbox / "saved_answers.json").write_text("not json")
    fake_claude.reply(decision("Yes"))
    assert AnswerDesk(job, profile, master_resume, "m").answer("Can you work on-call?").startswith("Yes")


# ---- reading emailed codes (IMAP faked) -------------------------------------------------
def make_email(sent, sender, subject, body):
    msg = EmailMessage()
    msg["From"], msg["Subject"], msg["Date"] = sender, subject, format_datetime(sent)
    msg.set_content(body)
    return msg.as_bytes()


class FakeIMAP:
    mails: list[bytes] = []
    opened_readonly = None

    def __init__(self, host, timeout=None):
        self.host = host

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, password):
        pass

    def select(self, box, readonly=False):
        FakeIMAP.opened_readonly = readonly

    def search(self, charset, query):
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.mails)))]

    def fetch(self, msg_id, what):
        return "OK", [(b"1 (RFC822)", self.mails[int(msg_id) - 1])]


def test_fetch_verification_code_reads_only_new_matching_mail(monkeypatch):
    monkeypatch.setenv("EMAIL_IMAP_USER", "me@example.com")
    monkeypatch.setenv("EMAIL_IMAP_PASSWORD", "app-password")
    monkeypatch.setattr(answers.imaplib, "IMAP4_SSL", FakeIMAP)
    start = datetime.now(timezone.utc)
    FakeIMAP.mails = [
        make_email(start - timedelta(hours=1), "no-reply@greenhouse.io", "Security code", "Your code is: 111111"),
        make_email(start + timedelta(seconds=30), "news@shop.com", "Sale", "Your code is: 222222"),
        make_email(start + timedelta(seconds=40), "no-reply@greenhouse.io", "Security code", "Your code is: 333333"),
    ]
    assert answers.fetch_verification_code(start, "greenhouse", wait_seconds=0) == "333333"
    assert FakeIMAP.opened_readonly is True


def test_fetch_verification_code_without_settings_returns_nothing():
    assert answers.email_configured() is False
    assert answers.fetch_verification_code(datetime.now(timezone.utc), wait_seconds=0) == ""


def test_saved_answers_from_an_old_resume_are_decided_again_unless_kept(fake_claude, sandbox, job, profile, master_resume):
    q = "How many years of Python experience?"
    fake_claude.reply(answers.Decision(answer="5", confidence="high", reason="r", reusable=True))
    AnswerDesk(job, profile, master_resume, "m").answer(q)
    fake_claude.reply(answers.Decision(answer="8", confidence="high", reason="r", reusable=True))
    assert AnswerDesk(job, profile, master_resume + "\nmore", "m").answer(q).startswith("8")

    path = sandbox / "saved_answers.json"
    saved = json.loads(path.read_text())
    saved["how many years of python experience"] |= {"answer": "9", "keep": True}
    path.write_text(json.dumps(saved))
    assert AnswerDesk(job, profile, "another resume", "m").answer(q) == "9"
