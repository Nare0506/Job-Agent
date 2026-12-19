"""
tailor.py - Fit scoring, resume/cover-letter tailoring and PDF rendering.

1. score_job()       Claude rates the job 1-10 for fit against the master resume.
2. tailor_resume()   For jobs at or above the threshold, Claude rewrites (never invents)
                     resume content and drafts a short cover letter.
3. render_*_pdf()    reportlab turns the result into clean, ATS-friendly PDFs.

Anti-fabrication is enforced in two layers:
  * The prompt forbids adding any employer, title, date, metric, skill or credential
    that is not in the master resume.
  * Code-level guards drop experience entries whose company is not in the master resume
    and skills that do not appear in it, so a model slip cannot reach the PDF.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from xml.sax.saxutils import escape

import anthropic
from pydantic import BaseModel, Field
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import HRFlowable, ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer

from scraper import Job

logger = logging.getLogger(__name__)

# Server-side fallback: if the main model declines a request for policy reasons, the API
# retries on its default fallback model instead of returning a refusal.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


# --------------------------------------------------------------------------------------
# Structured output schemas (Claude's replies are validated against these)
# --------------------------------------------------------------------------------------
class FitScore(BaseModel):
    score: int = Field(description="Overall fit from 1 (no fit) to 10 (perfect fit)")
    reasoning: str = Field(description="Two or three sentences explaining the score")
    matching_qualifications: list[str]
    missing_qualifications: list[str]


class ExperienceEntry(BaseModel):
    title: str
    company: str
    location: str
    dates: str
    bullets: list[str]


class TailoredApplication(BaseModel):
    summary: str = Field(description="2-3 sentence professional summary aimed at this job")
    skills: list[str] = Field(description="Most relevant skills first, only ones in the master resume")
    experience: list[ExperienceEntry]
    education: list[str]
    projects: list[str]
    certifications: list[str]
    cover_letter: str = Field(description="Cover letter body, 150-250 words, paragraphs separated by blank lines")


# --------------------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------------------
def load_master_resume(base_dir: Path) -> str:
    """Load master_resume.json (preferred) or master_resume.txt as plain text for the prompt."""
    json_path, txt_path = base_dir / "master_resume.json", base_dir / "master_resume.txt"
    if json_path.exists():
        return json.dumps(json.loads(json_path.read_text(encoding="utf-8")), indent=2)
    if txt_path.exists():
        return txt_path.read_text(encoding="utf-8")
    raise FileNotFoundError(
        "Create master_resume.txt (copy master_resume.example.txt) or master_resume.json next to main.py"
    )


# --------------------------------------------------------------------------------------
# Claude calls
# --------------------------------------------------------------------------------------
class Tailor:
    def __init__(self, master_resume: str, model: str = "claude-opus-5-5"):
        # Reads ANTHROPIC_API_KEY (or an `ant auth login` profile) automatically.
        self.client = anthropic.Anthropic()
        self.model = model
        self.master_resume = master_resume

    def _parse(self, *, system: str, prompt: str, schema: type[BaseModel], effort: str, max_tokens: int):
        """One structured-output request with refusal handling."""
        response = self.client.beta.messages.parse(
            model=self.model,
            max_tokens=max_tokens,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            output_config={"effort": effort},
            system=[
                # The master resume is identical on every call, so cache it.
                {"type": "text", "text": system},
                {
                    "type": "text",
                    "text": f"<master_resume>\n{self.master_resume}\n</master_resume>",
                    "cache_control": {"type": "ephemeral"},
                },
            ],
            messages=[{"role": "user", "content": prompt}],
            output_format=schema,
        )
        if response.stop_reason == "refusal":
            raise RuntimeError("Claude declined this request")
        if response.stop_reason == "max_tokens" or response.parsed_output is None:
            raise RuntimeError(f"No valid structured output (stop_reason={response.stop_reason})")
        return response.parsed_output

    def score_job(self, job: Job) -> FitScore:
        system = (
            "You are a strict technical recruiter. Compare the candidate's master resume with the job "
            "description and rate the fit from 1 to 10. Weigh hard requirements (core skills, years of "
            "experience, seniority, required degrees or clearances, location/visa) most heavily. "
            "7 means a credible, competitive applicant; reserve 9-10 for near-perfect matches. "
            "Judge only on what the resume actually says."
        )
        prompt = _job_block(job) + "\nScore this job for the candidate."
        result = self._parse(system=system, prompt=prompt, schema=FitScore, effort="low", max_tokens=4000)
        result.score = max(1, min(10, result.score))
        return result

    def tailor(self, job: Job, candidate_name: str) -> TailoredApplication:
        system = (
            "You tailor resumes and write cover letters. ABSOLUTE RULE: never fabricate. Use only "
            "employers, job titles, dates, degrees, certifications, projects, metrics and skills that "
            "appear in the master resume. You may reorder, select, rephrase and emphasise existing "
            "facts using the job's vocabulary where it is truthful, but you must not add new tools, "
            "numbers, responsibilities or achievements. If the job asks for something the candidate "
            "lacks, leave it out; do not imply it. Keep every experience entry's company, title and "
            "dates exactly as written in the master resume. 3-5 bullets per role, most relevant first. "
            "The cover letter must be specific to the company and role, confident, under 250 words, "
            "with no placeholders, no greeting line and no signature (they are added separately)."
        )
        prompt = _job_block(job) + f"\nTailor the resume and write the cover letter for {candidate_name}."
        result = self._parse(
            system=system, prompt=prompt, schema=TailoredApplication, effort="medium", max_tokens=16000
        )
        return self._enforce_no_fabrication(result)

    def _enforce_no_fabrication(self, app: TailoredApplication) -> TailoredApplication:
        """Deterministic safety net on top of the prompt rules."""
        master = _norm(self.master_resume)
        master_words = set(master.split())

        kept_skills: list[str] = []
        dropped_tokens: list[str] = []
        for skill in app.skills:
            # Grouped entries like "AWS (EC2, S3, IAM)" or "Ansible / AAP" are checked one
            # token at a time, so a group survives as long as its parts are in the resume.
            tokens = _skill_tokens(skill)
            found = [t for t in tokens if _token_in_resume(t, master, master_words)]
            dropped_tokens += [t for t in tokens if t not in found]
            if not tokens or len(found) == len(tokens):
                kept_skills.append(skill)          # everything checks out: keep the original wording
            elif found:
                kept_skills.append(", ".join(found))  # keep only the verified parts
        if dropped_tokens:
            logger.warning("Dropped skills not found in master resume: %s", sorted(set(dropped_tokens)))
        app.skills = kept_skills

        kept_exp = [e for e in app.experience if _norm_loose(e.company) in _norm_loose(self.master_resume)]
        if len(kept_exp) != len(app.experience):
            logger.warning("Dropped experience entries whose company is not in the master resume")
        app.experience = kept_exp
        return app


# Words that carry no factual claim on their own, so they never need to be "found".
_FILLER = {"and", "or", "with", "the", "a", "an", "of", "for", "in", "on", "to", "via", "using",
           "etc", "including", "plus", "cli", "design", "engineering", "management", "basics"}


def _skill_tokens(skill: str) -> list[str]:
    """Split a grouped skill string into individual skills: separators , / ( ) ; | & + and ' and '."""
    parts = re.split(r"[,/;|()\[\]&]|\s\+\s|\band\b|\s-\s", skill, flags=re.IGNORECASE)
    return [p.strip(" .:-") for p in parts if _norm_loose(p) and set(_norm_loose(p).split()) - _FILLER]


def _token_in_resume(token: str, master: str, master_words: set[str]) -> bool:
    """True if the skill phrase appears in the resume, or every meaningful word of it does."""
    loose_token = _norm_loose(token)
    if re.search(rf"(?<![a-z0-9]){re.escape(loose_token)}(?![a-z0-9])", _norm_loose(master)):
        return True
    words = [w for w in loose_token.split() if w not in _FILLER]
    loose_words = set(_norm_loose(master).split())
    return bool(words) and all(w in loose_words or w in master_words for w in words)


def _job_block(job: Job) -> str:
    return (
        f"<job>\nTitle: {job.title}\nCompany: {job.company}\nLocation: {job.location}\n\n"
        f"Description:\n{job.description[:30000]}\n</job>\n"
    )


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def _norm_loose(text: str) -> str:
    """Lowercase, punctuation to spaces (keeping + # . inside words like C++, C#, Node.js)."""
    text = re.sub(r"[^a-z0-9+#.]+", " ", text.lower())
    text = re.sub(r"(?<![a-z0-9])\.|\.(?![a-z0-9])", " ", text)  # drop sentence dots
    return re.sub(r"\s+", " ", text).strip()


# --------------------------------------------------------------------------------------
# PDF rendering (reportlab)
# --------------------------------------------------------------------------------------
def _styles():
    base = getSampleStyleSheet()
    return {
        "name": ParagraphStyle("name", parent=base["Title"], fontSize=18, spaceAfter=2, alignment=TA_CENTER),
        "contact": ParagraphStyle("contact", parent=base["Normal"], fontSize=9, alignment=TA_CENTER,
                                  textColor=colors.HexColor("#444444")),
        "h2": ParagraphStyle("h2", parent=base["Heading2"], fontSize=11.5, spaceBefore=8, spaceAfter=2,
                             textColor=colors.HexColor("#1F3A5F")),
        "role": ParagraphStyle("role", parent=base["Normal"], fontSize=10, leading=13, spaceBefore=4),
        "body": ParagraphStyle("body", parent=base["Normal"], fontSize=9.5, leading=12.5),
        "letter": ParagraphStyle("letter", parent=base["Normal"], fontSize=10.5, leading=15, spaceAfter=10),
    }


def _header(profile: dict, st) -> list:
    p = profile["personal"]
    addr = p.get("address", {})
    bits = [", ".join(x for x in (addr.get("city"), addr.get("state")) if x),
            p.get("email"), p.get("phone"), p.get("linkedin_url"), p.get("github_url")]
    return [
        Paragraph(escape(p["full_name"]), st["name"]),
        Paragraph(escape("  |  ".join(b for b in bits if b)), st["contact"]),
        HRFlowable(width="100%", thickness=0.8, color=colors.HexColor("#1F3A5F"), spaceBefore=4, spaceAfter=4),
    ]


def _bullets(items: list[str], st) -> ListFlowable:
    return ListFlowable(
        [ListItem(Paragraph(escape(i), st["body"]), leftIndent=10) for i in items],
        bulletType="bullet", start="•", leftIndent=12, bulletFontSize=8,
    )


def _doc(path: Path) -> SimpleDocTemplate:
    return SimpleDocTemplate(str(path), pagesize=LETTER, leftMargin=0.7 * inch, rightMargin=0.7 * inch,
                             topMargin=0.6 * inch, bottomMargin=0.6 * inch)


def render_resume_pdf(app: TailoredApplication, profile: dict, path: Path) -> Path:
    st = _styles()
    story = _header(profile, st)
    story += [Paragraph("SUMMARY", st["h2"]), Paragraph(escape(app.summary), st["body"])]
    if app.skills:
        story += [Paragraph("SKILLS", st["h2"]), Paragraph(escape(" · ".join(app.skills)), st["body"])]
    if app.experience:
        story.append(Paragraph("EXPERIENCE", st["h2"]))
        for e in app.experience:
            story.append(Paragraph(
                f"<b>{escape(e.title)}</b> — {escape(e.company)}"
                f"<font color='#555555'>  |  {escape(e.location)}  |  {escape(e.dates)}</font>", st["role"]))
            story.append(_bullets(e.bullets, st))
    for title, items in (("PROJECTS", app.projects), ("EDUCATION", app.education),
                         ("CERTIFICATIONS", app.certifications)):
        if items:
            story += [Paragraph(title, st["h2"]), _bullets(items, st)]
    _doc(path).build(story)
    return path


def render_cover_letter_pdf(app: TailoredApplication, job: Job, profile: dict, path: Path) -> Path:
    st = _styles()
    story = _header(profile, st) + [Spacer(1, 12)]
    story.append(Paragraph(escape(f"Dear {job.company} Hiring Team,"), st["letter"]))
    for para in [p.strip() for p in app.cover_letter.split("\n\n") if p.strip()]:
        story.append(Paragraph(escape(para), st["letter"]))
    story += [Paragraph("Sincerely,", st["letter"]),
              Paragraph(escape(profile["personal"]["full_name"]), st["letter"])]
    _doc(path).build(story)
    return path


def safe_filename(*parts: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", "_".join(parts)).strip("_")[:80]
