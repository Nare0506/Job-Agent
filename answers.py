"""
answers.py - Lets the browser agent answer application questions on its own.

When a form asks something the candidate profile doesn't cover directly ("How many years of
Terraform experience?", "Why do you want to work here?", "Are you comfortable with on-call?"),
the browser agent calls answer_question(). This module:

1. Reuses an earlier answer to the same question (saved_answers.json), so every application
   answers the same way.
2. Otherwise asks the AI (Gemini or Claude, see llm.py), with your candidate profile, your master resume and the job, to pick
   the answer. It must stay truthful: facts come only from the profile and resume, and
   legal answers (work authorization, sponsorship, criminal record, relatives at the company,
   non-competes...) come only from the profile. When the resume doesn't show a skill, the
   answer is the honest one ("No", "0 years", or "familiar, not used professionally").
3. Writes every question and answer to answers_log.csv, so you can check what was said for
   each application. To correct an answer for every later run, edit it in saved_answers.json and
   add "keep": true. Without that, answers are decided again when your resume or profile changes.

It also reads email verification codes (Greenhouse and others send one before Submit) from
your mailbox over IMAP, read-only, when EMAIL_IMAP_USER and EMAIL_IMAP_PASSWORD are set in .env.
"""

from __future__ import annotations

import csv
import email
import hashlib
import imaplib
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from pathlib import Path

from pydantic import BaseModel, Field

from llm import ClaudeBackend
from scraper import Job

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
SAVED_PATH = BASE_DIR / "saved_answers.json"
ANSWERS_LOG = BASE_DIR / "answers_log.csv"
ANSWER_FIELDS = ["Date", "Company", "Title", "Question", "Answer", "Source", "Confidence", "Reason"]

# Answers that depend on the job (essays, "why us") are never reused for another company.
# The word stems (interest, excit, motivat) match every form: interested, excites, motivation...
_JOB_SPECIFIC = re.compile(r"\b(why|interest\w*|excit\w*|motivat\w*|cover letter|tell us|describe|about this|our company|"
                           r"this role|this position)\b", re.I)


class Decision(BaseModel):
    answer: str = Field(description="The exact text to type, or the exact option label to pick")
    confidence: str = Field(description="high, medium or low")
    reason: str = Field(description="One sentence: which profile/resume fact the answer comes from")
    reusable: bool = Field(description="True if the same answer fits this question at any company")


def fingerprint(*sources) -> str:
    """Changes when the resume or profile changes, so nothing made from the old one is used again."""
    text = "\n".join(s if isinstance(s, str) else json.dumps(s, sort_keys=True) for s in sources)
    return hashlib.sha256(re.sub(r"\s+", " ", text).strip().encode("utf-8")).hexdigest()[:12]


def _norm_q(question: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", question.lower()).strip()


def load_saved() -> dict:
    try:
        data = json.loads(SAVED_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(question: str, answer: str, made_from: str = "") -> None:
    data = load_saved()
    data[_norm_q(question)] = {"question": question, "answer": answer, "made_from": made_from}
    SAVED_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def log_answer(job: Job, question: str, answer: str, source: str, confidence: str = "", reason: str = "") -> None:
    new = not ANSWERS_LOG.exists()
    with ANSWERS_LOG.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=ANSWER_FIELDS)
        if new:
            w.writeheader()
        w.writerow({"Date": datetime.now().strftime("%Y-%m-%d %H:%M"), "Company": job.company, "Title": job.title,
                    "Question": question[:500], "Answer": answer[:1000], "Source": source,
                    "Confidence": confidence, "Reason": reason[:300]})


SYSTEM = """You answer job application questions for the candidate, as the candidate would, so the
application can be submitted without them. Rules:
- Be truthful. Every fact must come from <candidate_profile> or <master_resume>. Never invent
  employers, skills, years, degrees, certifications, clearances, salaries or locations.
- Legal and eligibility questions (work authorization, visa, sponsorship now or in future, age,
  criminal history, relatives working at the company, non-compete, prior employment at the
  company, security clearance, consent to background check) are answered ONLY from the profile.
  If the profile doesn't cover one, pick the most conservative truthful option and set
  confidence low.
- Years of experience with a skill: count the time in roles of <master_resume> that mention it
  (dates are on each role). Total professional experience comes from the profile. Round down.
- Yes/No "do you have experience with X": Yes only if the resume shows X; otherwise No.
- Willingness questions (on-call, travel, relocation, hybrid/onsite, shift work) follow the
  profile's preferences; if not covered, answer Yes for on-call and up to 25% travel, and follow
  the profile's willing_to_relocate and remote_preference for location questions.
- Salary questions use the profile's desired_salary. If a number is required and the profile
  says "Negotiable", use the profile's salary_number if present, else pick the midpoint of any
  range the job description gives, else write "Negotiable".
- Free-text questions ("Why are you interested?", "Describe a project..."): 2-4 sentences in the
  first person, specific to the job, using only resume facts.
- Demographic / voluntary self-identification: use the profile's demographic defaults exactly.
- When options are given, answer with exactly one option label as written (or several for a
  multi-select, separated by "; ").
"""


class AnswerDesk:
    """Answers questions for one application. One instance per job."""

    def __init__(self, job: Job, profile: dict, master_resume: str, model: str, backend=None):
        # backend: an llm.GeminiBackend or llm.ClaudeBackend; without one, Claude with `model`.
        self.job = job
        self.profile = profile
        self.master_resume = master_resume
        self.made_from = fingerprint(master_resume, profile)
        self.model = model
        self.backend = backend or ClaudeBackend(model)

    def answer(self, question: str, options: str = "", field_type: str = "") -> str:
        key = _norm_q(question)
        saved = load_saved().get(key)
        if saved and not saved.get("keep") and saved.get("made_from") != self.made_from:
            saved = None   # decided from an earlier resume or profile
        if saved and not _JOB_SPECIFIC.search(question):
            ans = str(saved.get("answer", ""))
            log_answer(self.job, question, ans, "saved_answers.json", "high")
            return ans
        try:
            d = self._decide(question, options, field_type)
        except Exception as exc:
            logger.warning("Could not decide an answer: %s", exc)
            log_answer(self.job, question, "", "error", "", str(exc))
            return ("NO ANSWER (the decision service failed). If the question is optional, leave it blank; "
                    "if it is required, finish with status 'blocked' and say which question.")
        reusable = d.reusable and not _JOB_SPECIFIC.search(question) and d.confidence != "low"
        if reusable:
            _save(question, d.answer, self.made_from)
        log_answer(self.job, question, d.answer, getattr(self.backend, "name", "AI").lower(), d.confidence, d.reason)
        return f"{d.answer}\n(confidence: {d.confidence}; {d.reason})"

    def _decide(self, question: str, options: str, field_type: str) -> Decision:
        job = self.job
        prompt = (
            f"<job>\nTitle: {job.title}\nCompany: {job.company}\nLocation: {job.location}\n"
            f"Description:\n{job.description[:12000]}\n</job>\n\n"
            f"<question>{question}</question>\n"
            + (f"<field_type>{field_type}</field_type>\n" if field_type else "")
            + (f"<options>{options}</options>\n" if options else "")
            + "Answer it for the candidate."
        )
        return self.backend.parse(
            system=SYSTEM,
            context=f"<candidate_profile>\n{json.dumps(self.profile, indent=2)}\n</candidate_profile>\n"
                    f"<master_resume>\n{self.master_resume}\n</master_resume>",
            prompt=prompt, schema=Decision, effort="low", max_tokens=3000,
        )


# --------------------------------------------------------------------------------------
# Email verification codes (read-only IMAP)
# --------------------------------------------------------------------------------------
def email_configured() -> bool:
    return bool(os.environ.get("EMAIL_IMAP_USER") and os.environ.get("EMAIL_IMAP_PASSWORD"))


def _text_of(msg: email.message.Message) -> str:
    parts = []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() in {"text/plain", "text/html"}:
            try:
                payload = part.get_payload(decode=True) or b""
                parts.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
            except Exception:
                continue
    text = "\n".join(parts)
    text = re.sub(r"<style.*?</style>|<script.*?</script>", " ", text, flags=re.S | re.I)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))


_CODE_PATTERNS = [
    re.compile(r"\bcode\b[^:.]{0,80}:\s*\b([A-Za-z0-9]{4,10})\b", re.I),
    re.compile(r"(?:security|verification|confirmation|one[- ]time|access)\s+code[^A-Za-z0-9]{0,40}?\b([A-Za-z0-9]{4,10})\b", re.I),
    re.compile(r"\bcode\b[^A-Za-z0-9]{0,20}(?:is|:)\s*\b([A-Za-z0-9]{4,10})\b", re.I),
    re.compile(r"(?:into|in) the (?:security|verification) code field[^A-Za-z0-9]{0,10}\b([A-Za-z0-9]{4,10})\b", re.I),
]
_NOT_CODES = {"below", "above", "field", "please", "the", "your", "this", "here", "expires", "within"}


def find_code(text: str) -> str:
    for pat in _CODE_PATTERNS:
        for m in pat.finditer(text):
            code = m.group(1)
            if code.lower() not in _NOT_CODES and (any(c.isdigit() for c in code) or code.isupper() or len(code) == 8):
                return code
    return ""


def fetch_verification_code(since: datetime, sender_hint: str = "", wait_seconds: int = 120) -> str:
    """
    Wait up to wait_seconds for an email that arrived after `since` and contains a verification
    code; return the code or "". Read-only: the mailbox is opened with readonly=True, so emails
    aren't even marked as read.
    """
    host = os.environ.get("EMAIL_IMAP_HOST", "imap.gmail.com")
    user, password = os.environ.get("EMAIL_IMAP_USER", ""), os.environ.get("EMAIL_IMAP_PASSWORD", "")
    if not (user and password):
        return ""
    since_utc = since.astimezone(timezone.utc) - timedelta(minutes=2)
    deadline = time.time() + wait_seconds
    hint = sender_hint.lower().strip()
    while True:
        try:
            with imaplib.IMAP4_SSL(host, timeout=60) as imap:
                imap.login(user, password)
                imap.select("INBOX", readonly=True)
                day = since_utc.strftime("%d-%b-%Y")
                _, data = imap.search(None, f'(SINCE "{day}")')
                ids = (data[0] or b"").split()[-25:]
                for msg_id in reversed(ids):
                    _, parts = imap.fetch(msg_id, "(RFC822)")
                    raw = next((p[1] for p in parts if isinstance(p, tuple)), b"")
                    msg = email.message_from_bytes(raw)
                    try:
                        sent = email.utils.parsedate_to_datetime(msg.get("Date", ""))
                    except Exception:
                        continue
                    if sent is None or sent.astimezone(timezone.utc) < since_utc:
                        continue
                    sender = str(make_header(decode_header(msg.get("From", "")))).lower()
                    subject = str(make_header(decode_header(msg.get("Subject", ""))))
                    if hint and hint not in sender and hint not in subject.lower():
                        continue
                    code = find_code(subject + " " + _text_of(msg))
                    if code:
                        logger.info("Found a verification code in an email from %s", sender)
                        return code
        except Exception as exc:
            logger.warning("Could not read the mailbox: %s", exc)
            return ""
        if time.time() >= deadline:
            return ""
        time.sleep(10)
