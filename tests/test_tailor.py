import re
from pathlib import Path
import pytest

import tailor
from tailor import (BulletGroup, FitScore, ResumeCheck, RoleRewrite, SkillGroup, Tailor, TailoredApplication, _skill_tokens,
                    load_master_resume, parse_master_roles, render_cover_letter_pdf, render_resume_pdf,
                    resume_file_names, safe_filename)

TWO_LINE_RESUME = """JOHN SMITH

SUMMARY
DevOps engineer.

SKILLS
Kubernetes, Terraform, GCP

EXPERIENCE
Bigbank - Senior DevOps Engineer
Sep 2024 - Present | Remote
Kubernetes platform
- Ran 40 OpenShift clusters.
- Built Helm charts.
GCP (Terraform)
- Wrote Terraform modules for GKE.

Smallco - SRE
Jan 2020 \u2013 Aug 2024 | Pune, India
- Cut on-call pages by 50%.

EDUCATION
B.Tech | Some University | 2019
"""


def app(**kw):
    data = dict(summary="Summary.", skills=[], experience=[], education=["B.S."], projects=[], certifications=[],
                cover_letter="Para one.\n\nPara two.")
    data.update(kw)
    return TailoredApplication(**data)


# ---- reading the master resume -------------------------------------------------------
def test_parse_one_line_headers(master_resume):
    roles = parse_master_roles(master_resume)
    assert [r.header for r in roles] == [
        ["Senior Software Engineer | Acme Analytics | Austin, TX | Jan 2022 - Present"],
        ["Software Engineer | BrightCart | Remote | Jun 2019 - Dec 2021"],
    ]
    assert len(roles[0].groups) == 1 and roles[0].groups[0].heading == ""
    assert len(roles[0].groups[0].bullets) == 4
    assert roles[0].groups[0].bullets[0].startswith("Designed and built a FastAPI service")


def test_parse_two_line_headers_with_project_headings():
    roles = parse_master_roles(TWO_LINE_RESUME)
    assert [r.header for r in roles] == [
        ["Bigbank - Senior DevOps Engineer", "Sep 2024 - Present | Remote"],
        ["Smallco - SRE", "Jan 2020 \u2013 Aug 2024 | Pune, India"],
    ]
    assert [(g.heading, len(g.bullets)) for g in roles[0].groups] == [("Kubernetes platform", 2), ("GCP (Terraform)", 1)]
    assert roles[1].groups[0].bullets == ["Cut on-call pages by 50%."]


def test_parse_without_experience_section():
    assert parse_master_roles("JANE\nSKILLS\nPython") == []


def test_load_master_resume_prefers_json(sandbox):
    assert "JANE DOE" in load_master_resume(sandbox)
    (sandbox / "master_resume.json").write_text('{"name": "J"}')
    assert '"name": "J"' in load_master_resume(sandbox)


def test_load_master_resume_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_master_resume(tmp_path / "nowhere")


# ---- no fabrication ------------------------------------------------------------------
@pytest.mark.parametrize("skill,tokens", [
    ("AWS (Lambda, S3, ECS)", ["AWS", "Lambda", "S3", "ECS"]),
    ("Ansible / AAP", ["Ansible", "AAP"]),
    ("Python and SQL", ["Python", "SQL"]),
    ("CI/CD", ["CI", "CD"]),
])
def test_skill_tokens(skill, tokens):
    assert _skill_tokens(skill) == tokens


def test_enforce_no_fabrication_drops_skills_not_in_resume(fake_claude, master_resume):
    t = Tailor(master_resume)
    result = t._enforce_no_fabrication(app(skills=[
        SkillGroup(category="Cloud", items=["AWS (Lambda, S3, GKE)", "Docker", "Terraform"]),
        SkillGroup(category="Made up", items=["Kubernetes", "Rust"]),
        SkillGroup(category="Languages", items=["Python", "C++", "Node.js"]),
    ]))
    assert [(g.category, g.items) for g in result.skills] == [
        ("Cloud", ["AWS, Lambda, S3", "Docker", "Terraform"]),
        ("Languages", ["Python"]),
    ]


def test_lock_roles_restores_headers_and_headings(fake_claude):
    t = Tailor(TWO_LINE_RESUME)
    model_said = app(experience=[
        # Model renamed the title and the project heading slightly, and skipped role 1.
        RoleRewrite(role_id=0, header="Bigbank - Principal Engineer", groups=[
            BulletGroup(heading="kubernetes platform", bullets=["Ran 40 OpenShift clusters for payments.", " "]),
            BulletGroup(heading="GCP / Terraform", bullets=["Wrote GKE Terraform modules."]),
        ]),
        RoleRewrite(role_id=7, header="Invented Corp - CTO", groups=[BulletGroup(heading="", bullets=["Lies"])]),
    ])
    locked = t._lock_roles(model_said).experience
    assert [r.header for r in locked] == ["Bigbank - Senior DevOps Engineer\nSep 2024 - Present | Remote",
                                          "Smallco - SRE\nJan 2020 \u2013 Aug 2024 | Pune, India"]
    assert [g.heading for g in locked[0].groups] == ["Kubernetes platform", "GCP (Terraform)"]
    assert locked[0].groups[0].bullets == ["Ran 40 OpenShift clusters for payments."]
    # Heading didn't match, but the group count did, so it is matched by position.
    assert locked[0].groups[1].bullets == ["Wrote GKE Terraform modules."]
    # A role the model dropped keeps its master bullets; an invented role is gone.
    assert locked[1].groups[0].bullets == ["Cut on-call pages by 50%."]
    assert "Invented" not in str(locked)


# ---- Claude calls (faked) -------------------------------------------------------------
def test_score_job_clamps_score_and_caches_resume(fake_claude, master_resume, job):
    fake_claude.reply(FitScore(score=14, reasoning="Great", matching_qualifications=[], missing_qualifications=[], entry_level_or_low_paid=False))
    result = Tailor(master_resume, model="m").score_job(job)
    assert result.score == 10
    call = fake_claude.calls[0]
    assert call["model"] == "m"
    assert call["output_format"] is FitScore
    assert call["system"][1]["cache_control"] == {"type": "ephemeral"}
    assert "JANE DOE" in call["system"][1]["text"]
    assert "Acme Corp" in call["messages"][0]["content"]


@pytest.mark.parametrize("stop_reason,parsed,message", [
    ("refusal", None, "declined"),
    ("max_tokens", None, "No valid structured output"),
    ("end_turn", None, "No valid structured output"),
])
def test_parse_errors(fake_claude, master_resume, job, stop_reason, parsed, message):
    fake_claude.reply_raw(stop_reason, parsed)
    with pytest.raises(RuntimeError, match=message):
        Tailor(master_resume).score_job(job)


def test_tailor_end_to_end_applies_guards(fake_claude, master_resume, job):
    fake_claude.reply(app(
        skills=[SkillGroup(category="Cloud", items=["AWS", "Kubernetes"])],
        experience=[RoleRewrite(role_id=0, header="WRONG", groups=[BulletGroup(heading="", bullets=["New bullet."])])],
    ))
    result = Tailor(master_resume).tailor(job, "Jane Doe")
    assert result.skills[0].items == ["AWS"]
    assert result.experience[0].header.startswith("Senior Software Engineer | Acme Analytics")
    assert result.experience[0].groups[0].bullets == ["New bullet."]
    assert len(result.experience) == 2
    assert "<roles>" in fake_claude.calls[0]["messages"][0]["content"]


# ---- PDFs and file names --------------------------------------------------------------
def test_render_pdfs(tmp_path, profile, job, fake_claude, master_resume):
    t = Tailor(master_resume)
    a = t._lock_roles(app(summary="Builds <things> & ships", skills=[SkillGroup(category="Cloud & Ops", items=["AWS"])],
                          certifications=["AWS Certified Developer"]))
    resume = render_resume_pdf(a, profile, tmp_path / "r.pdf")
    cover = render_cover_letter_pdf(a, make_job_with_ampersand(), profile, tmp_path / "c.pdf")
    for pdf in (resume, cover):
        data = pdf.read_bytes()
        assert data.startswith(b"%PDF") and len(data) > 1000


def make_job_with_ampersand():
    from conftest import make_job
    return make_job(company="Johnson & Johnson <R&D>")


def test_safe_filename():
    assert safe_filename("2026-12-19", "Acme, Inc.", "Sr. DevOps / SRE") == "2026_12_19_Acme_Inc_Sr_DevOps_SRE"
    assert len(safe_filename("x" * 200)) == 80


def test_resume_file_names(profile):
    assert resume_file_names(profile) == ("Jane_Doe_Resume.pdf", "Jane_Doe_Cover_Letter.pdf")
    cfg = {"output": {"resume_file_name": "CV", "cover_letter_file_name": "Letter.PDF"}}
    assert resume_file_names(profile, cfg) == ("CV.pdf", "Letter.PDF")


# ---- the tailored resume's own score ---------------------------------------------------
class Replies:
    """A backend that gives each schema its queued replies."""

    def __init__(self, checks):
        self.checks, self.prompts = list(checks), []

    def parse(self, *, prompt, schema, **kw):
        self.prompts.append(prompt)
        if schema.__name__ == "ResumeCheck":
            return self.checks.pop(0)
        return app(summary=f"version {sum('Tailor the resume' in p for p in self.prompts)}")


def check(score, show_better=("CI/CD with Jenkins",)):
    return ResumeCheck(score=score, show_better=list(show_better), lacking=["Azure"])


@pytest.mark.parametrize("checks,version,score,writes", [
    ([check(8)], 1, 8, 1),                        # good at once
    ([check(6), check(8)], 2, 8, 2),              # improved to the target
    ([check(6), check(7), check(7)], 2, 7, 3),    # a revision that doesn't help is not used
    ([check(5, ())], 1, 5, 1),                    # nothing true left to add: no point in revising
])
def test_resume_is_revised_until_it_reaches_the_target(master_resume, job, checks, version, score, writes):
    backend = Replies(checks)
    best, result = Tailor(master_resume, backend=backend).tailor_to_target(job, "Jane Doe", 8, 2)
    assert (best.summary, result.score) == (f"version {version}", score)
    assert sum("Tailor the resume" in p for p in backend.prompts) == writes
    if writes > 1:
        assert "CI/CD with Jenkins" in backend.prompts[2] and "ignore any that it doesn't" in backend.prompts[2]


def test_failed_check_does_not_lose_the_resume(master_resume, job):
    best, result = Tailor(master_resume, backend=Replies([])).tailor_to_target(job, "Jane Doe")
    assert best.summary == "version 1" and result is None


def test_master_resume_is_sent_whole(tmp_path, profile):
    text = (Path(__file__).resolve().parents[1] / "master_resume.example.txt").read_text(encoding="utf-8")
    app = tailor.master_application(text)
    assert tailor.render_resume_pdf(app, profile, tmp_path / "r.pdf").stat().st_size > 1000
    sent = set(re.findall(r"\w+", app.model_dump_json().replace("\\n", " ").lower()))
    assert set(re.findall(r"\w+", text[text.upper().index("SUMMARY"):].lower())) - sent <= {"professional", "work"}
    with pytest.raises(ValueError, match="PATENTS"):   # never leave a section out without a word
        tailor.master_application(text + "\n\nPATENTS\n- A patent\n")
