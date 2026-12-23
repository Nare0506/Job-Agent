"""
tailor.py - Fit scoring, resume/cover-letter tailoring and PDF rendering.

1. score_job()       The AI (Gemini or Claude, see llm.py) rates the job 1-10 for fit against the master resume.
2. tailor()          For jobs at or above the threshold, the AI rewrites (never invents)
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

from pydantic import BaseModel, Field
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import HRFlowable, ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer

from llm import ClaudeBackend
from scraper import Job

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------------------
# Structured output schemas (the AI's replies are validated against these)
# --------------------------------------------------------------------------------------
class FitScore(BaseModel):
    score: int = Field(description="Overall fit from 1 (no fit) to 10 (perfect fit)")
    reasoning: str = Field(description="Two or three sentences explaining the score")
    matching_qualifications: list[str]
    missing_qualifications: list[str]
    entry_level_or_low_paid: bool = Field(description="True only if the job is clearly entry-level or its stated pay is low")


class ResumeCheck(BaseModel):
    score: int = Field(description="How well the tailored resume matches the job, from 1 to 10")
    show_better: list[str] = Field(description="Job requirements the MASTER resume supports but the tailored resume "
                                               "doesn't show or shows too weakly, with the fact to use")
    lacking: list[str] = Field(description="Job requirements the master resume doesn't support at all")


class SkillGroup(BaseModel):
    category: str = Field(description="Skill category, e.g. 'Cloud Platforms'")
    items: list[str] = Field(description="Skills in this category, most relevant to the job first")


class BulletGroup(BaseModel):
    heading: str = Field(description="Project heading exactly as in the master resume, or '' if the role has none")
    bullets: list[str]


class RoleRewrite(BaseModel):
    role_id: int = Field(description="The id of the role from <roles>")
    header: str = Field(description="The role's header line, copied exactly from the master resume")
    groups: list[BulletGroup]


class TailoredApplication(BaseModel):
    summary: str = Field(description="Professional summary aimed at this job, 3-5 sentences")
    skills: list[SkillGroup] = Field(description="Tech stack by category, only skills in the master resume")
    experience: list[RoleRewrite]
    education: list[str]
    projects: list[str] = Field(description="Standalone PROJECTS section bullets, if the master resume has one")
    certifications: list[str]
    cover_letter: str = Field(description="Cover letter body, 150-250 words, paragraphs separated by blank lines")


# Change this when resumes are made in a new way: saved jobs then get new PDFs instead of the old ones.
RESUME_FORMAT = "whole master resume, 10.5 pt"


class BulletEdit(BaseModel):
    number: int = Field(description="The bullet's number in <bullets>")
    text: str = Field(description="The same bullet, reworded for this job, with every fact and number it has")


class TailorPlan(BaseModel):
    """What changes for one job. Everything else comes from the master resume word for word, so nothing gets lost."""
    summary: str = Field(description="Professional summary aimed at this job, 4-6 sentences")
    bullets: list[BulletEdit] = Field(description="The 15 to 25 bullets that matter most for this job, most important first")
    cover_letter: str = Field(description="Cover letter body, 150-250 words, paragraphs separated by blank lines")


# --------------------------------------------------------------------------------------
# Roles in the master resume (kept exactly as written; only their bullet points change)
# --------------------------------------------------------------------------------------
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{4}"
_DATE_RANGE = re.compile(rf"{_MONTH}\s*[-\u2013\u2014to]+\s*(?:present|current|now|{_MONTH})", re.IGNORECASE)
_SECTION = re.compile(r"^[A-Z][A-Z &/]+$")


class MasterRole(BaseModel):
    header: list[str]               # 1 or 2 lines, rendered exactly as written
    groups: list[BulletGroup]       # project headings (may be '') with the master bullets


def parse_master_roles(master_text: str) -> list[MasterRole]:
    """
    Read the EXPERIENCE section of a plain-text resume. Supports both
        Company - Title                       Title | Company | Location | Jan 2022 - Present
        Sep 2024 - Present | Location         - bullet
        Project heading (optional)
        - bullet
    Returns [] if the section can't be read (then the model's headers are used as-is).
    """
    lines = [l.rstrip() for l in master_text.splitlines()]
    try:
        start = next(i for i, l in enumerate(lines) if l.strip().upper() in {"EXPERIENCE", "PROFESSIONAL EXPERIENCE", "WORK EXPERIENCE"})
    except StopIteration:
        return []
    body: list[str] = []
    for l in lines[start + 1:]:
        if _SECTION.match(l.strip()) and len(l.strip()) > 3 and not l.strip().startswith("-"):
            break
        body.append(l)

    roles: list[MasterRole] = []
    rows = [l.strip() for l in body if l.strip()]
    i = 0
    while i < len(rows):
        line = rows[i]
        nxt = rows[i + 1] if i + 1 < len(rows) else ""
        is_bullet = line.startswith(("-", "\u2022", "*"))
        if not is_bullet and _DATE_RANGE.search(line):           # one-line header with dates
            roles.append(MasterRole(header=[line], groups=[BulletGroup(heading="", bullets=[])]))
        elif not is_bullet and _DATE_RANGE.match(nxt):            # header line + dates line
            roles.append(MasterRole(header=[line, nxt], groups=[BulletGroup(heading="", bullets=[])]))
            i += 1
        elif roles and is_bullet:
            roles[-1].groups[-1].bullets.append(line.lstrip("-\u2022* ").strip())
        elif roles:                                                # project heading inside a role
            groups = roles[-1].groups
            if not groups[-1].bullets and not groups[-1].heading:
                groups[-1].heading = line
            else:
                groups.append(BulletGroup(heading=line, bullets=[]))
        i += 1
    for r in roles:
        r.groups = [g for g in r.groups if g.bullets or g.heading]
    return [r for r in roles if any(g.bullets for g in r.groups)]


def master_application(master_text: str) -> TailoredApplication:
    """The master resume as it is, ready for render_resume_pdf: nothing is tailored and no AI is asked."""
    sections: dict[str, list[str]] = {}
    name = ""
    for line in (l.strip() for l in master_text.splitlines()):
        if _SECTION.match(line) and len(line) > 3:
            name = line.removeprefix("PROFESSIONAL ").removeprefix("WORK ").removeprefix("TECHNICAL ")
            sections.setdefault(name, [])
        elif line and name:
            sections[name].append(line.lstrip("-\u2022* ").strip())
    roles = parse_master_roles(master_text)
    known = {"SUMMARY", "SKILLS", "EXPERIENCE", "EDUCATION", "CERTIFICATIONS", "PROJECTS"}
    if not roles or not sections.get("SUMMARY"):
        raise ValueError("The SUMMARY or EXPERIENCE section of the master resume could not be read")
    # The first all-caps line can be your name; any other section would be lost without a word.
    if lost := [s for s, lines in sections.items() if s not in known and lines and s != next(iter(sections))]:
        raise ValueError(f"Sections of the master resume that would be left out: {', '.join(lost)}")
    skills = [line.partition(":") for line in sections.get("SKILLS", [])]
    return TailoredApplication(
        summary=" ".join(sections["SUMMARY"]),
        skills=[SkillGroup(category=c.strip(), items=[i.strip()]) if i.strip() else SkillGroup(category="Skills", items=[c.strip()])
                for c, _, i in skills],
        experience=[RoleRewrite(role_id=n, header="\n".join(r.header), groups=r.groups) for n, r in enumerate(roles)],
        education=sections.get("EDUCATION", []), projects=sections.get("PROJECTS", []),
        certifications=sections.get("CERTIFICATIONS", []), cover_letter="")


def _roles_block(roles: list[MasterRole]) -> str:
    out = []
    for n, r in enumerate(roles):
        heads = [g.heading for g in r.groups if g.heading]
        out.append(f"role_id {n}: {r.header[0]}" + (f"  (project headings, in order: {heads})" if heads else ""))
    return "<roles>\n" + "\n".join(out) + "\n</roles>\n"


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
# AI calls
# --------------------------------------------------------------------------------------
class Tailor:
    def __init__(self, master_resume: str, model: str = "claude-opus-5-5", backend=None, scoring_backend=None):
        # backend: an llm.GeminiBackend or llm.ClaudeBackend (see llm.make_backend). Without one,
        # Claude is used with `model`.
        self.backend = backend or ClaudeBackend(model)
        self.scoring_backend = scoring_backend or self.backend
        self.master_resume = master_resume
        self.roles = parse_master_roles(master_resume)
        if not self.roles:
            logger.warning("Could not read the roles in the EXPERIENCE section; role headers come from the model")
        try:
            self.master = master_application(master_resume)
        except ValueError as exc:   # then the model writes the whole resume (_tailor_freely)
            logger.warning("%s", exc)
            self.master = None

    def _parse(self, *, system: str, prompt: str, schema: type[BaseModel], effort: str, max_tokens: int,
               backend=None):
        """One structured-output request (refusals and empty replies raise RuntimeError)."""
        return (backend or self.backend).parse(system=system, context=f"<master_resume>\n{self.master_resume}\n</master_resume>",
                                  prompt=prompt, schema=schema, effort=effort, max_tokens=max_tokens)

    def score_job(self, job: Job) -> FitScore:
        system = (
            "You are a strict technical recruiter. Compare the candidate's master resume with the job "
            "description and rate the fit from 1 to 10. Weigh hard requirements (core skills, years of "
            "experience, seniority, required degrees or clearances, location/visa) most heavily. "
            "7 means a credible, competitive applicant; reserve 9-10 for near-perfect matches. "
            "Being far overqualified is a poor fit too: if the job is clearly entry-level or junior (it asks "
            "for about 0-2 years, or its stated pay is at a junior level) and the candidate is well past that, "
            "score it 4 or lower. Missing pay or years is not a sign of a junior job. "
            "Set entry_level_or_low_paid to true only if the job says it is entry-level or junior, asks for no more "
            "than 2 years of experience, or states pay whose TOP end is $80,000 a year or less, or $40 an hour or "
            "less. A low fit alone, or missing pay, is not a reason. "
            "Judge only on what the resume actually says."
        )
        prompt = _job_block(job) + "\nScore this job for the candidate."
        result = self._parse(system=system, prompt=prompt, schema=FitScore, effort="low", max_tokens=4000,
                             backend=self.scoring_backend)
        result.score = max(1, min(10, result.score))
        return result

    def check_resume(self, job: Job, app: TailoredApplication) -> ResumeCheck:
        """Score the finished resume the way an employer's screening would."""
        system = (
            "You screen resumes for a recruiter. Rate how well <tailored_resume> matches the job from 1 to 10: do the "
            "summary, skills and bullet points show the job's required skills and duties, in the job's own words, most "
            "important first? 8 means it passes screening and gets a call. Be strict and don't round up. "
            "<master_resume> holds everything that is true about the candidate; use it only to say what the "
            "tailored resume could still show, and never suggest anything it doesn't support."
        )
        prompt = f"{_job_block(job)}<tailored_resume>\n{resume_text(app)}\n</tailored_resume>\nRate the tailored resume."
        check = self._parse(system=system, prompt=prompt, schema=ResumeCheck, effort="low", max_tokens=4000,
                            backend=self.scoring_backend)
        check.score = max(1, min(10, check.score))
        return check

    def tailor_to_target(self, job: Job, candidate_name: str, target: int = 8,
                         max_revisions: int = 2) -> tuple[TailoredApplication, ResumeCheck | None]:
        """Tailor, check, and revise with true facts only until the resume reaches `target`. Returns the best version."""
        best = self.tailor(job, candidate_name)
        try:
            check = self.check_resume(job, best)
            for _ in range(max_revisions):
                if check.score >= target or not check.show_better:   # nothing true left to add
                    break
                app = self.tailor(job, candidate_name, improve=check.show_better, previous=best)
                again = self.check_resume(job, app)
                if again.score <= check.score:
                    break
                best, check = app, again
        except Exception as exc:   # the resume itself is fine: apply with it
            logger.warning("Could not check the tailored resume: %s", exc)
            return best, None
        return best, check

    def tailor(self, job: Job, candidate_name: str, improve: list[str] | None = None,
               previous: TailoredApplication | None = None) -> TailoredApplication:
        """The whole master resume with the summary, the order and the wording of the key bullets fitted to the job."""
        if self.master is None:
            return self._tailor_freely(job, candidate_name, improve, previous)
        system = (
            "You tailor resumes and write cover letters. ABSOLUTE RULE: never fabricate. Use only facts in the master "
            "resume: no new tools, numbers, employers, responsibilities or achievements. If the job asks for something "
            "the candidate lacks, leave it out; do not imply it.\n"
            "The resume keeps every role, project and bullet of the master resume; you decide what comes first and how "
            "it is worded. Return (1) a summary for this job, (2) the bullets that matter most for this job, chosen "
            "from <bullets> by number, most important first, each reworded in the job's own vocabulary where that is "
            "truthful. Never shorten a bullet or drop a fact or number from it. Bullets you don't return stay as they "
            "are. (3) A cover letter, specific to the company and role, confident, under 250 words, with no "
            "placeholders, no greeting line and no signature (they are added separately)."
        )
        prompt = _job_block(job) + self._numbered_bullets() + f"\nTailor the resume and write the cover letter for {candidate_name}."
        if improve and previous:
            prompt += (f"\n<previous_version>\n{resume_text(previous)}\n</previous_version>\n"
                       "A recruiter said the previous version should show these better. Work them in where the master "
                       "resume supports them, and ignore any that it doesn't:\n- " + "\n- ".join(improve))
        plan = self._parse(system=system, prompt=prompt, schema=TailorPlan, effort="medium", max_tokens=12000)
        return self._apply_plan(plan, job)

    def _numbered_bullets(self) -> str:
        out, n = [], 0
        for role in self.master.experience:
            out.append(role.header.replace("\n", " | "))
            for group in role.groups:
                out += [f"  {group.heading}"] if group.heading else []
                for bullet in group.bullets:
                    out.append(f"  [{n}] {bullet}")
                    n += 1
        return "<bullets>\n" + "\n".join(out) + "\n</bullets>\n"

    def _apply_plan(self, plan: TailorPlan, job: Job) -> TailoredApplication:
        app = self.master.model_copy(deep=True)
        master = _norm(self.master_resume)
        if plan.summary.strip() and not _numbers(plan.summary) - _numbers(self.master_resume):
            app.summary = plan.summary.strip()
        app.cover_letter = plan.cover_letter
        chosen = {e.number: (rank, e.text.strip()) for rank, e in reversed(list(enumerate(plan.bullets)))}
        n = 0
        for role in app.experience:
            for group in role.groups:
                rows = []
                for i, original in enumerate(group.bullets):
                    rank, text = chosen.get(n, (len(plan.bullets) + 1, original))
                    if _is_environment(original):   # the list of tools closes the role
                        rank, text = len(plan.bullets) + 2, original
                    rows.append((rank, i, text if _same_facts(original, text, master) else original))
                    n += 1
                group.bullets = [text for _, _, text in sorted(rows)]
        wanted = _norm_loose(f"{job.title} {job.description}")
        asked = lambda item: f" {_norm_loose(item)} " in f" {wanted} " if _norm_loose(item) else False
        for group in app.skills:
            items = [i.strip() for i in re.split(r",\s*(?![^()]*\))", ", ".join(group.items)) if i.strip()]
            group.items = sorted(items, key=lambda i: not asked(i))   # stable: the job's own tools first
        app.skills.sort(key=lambda g: -sum(asked(i) for i in g.items))
        return app

    def _tailor_freely(self, job: Job, candidate_name: str, improve: list[str] | None = None,
               previous: TailoredApplication | None = None) -> TailoredApplication:
        system = (
            "You tailor resumes and write cover letters. ABSOLUTE RULE: never fabricate. Use only "
            "employers, job titles, dates, degrees, certifications, projects, metrics and skills that "
            "appear in the master resume. You may reorder, select, rephrase and emphasise existing "
            "facts using the job's vocabulary where it is truthful, but you must not add new tools, "
            "numbers, responsibilities or achievements. If the job asks for something the candidate "
            "lacks, leave it out; do not imply it.\n"
            "WHAT YOU MAY CHANGE: only (1) the professional summary, (2) the tech stack / skills section "
            "(choose and order categories and skills so the job's stack comes first) and (3) the bullet "
            "points under each role's projects. WHAT YOU MUST NOT CHANGE: the roles themselves. Return "
            "every role listed in <roles>, in the same order, with its header copied exactly, and the "
            "same project headings in the same order. Keep roughly the same number of bullets per "
            "project as the master resume, most relevant to this job first. Education and "
            "certifications are copied exactly from the master resume.\n"
            "The cover letter must be specific to the company and role, confident, under 250 words, "
            "with no placeholders, no greeting line and no signature (they are added separately)."
        )
        prompt = (_job_block(job) + _roles_block(self.roles)
                  + f"\nTailor the resume and write the cover letter for {candidate_name}.")
        if improve and previous:
            prompt += (f"\n<previous_version>\n{resume_text(previous)}\n</previous_version>\n"
                       "A recruiter said the previous version should show these better. Work them in where the master "
                       "resume supports them, and ignore any that it doesn't:\n- " + "\n- ".join(improve))
        result = self._parse(
            system=system, prompt=prompt, schema=TailoredApplication, effort="medium", max_tokens=20000
        )
        return self._lock_roles(self._enforce_no_fabrication(result))

    def _lock_roles(self, app: TailoredApplication) -> TailoredApplication:
        """Put back every role exactly as in the master resume; only the bullets may differ."""
        if not self.roles:
            return app
        by_id = {r.role_id: r for r in app.experience}
        locked: list[RoleRewrite] = []
        for n, master in enumerate(self.roles):
            rewrite = by_id.get(n)
            got = {_norm_loose(g.heading): g for g in (rewrite.groups if rewrite else [])}
            groups = []
            for gi, mg in enumerate(master.groups):
                g = got.get(_norm_loose(mg.heading))
                if g is None and rewrite and len(rewrite.groups) == len(master.groups):
                    g = rewrite.groups[gi]
                bullets = [b.strip() for b in (g.bullets if g else []) if b.strip()] or mg.bullets
                groups.append(BulletGroup(heading=mg.heading, bullets=bullets))
            locked.append(RoleRewrite(role_id=n, header="\n".join(master.header), groups=groups))
        app.experience = locked
        return app

    def _enforce_no_fabrication(self, app: TailoredApplication) -> TailoredApplication:
        """Deterministic safety net on top of the prompt rules."""
        master = _norm(self.master_resume)
        master_words = set(master.split())

        dropped_tokens: list[str] = []
        kept_groups: list[SkillGroup] = []
        for group in app.skills:
            kept_skills: list[str] = []
            for skill in group.items:
                # Grouped entries like "AWS (EC2, S3, IAM)" or "Ansible / AAP" are checked one
                # token at a time, so a group survives as long as its parts are in the resume.
                tokens = _skill_tokens(skill)
                found = [t for t in tokens if _token_in_resume(t, master, master_words)]
                dropped_tokens += [t for t in tokens if t not in found]
                if not tokens or len(found) == len(tokens):
                    kept_skills.append(skill)          # everything checks out: keep the original wording
                elif found:
                    kept_skills.append(", ".join(found))  # keep only the verified parts
            if kept_skills:
                kept_groups.append(SkillGroup(category=group.category, items=kept_skills))
        if dropped_tokens:
            logger.warning("Dropped skills not found in master resume: %s", sorted(set(dropped_tokens)))
        app.skills = kept_groups
        return app


# Words that carry no factual claim on their own, so they never need to be "found".
_FILLER = {"and", "or", "with", "the", "a", "an", "of", "for", "in", "on", "to", "via", "using",
           "etc", "including", "plus", "cli", "design", "engineering", "management", "basics"}


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:[.,]\d+)*", text))


def _is_environment(bullet: str) -> bool:
    return bool(re.match(r"(?:environment|tech stack|technologies)\b[^:]{0,20}:", bullet, re.I))


def _same_facts(original: str, text: str, master: str) -> bool:
    """False if a reworded bullet lost much of its text or a number, or names a number or tool it shouldn't."""
    if text == original:
        return True
    if len(text) < 0.75 * len(original) or _numbers(text) != _numbers(original):
        return False
    # Names (words with a capital or digit after the first word) must be somewhere in the master resume.
    names = [w.strip(".,;:()'\"") for w in re.split(r"[\s/]+", text)[1:]]
    return all(w.lower() in master for w in names if re.search(r"[A-Z0-9]", w))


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


def resume_text(app: TailoredApplication) -> str:
    """The tailored resume as plain text, for the check."""
    lines = ["SUMMARY", app.summary, "", "SKILLS", *(f"{g.category}: {', '.join(g.items)}" for g in app.skills), "", "EXPERIENCE"]
    for role in app.experience:
        lines.append(role.header)
        for group in role.groups:
            lines += [group.heading] if group.heading else []
            lines += [f"- {b}" for b in group.bullets]
    for title, items in (("PROJECTS", app.projects), ("EDUCATION", app.education), ("CERTIFICATIONS", app.certifications)):
        if items:
            lines += ["", title, *items]
    return "\n".join(lines)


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
        "contact": ParagraphStyle("contact", parent=base["Normal"], fontSize=10, alignment=TA_CENTER,
                                  textColor=colors.HexColor("#444444")),
        "h2": ParagraphStyle("h2", parent=base["Heading2"], fontSize=12.5, spaceBefore=10, spaceAfter=3, keepWithNext=1,
                             textColor=colors.HexColor("#1F3A5F")),
        "role": ParagraphStyle("role", parent=base["Normal"], fontSize=11, leading=14.5, spaceBefore=7, keepWithNext=1),
        "body": ParagraphStyle("body", parent=base["Normal"], fontSize=10.5, leading=14),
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
        story.append(Paragraph("TECHNICAL SKILLS", st["h2"]))
        story += [Paragraph(f"<b>{escape(g.category)}:</b> {escape(', '.join(g.items))}", st["body"])
                  for g in app.skills]
    if app.experience:
        story.append(Paragraph("EXPERIENCE", st["h2"]))
        for e in app.experience:
            head = [h for h in e.header.split("\n") if h.strip()] or [""]
            line = f"<b>{escape(head[0])}</b>"
            if len(head) > 1:
                line += f"<br/><font color='#555555'>{escape(' '.join(head[1:]))}</font>"
            story.append(Paragraph(line, st["role"]))
            for g in e.groups:
                if g.heading:
                    story.append(Paragraph(f"<i>{escape(g.heading)}</i>", st["body"]))
                if g.bullets:
                    story.append(_bullets(g.bullets, st))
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


def resume_file_names(profile: dict, config: dict | None = None) -> tuple[str, str]:
    """
    The plain file names employers see, the same for every job: e.g.
    'Narendhar_Reddy_Resume.pdf' and 'Narendhar_Reddy_Cover_Letter.pdf'. Each job's copy goes in
    its own folder under output/, so the name never has the company or job title in it.
    Override with "output": {"resume_file_name": ..., "cover_letter_file_name": ...} in config.json.
    """
    out = (config or {}).get("output", {}) or {}
    name = safe_filename(profile["personal"].get("full_name", "")) or "Resume"
    resume = str(out.get("resume_file_name") or f"{name}_Resume.pdf")
    cover = str(out.get("cover_letter_file_name") or f"{name}_Cover_Letter.pdf")
    fix = lambda n: n if n.lower().endswith(".pdf") else n + ".pdf"
    return fix(resume), fix(cover)
