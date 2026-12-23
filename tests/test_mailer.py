"""mailer.py: the results email (never sends anything for real)."""

import pytest

import mailer
from conftest import make_job


@pytest.fixture
def mailbox(monkeypatch):
    for name in ("EMAIL_SMTP_USER", "EMAIL_SMTP_PASSWORD", "EMAIL_SMTP_HOST", "EMAIL_SMTP_PORT", "EMAIL_TO"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EMAIL_IMAP_HOST", "imap.gmail.com")
    monkeypatch.setenv("EMAIL_IMAP_USER", "jane@gmail.com")
    monkeypatch.setenv("EMAIL_IMAP_PASSWORD", "app-password")
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, **kw):
            sent.append({"host": host, "port": port})

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, user, password):
            sent[-1]["login"] = (user, password)

        def send_message(self, msg):
            sent[-1]["msg"] = msg

    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", FakeSMTP)
    return sent


def tailored(tmp_path, company="Acme Corp"):
    folder = tmp_path / company
    folder.mkdir()
    (folder / "Jane_Resume.pdf").write_bytes(b"%PDF resume")
    (folder / "Jane_Cover_Letter.pdf").write_bytes(b"%PDF cover")
    return {"job": make_job(company=company), "score": 8, "reasoning": "Strong AWS match.",
            "resume_pdf": folder / "Jane_Resume.pdf", "cover_pdf": folder / "Jane_Cover_Letter.pdf"}


def test_emails_tailored_resumes_with_pdfs(mailbox, tmp_path):
    items = [tailored(tmp_path), tailored(tmp_path, "Beta & Co")]
    assert mailer.email_results(items, {"New Jobs": 5}, "ok", "Jane Doe") is True
    sent = mailbox[0]
    assert (sent["host"], sent["port"], sent["login"]) == ("smtp.gmail.com", 465, ("jane@gmail.com", "app-password"))
    msg = sent["msg"]
    assert msg["To"] == "jane@gmail.com" and msg["Subject"] == "JobAstra: 2 resumes for you to apply with"
    body = msg.get_body(("plain",)).get_content()
    assert "Hi Jane," in body and "DevOps Engineer at Acme Corp" in body and "8/10" in body
    assert "https://acme.com/jobs/123" in body
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert names == ["Acme_Corp_Resume.pdf", "Acme_Corp_Cover_Letter.pdf", "Beta_Co_Resume.pdf", "Beta_Co_Cover_Letter.pdf"]


def test_nothing_new_sends_nothing(mailbox):
    assert mailer.email_results([], {}, "ok") is False
    assert mailbox == []


def test_a_stopped_run_is_reported(mailbox):
    assert mailer.email_results([], {}, "stopped: Gemini daily limit used up") is True
    assert "stopped" in mailbox[0]["msg"]["Subject"]


def test_without_mailbox_settings_nothing_is_sent(mailbox, monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("EMAIL_IMAP_PASSWORD")
    assert mailer.email_results([tailored(tmp_path)], {}, "ok") is False
    assert mailbox == [] and "EMAIL_IMAP_PASSWORD" in capsys.readouterr().out


def test_email_to_overrides_the_recipient(mailbox, monkeypatch):
    monkeypatch.setenv("EMAIL_TO", "other@example.com")
    assert mailer.smtp_settings()["to"] == "other@example.com"


def test_apply_mode_summary(mailbox, tmp_path):
    items = [{**tailored(tmp_path), "status": "SUBMITTED"}, {**tailored(tmp_path, "Beta"), "status": "LOGIN_REQUIRED"}]
    assert mailer.email_results(items, {"New Jobs": 4}, "ok") is True
    msg = mailbox[0]["msg"]
    assert msg["Subject"] == "JobAstra: 1 submitted, 1 resume for you to apply with"
    body = msg.get_body(("plain",)).get_content()
    assert "   Submitted\n" in body and "Needs you: the site wants you to log in" in body


def test_report_lists_submitted_first_and_what_was_left_out(mailbox, tmp_path):
    items = [{**tailored(tmp_path), "status": "BLOCKED"}, {**tailored(tmp_path, "Beta"), "status": "SUBMITTED"}]
    assert mailer.email_results(items, {"New Jobs": 4}, "ok", left_out=["3 below your match score"]) is True
    body = mailbox[0]["msg"].get_body(("plain",)).get_content()
    assert body.index("at Beta") < body.index("at Acme Corp") and "Not applied to:\n   3 below your match score" in body
    assert mailer.email_results([], {}, "ok", left_out=["3 below your match score"]) is True
