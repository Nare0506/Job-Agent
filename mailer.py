"""
mailer.py - Email the resumes a run tailored, so you get them without logging in to the server.

    python main.py --tailor-only --email

Uses the same mailbox settings as the emailed-code reader in .env (for Gmail, an App Password):

    EMAIL_IMAP_USER=you@gmail.com
    EMAIL_IMAP_PASSWORD=your-16-character-app-password
    EMAIL_TO=                     # optional: where to send (default: EMAIL_IMAP_USER)
    EMAIL_SMTP_HOST=              # optional: default smtp.gmail.com for Gmail addresses
    EMAIL_SMTP_PORT=465           # optional: 465 (SSL) or 587 (STARTTLS)

One email per run that tailored something (or that stopped with an error), with each job's link,
match score and reason, and its resume + cover letter PDFs attached. Runs that found nothing new
send nothing.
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


def _attachment_name(company: str, kind: str, original: Path) -> str:
    company = re.sub(r"[^A-Za-z0-9]+", "_", company).strip("_")[:40] or "Job"
    return f"{company}_{kind}{original.suffix}"


def build_message(tailored: list[dict], row: dict, result: str, name: str, settings: dict) -> EmailMessage:
    n = len(tailored)
    subject = f"Job Hunter: {n} tailored resume{'s' if n != 1 else ''}"
    if result != "ok":
        subject += f" (run {result[:60]})"
    lines = [f"Hi{(' ' + name.split()[0]) if name else ''},", ""]
    if n:
        lines.append(f"This run found {row.get('New Jobs', 0)} new jobs and tailored a resume and cover letter "
                     f"for {n} of them. Apply with the attached PDFs:")
    else:
        lines.append("This run didn't tailor any resumes.")
    if result != "ok":
        lines += ["", f"The run ended early: {result}"]
    lines.append("")
    for i, item in enumerate(tailored, 1):
        job = item["job"]
        lines += [f"{i}. {job.title} at {job.company} ({job.location})",
                  f"   Match: {item['score']}/10. {item['reasoning']}",
                  f"   Apply: {job.apply_url or job.url}", ""]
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


def email_results(tailored: list[dict], row: dict, result: str, name: str = "") -> bool:
    """Send the run's tailored resumes. Returns True if an email was sent."""
    if not tailored and result == "ok":
        return False
    settings = smtp_settings()
    if not settings:
        print("Not emailing the results: set EMAIL_IMAP_USER and EMAIL_IMAP_PASSWORD in .env (see mailer.py).")
        return False
    msg = build_message(tailored, row, result, name, settings)
    try:
        context = ssl.create_default_context()
        if settings["port"] == 465:
            with smtplib.SMTP_SSL(settings["host"], 465, context=context, timeout=60) as smtp:
                smtp.login(settings["user"], settings["password"])
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(settings["host"], settings["port"], timeout=60) as smtp:
                smtp.starttls(context=context)
                smtp.login(settings["user"], settings["password"])
                smtp.send_message(msg)
    except Exception as exc:
        logger.warning("Could not email the results: %s", exc)
        print(f"Could not email the results: {exc}")
        return False
    print(f"Emailed {len(tailored)} tailored resume(s) to {settings['to']}.")
    return True
