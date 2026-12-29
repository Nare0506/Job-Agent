"""
mailer.py - Email the resumes a run tailored, so you get them without logging in to the server.

    python main.py --tailor-only --email

Uses the same mailbox settings as the emailed-code reader in .env (for Gmail, an App Password):

    EMAIL_IMAP_USER=you@gmail.com
    EMAIL_IMAP_PASSWORD=your-16-character-app-password
    EMAIL_TO=                     # optional: where to send (default: EMAIL_IMAP_USER)
    EMAIL_SMTP_HOST=              # optional: default smtp.gmail.com for Gmail addresses
    EMAIL_SMTP_PORT=465           # optional: 465 (SSL) or 587 (STARTTLS)

One email per run, with each job's result, link, match score and reason, its resume + cover letter
PDFs attached, and how many jobs were left out and why. Runs that found nothing at all send nothing.
"""

from __future__ import annotations

import logging
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_ATTACHED_JOBS = 15  # keeps the email well under Gmail's 25 MB limit


def smtp_settings() -> dict | None:
    user = os.environ.get("EMAIL_SMTP_USER") or os.environ.get("EMAIL_IMAP_USER") or ""
    password = os.environ.get("EMAIL_SMTP_PASSWORD") or os.environ.get("EMAIL_IMAP_PASSWORD") or ""
    if not user or not password:
        return None
    host = os.environ.get("EMAIL_SMTP_HOST") or ""
    if not host:
        imap = os.environ.get("EMAIL_IMAP_HOST") or ""
        if imap.startswith("imap."):
            host = "smtp." + imap[5:]
        elif user.lower().endswith(("@gmail.com", "@googlemail.com")):
            host = "smtp.gmail.com"
        else:
            return None
    return {"host": host, "port": int(os.environ.get("EMAIL_SMTP_PORT") or 465), "user": user,
            "password": password, "to": os.environ.get("EMAIL_TO") or user}


class NotSent(Exception):
    """The mail server refused the message or was never reached, so it certainly didn't go out."""


def deliver(msg: EmailMessage, settings: dict) -> None:
    """Send one message. Any error other than NotSent means: it may have gone out."""
    context = ssl.create_default_context()
    try:
        smtp = (smtplib.SMTP_SSL(settings["host"], 465, context=context, timeout=60) if settings["port"] == 465
                else smtplib.SMTP(settings["host"], settings["port"], timeout=60))
    except Exception as exc:
        raise NotSent(f"the mail server could not be reached ({exc})") from exc
    accepted = False
    try:
        with smtp:
            try:
                if settings["port"] != 465:
                    smtp.starttls(context=context)
                smtp.login(settings["user"], settings["password"])
            except Exception as exc:
                raise NotSent(f"the mailbox refused the sign-in ({exc})") from exc
            try:
                smtp.send_message(msg)
            except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
                raise NotSent(f"the mail server refused it ({exc})") from exc
            accepted = True
    except NotSent:
        raise
    except Exception:
        if not accepted:   # after that, only the goodbye failed
            raise


def _attachment_name(company: str, kind: str, original: Path) -> str:
    company = re.sub(r"[^A-Za-z0-9]+", "_", company).strip("_")[:40] or "Job"
    return f"{company}_{kind}{original.suffix}"


STATUS_TEXT = {
    "TAILORED": "Resume ready: apply with the attached PDFs",
    "APPLY_YOURSELF": "Resume ready: open the link and apply with the attached PDFs (the agent doesn't apply on this site)",
    "SUBMITTED": "Submitted",
    "APPROVED_UNCONFIRMED": "Submitted, but no confirmation page was seen: check it",
    "JOB_CLOSED": "The job no longer accepts applications",
    "ALREADY_APPLIED": "You had already applied",
    "LOGIN_REQUIRED": "Needs you: the site wants you to log in. Apply by hand with the attached PDFs",
    "BLOCKED": "Needs you: a CAPTCHA or a question only you can answer. Apply by hand with the attached PDFs",
    "NOT_SUBMITTED": "Not submitted. Apply by hand with the attached PDFs",
    "ERROR": "The agent hit an error. Apply by hand with the attached PDFs",
}
SUBMITTED = {"SUBMITTED", "APPROVED_UNCONFIRMED"}


def build_message(tailored: list[dict], row: dict, result: str, name: str, settings: dict,
                  left_out: list[str] | None = None, checked: list[str] | None = None,
                  recruiters: list[str] | None = None, alerts: list[str] | None = None) -> EmailMessage:
    tailored = sorted(tailored, key=lambda t: t.get("status") not in SUBMITTED)   # what was sent comes first
    n = len(tailored)
    submitted = sum(1 for t in tailored if t.get("status") in SUBMITTED)
    ready = sum(1 for t in tailored if t.get("status", "TAILORED") not in SUBMITTED | {"ALREADY_APPLIED", "JOB_CLOSED"})
    parts = []
    if submitted:
        parts.append(f"{submitted} submitted")
    if ready:
        parts.append(f"{ready} resume{'s' if ready != 1 else ''} for you to apply with")
    subject = "JobAstra: " + (", ".join(parts) or f"{n} job{'s' if n != 1 else ''}")
    if result != "ok":
        subject += f" (run {result[:60]})"
    lines = [f"Hi{(' ' + name.split()[0]) if name else ''},", ""]
    if n:
        lines.append(f"This run found {row.get('New Jobs', 0)} new jobs and made a tailored resume and cover "
                     f"letter for {n} of them:")
    else:
        lines.append("This run didn't tailor any resumes.")
    if result != "ok":
        lines += ["", f"The run ended early: {result}"]
    lines.append("")
    for i, item in enumerate(tailored, 1):
        job = item["job"]
        status = item.get("status", "TAILORED")
        lines += [f"{i}. {job.title} at {job.company} ({job.location})",
                  f"   {STATUS_TEXT.get(status, status)}",
                  f"   Match: {item['score']}/10. {item['reasoning']}",
                  f"   Link: {job.apply_url or job.url}", ""]
    if checked:
        lines += ["Check on Dice:", *(f"   {line}" for line in checked), ""]
    if recruiters:
        lines += ["Recruiters:", *(f"   {line}" for line in recruiters), ""]
    if alerts:
        lines += ["Job alerts:", *(f"   {line}" for line in alerts), ""]
    if left_out:
        lines += ["Not applied to:", *(f"   {line}" for line in left_out), ""]
    if n > MAX_ATTACHED_JOBS:
        lines.append(f"PDFs are attached for the first {MAX_ATTACHED_JOBS}; the rest are on the server in output/.")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings["user"]
    msg["To"] = settings["to"]
    msg.set_content("\n".join(lines))
    for item in tailored[:MAX_ATTACHED_JOBS]:
        for key, kind in (("resume_pdf", "Resume"), ("cover_pdf", "Cover_Letter")):
            path = Path(item[key])
            if path.is_file():
                msg.add_attachment(path.read_bytes(), maintype="application", subtype="pdf",
                                   filename=_attachment_name(item["job"].company, kind, path))
    return msg


def email_results(tailored: list[dict], row: dict, result: str, name: str = "",
                  left_out: list[str] | None = None, checked: list[str] | None = None,
                  recruiters: list[str] | None = None, alerts: list[str] | None = None) -> bool:
    """Send the run's tailored resumes. Returns True if an email was sent."""
    if not tailored and not left_out and result == "ok":
        return False
    settings = smtp_settings()
    if not settings:
        print("Not emailing the results: set EMAIL_IMAP_USER and EMAIL_IMAP_PASSWORD in .env (see mailer.py).")
        return False
    msg = build_message(tailored, row, result, name, settings, left_out, checked, recruiters, alerts)
    try:
        deliver(msg, settings)
    except Exception as exc:
        logger.warning("Could not email the results: %s", exc)
        print(f"Could not email the results: {exc}")
        return False
    print(f"Emailed {len(tailored)} tailored resume(s) to {settings['to']}.")
    return True
