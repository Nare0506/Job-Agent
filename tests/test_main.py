import argparse
import asyncio
import csv
import json

import anthropic
import httpx
import pytest

import main
from conftest import make_job, write_config
from tailor import BulletGroup, FitScore, ResumeCheck, RoleRewrite, SkillGroup, TailoredApplication


def args(**kw):
    base = dict(finish=False, dry_run=False, tailor_only=False, email=False, max_apps=0, yes=True, hours_old=0, auto=False, same_resume=False, label="", report=False, verbose=False)
    base.update(kw)
    return argparse.Namespace(**base)


def log_rows(sandbox):
    path = sandbox / "applications_log.csv"
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def api_error(cls, status, message):
    response = httpx.Response(status, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    return cls(message, response=response, body=None)


class FakeTailor:
    """Scores jobs from a {company: score} dict and returns a small tailored application."""

    scores: dict = {}
    fail_scoring: Exception | None = None
    fail_tailoring: Exception | None = None

    def __init__(self, master_resume, model="", backend=None, scoring_backend=None):
        self.master_resume = master_resume

    def score_job(self, job):
        if FakeTailor.fail_scoring:
            raise FakeTailor.fail_scoring
        return FitScore(score=FakeTailor.scores.get(job.company, 8), reasoning=f"fit for {job.company}",
                        matching_qualifications=[], missing_qualifications=[],
                        entry_level_or_low_paid=job.company.startswith("Junior"))

    resume_score = 8

    def tailor_to_target(self, job, name, target, max_revisions):
        check = ResumeCheck(score=FakeTailor.resume_score, show_better=[], lacking=["Azure"])
        return self.tailor(job, name), check

    def tailor(self, job, name):
        if FakeTailor.fail_tailoring:
            raise FakeTailor.fail_tailoring
        return TailoredApplication(
            summary="Summary", skills=[SkillGroup(category="Cloud", items=["AWS"])],
            experience=[RoleRewrite(role_id=0, header="Engineer | Acme | Jan 2022 - Present",
                                    groups=[BulletGroup(heading="", bullets=["Did things"])])],
            education=["B.S."], projects=[], certifications=[], cover_letter="Hello.\n\nBye.")


@pytest.fixture
def pipeline(monkeypatch):
    """main.run() with the scraper, Claude and the browser replaced. Returns a controller."""
    FakeTailor.scores = {}
    FakeTailor.fail_scoring = FakeTailor.fail_tailoring = None
    ctl = argparse.Namespace(jobs=[], applied=[], results={}, profile_busy=None)

    async def fake_apply(job, profile, resume_pdf, cover_pdf, cover_text, **kw):
        assert resume_pdf.is_file() and (cover_pdf is None or cover_pdf.is_file())
        ctl.applied.append((job.company, kw["auto"]))
        return ctl.results.get(job.company, ("SUBMITTED", "Confirmation page seen"))

    monkeypatch.setattr(main, "Tailor", FakeTailor)
    monkeypatch.setattr(main, "make_backend", lambda cfg: None)
    monkeypatch.setattr(main, "make_scoring_backend", lambda cfg: None)
    monkeypatch.setattr(main, "fetch_jobs", lambda cfg, log, dice_cfg=None: list(ctl.jobs))
    monkeypatch.setattr(main, "apply_to_job", fake_apply)
    monkeypatch.setattr(main, "free_profile", lambda: ctl.profile_busy)
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail(f"unexpected prompt: {prompt}"))
    ctl.run = lambda **kw: asyncio.run(main.run(args(**kw)))
    return ctl


def jobs(*companies):
    return [make_job(company=c, url=f"https://www.indeed.com/viewjob?jk={c}", apply_url=f"https://{c}.com/apply",
                     site="indeed") for c in companies]


# ---- pipeline ------------------------------------------------------------------------
def test_dry_run_scores_tailors_and_never_opens_a_browser(pipeline, sandbox):
    pipeline.jobs = jobs("Alpha", "Beta")
    FakeTailor.scores = {"Beta": 3}
    assert pipeline.run(dry_run=True) == 0
    assert pipeline.applied == []
    rows = log_rows(sandbox)
    assert [(r["Company"], r["Status"], r["Match Score"]) for r in rows] == [
        ("Alpha", "TAILORED_DRY_RUN", "8"), ("Beta", "SKIPPED_LOW_SCORE", "3")]
    folder = sandbox / "output"
    pdfs = sorted(p.name for p in folder.rglob("*.pdf"))
    assert pdfs == ["Jane_Doe_Cover_Letter.pdf", "Jane_Doe_Resume.pdf"]
    assert rows[0]["Notes"].startswith("PDF: ") and "/Jane_Doe_Resume.pdf" in rows[0]["Notes"]
    assert rows[0]["Site"] == "indeed" and rows[0]["Apply URL"] == "https://Alpha.com/apply"


def test_tailor_only_keeps_the_resumes_for_the_email(pipeline, sandbox):
    pipeline.jobs = jobs("Alpha", "Beta")
    FakeTailor.scores = {"Beta": 3}
    assert pipeline.run(dry_run=True, tailor_only=True) == 0
    assert pipeline.applied == []
    assert [(t["job"].company, t["score"], t["resume_pdf"].is_file()) for t in main.RUN_TAILORED] == [("Alpha", 8, True)]
    row = main.record_run(args(dry_run=True, tailor_only=True), main.datetime.now(), "ok")
    assert row["Mode"] == "tailor only" and row["Tailored"] == 1


def test_free_quota_running_out_mid_application_stops_and_keeps_the_job(pipeline, sandbox):
    pipeline.jobs = jobs("Alpha", "Beta")
    pipeline.results = {"Alpha": ("ERROR", "Agent crashed: 429 RESOURCE_EXHAUSTED quota exceeded")}
    with pytest.raises(main.FatalAPIError, match="free tier"):
        pipeline.run(auto=True)
    assert pipeline.applied == [("Alpha", True)]  # Beta was never tried
    assert [i["job_obj"].company for i in main.load_pending()] == ["Alpha"]
    assert log_rows(sandbox) == []


def test_overloaded_ai_mid_application_keeps_the_job_for_next_time(pipeline, sandbox):
    pipeline.jobs = jobs("Alpha", "Beta")
    pipeline.results = {"Alpha": ("ERROR", "ModelUnavailableError: status_code: 503, high demand")}
    with pytest.raises(main.FatalAPIError, match="saved"):
        pipeline.run(auto=True)
    assert [i["job_obj"].company for i in main.load_pending()] == ["Alpha"] and log_rows(sandbox) == []


def test_applying_without_browser_use_stops_before_scoring(pipeline, sandbox, monkeypatch):
    monkeypatch.setattr(main, "apply_to_job", None)
    FakeTailor.fail_scoring = AssertionError("must not score")
    pipeline.jobs = jobs("Alpha")
    assert pipeline.run() == 2
    assert log_rows(sandbox) == []


def test_full_run_applies_and_respects_max_apps(pipeline, sandbox):
    pipeline.jobs = jobs("Alpha", "Beta", "Gamma")
    assert pipeline.run(max_apps=2) == 0
    assert [c for c, _ in pipeline.applied] == ["Alpha", "Beta"]
    assert [r["Status"] for r in log_rows(sandbox)] == ["SUBMITTED", "SUBMITTED"]
    assert main.RUN_SUBMITTED == ["Alpha - DevOps Engineer", "Beta - DevOps Engineer"]


def test_auto_mode_uses_schedule_cap_and_passes_auto(pipeline, sandbox):
    write_config(sandbox, schedule={"max_applications_per_run": 10})
    pipeline.jobs = jobs(*[f"C{i}" for i in range(12)])
    assert pipeline.run(auto=True, yes=False) == 0
    assert len(pipeline.applied) == 10  # config.json schedule.max_applications_per_run
    assert all(auto for _, auto in pipeline.applied)


def test_per_job_prompt_skip_and_quit(pipeline, sandbox, monkeypatch):
    pipeline.jobs = jobs("Alpha", "Beta", "Gamma")
    answers = iter(["n", "q"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert pipeline.run(yes=False) == 0
    assert pipeline.applied == []
    assert [(r["Company"], r["Status"]) for r in log_rows(sandbox)] == [("Alpha", "SKIPPED_BY_USER")]


def test_browser_that_wont_open_saves_job_for_next_run(pipeline, sandbox):
    pipeline.jobs = jobs("Alpha", "Beta")
    pipeline.results = {"Alpha": ("RETRY_BROWSER", "Could not open the browser")}
    assert pipeline.run() == 2
    assert [c for c, _ in pipeline.applied] == ["Alpha"]  # stopped: Beta not tried
    pending = json.loads((sandbox / "pending_applications.json").read_text())
    assert [p["job"]["company"] for p in pending] == ["Alpha"]

    # Next run: Alpha is retried first with the saved PDFs, without scoring it again.
    pipeline.results = {}
    pipeline.applied.clear()
    FakeTailor.fail_scoring = AssertionError("Alpha must not be scored again")
    pipeline.jobs = []
    assert pipeline.run() == 0
    assert [c for c, _ in pipeline.applied] == ["Alpha"]
    assert not (sandbox / "pending_applications.json").exists()
    assert [r["Status"] for r in log_rows(sandbox)] == ["RETRY_BROWSER", "SUBMITTED"]


def test_pending_job_found_again_by_search_is_not_scored_twice(pipeline, sandbox):
    pipeline.jobs = jobs("Alpha")
    pipeline.results = {"Alpha": ("RETRY_BROWSER", "nope")}
    pipeline.run()
    pipeline.run(dry_run=True)  # dry runs don't retry pending jobs, and must skip them in the search too
    assert [r["Status"] for r in log_rows(sandbox)] == ["RETRY_BROWSER"]


def test_busy_profile_stops_before_any_api_call(pipeline, sandbox):
    pipeline.jobs = jobs("Alpha")
    pipeline.profile_busy = "Close the login window"
    FakeTailor.fail_scoring = AssertionError("must not score")
    assert pipeline.run() == 2
    assert log_rows(sandbox) == []


def test_scoring_error_is_logged_and_run_continues(pipeline, sandbox):
    pipeline.jobs = jobs("Alpha")
    FakeTailor.fail_scoring = RuntimeError("overloaded")
    assert pipeline.run(dry_run=True) == 0
    assert log_rows(sandbox)[0]["Status"] == "ERROR"


def test_tailoring_error_is_logged(pipeline, sandbox):
    pipeline.jobs = jobs("Alpha")
    FakeTailor.fail_tailoring = RuntimeError("bad json")
    pipeline.run(dry_run=True)
    assert log_rows(sandbox)[0]["Status"] == "ERROR"
    assert "Tailoring failed" in log_rows(sandbox)[0]["Notes"]


def test_out_of_credits_stops_without_logging(pipeline, sandbox):
    pipeline.jobs = jobs("Alpha", "Beta")
    FakeTailor.fail_scoring = api_error(anthropic.BadRequestError, 400, "Your credit balance is too low")
    with pytest.raises(main.FatalAPIError, match="credit balance"):
        pipeline.run(dry_run=True)
    assert log_rows(sandbox) == []


def test_no_new_jobs(pipeline, capsys):
    assert pipeline.run(dry_run=True) == 0
    assert "No new jobs found" in capsys.readouterr().out


def test_hours_old_override(pipeline, monkeypatch):
    seen = {}
    monkeypatch.setattr(main, "fetch_jobs", lambda cfg, log, dice_cfg=None: seen.update(cfg) or [])
    pipeline.run(dry_run=True, hours_old=72)
    assert seen["hours_old"] == 72


def test_missing_profile(pipeline, sandbox):
    (sandbox / "candidate_profile.json").unlink()
    with pytest.raises(FileNotFoundError, match="candidate_profile.example.json"):
        pipeline.run(dry_run=True)


# ---- pieces --------------------------------------------------------------------------
@pytest.mark.parametrize("exc,expected", [
    (api_error(anthropic.BadRequestError, 400, "Your credit balance is too low"), "credit balance"),
    (api_error(anthropic.AuthenticationError, 401, "invalid x-api-key"), "key was rejected"),
    (api_error(anthropic.PermissionDeniedError, 403, "nope"), "refused access"),
    (api_error(anthropic.BadRequestError, 400, "max_tokens too large"), None),
    (RuntimeError("other"), None),
])
def test_fatal_api_reason(exc, expected):
    reason = main.fatal_api_reason(exc)
    assert (reason is None) if expected is None else (expected in reason)


def test_log_upgrades_old_header(sandbox, job):
    old = sandbox / "applications_log.csv"
    old.write_text("Date,Company,Title,URL,Match Score,Status,Notes\n"
                   "2026-01-01 10:00,Old,SRE,https://www.linkedin.com/jobs/view/9,8,SUBMITTED,x\n", encoding="utf-8")
    main.log_application(job, 9, "SUBMITTED", "line1\nline2")
    rows = log_rows(sandbox)
    assert list(rows[0]) == main.LOG_FIELDS
    assert rows[0]["Site"] == "linkedin"
    assert rows[1]["Notes"] == "line1 line2"


def test_pending_drops_entries_whose_pdfs_are_gone(sandbox, job):
    pdf = sandbox / "r.pdf"
    pdf.write_bytes(b"%PDF")
    main.remember_pending(job, 8, "fit", pdf, pdf, "letter")
    assert [i["job_obj"].key for i in main.load_pending()] == [job.key]
    pdf.unlink()
    assert main.load_pending() == []


def test_record_run_and_report(sandbox, job, capsys):
    main.log_application(job, 9, "SUBMITTED")
    main.log_application(make_job(company="Beta", url="https://b"), 8, "LOGIN_REQUIRED")
    main.log_application(make_job(company="Gamma", url="https://c"), 3, "SKIPPED_LOW_SCORE")
    main.RUN_COUNTS["_new"] = 3
    from datetime import datetime
    row = main.record_run(args(auto=True), datetime.now(), "ok")
    assert (row["Submitted"], row["Needs You"], row["Low Score"], row["Tailored"], row["Label"]) == (1, 1, 1, 2, "scheduled")
    main.report()
    out = capsys.readouterr().out
    assert "Applications submitted today" in out and ": 1" in out
    assert "Need you today" in out and "Beta - DevOps Engineer: LOGIN_REQUIRED" in out
    assert "Latest runs" in out


def test_ai_failing_on_every_job_stops_the_run(pipeline, sandbox):
    pipeline.jobs = jobs("A", "B", "C", "D", "E")
    FakeTailor.fail_scoring = RuntimeError("400 Bad Request")
    with pytest.raises(main.FatalAPIError, match="3 jobs in a row.*400 Bad Request"):
        pipeline.run(dry_run=True)
    assert len(log_rows(sandbox)) == 2


def test_good_match_that_broke_off_once_goes_first(pipeline, sandbox):
    first, broken = make_job(company="First", url="https://x.com/1"), make_job(company="Broken", url="https://x.com/2")
    main.log_application(broken, 10, "ERROR", "Agent crashed")
    pipeline.jobs = [first, broken]
    asyncio.run(main.run(args()))
    assert [c for c, _ in pipeline.applied] == ["Broken", "First"]


def test_job_that_keeps_failing_does_not_go_first(pipeline, sandbox):
    first, broken = make_job(company="First", url="https://x.com/1"), make_job(company="Broken", url="https://x.com/2")
    for _ in range(2):
        main.log_application(broken, 10, "ERROR", "Agent crashed")
    pipeline.jobs = [first, broken]
    asyncio.run(main.run(args()))
    assert [c for c, _ in pipeline.applied] == ["First", "Broken"]


def test_finish_goes_through_the_jobs_that_needed_you(pipeline, sandbox, capsys):
    pipeline.jobs = [make_job(company="Wall", url="https://x.com/1", description="Full text"),
                     make_job(company="Fine", url="https://x.com/2"), make_job(company="Closed", url="https://x.com/3")]
    pipeline.results = {"Wall": ("LOGIN_REQUIRED", "acme.com asks for an account"), "Closed": ("JOB_CLOSED", "expired")}
    asyncio.run(main.run(args(auto=True)))
    item, = main.load_unfinished_by_hand()
    assert (item["job"].company, item["job"].description, item["cover_letter"]) == ("Wall", "Full text", "Hello.\n\nBye.")
    main.report()
    assert "Why: acme.com asks for an account" in capsys.readouterr().out

    pipeline.results, pipeline.applied = {}, []
    pipeline.jobs = [make_job(company="New", url="https://x.com/9")]
    asyncio.run(main.run(args(finish=True)))
    assert pipeline.applied == [("Wall", False)]   # no new search, and you approve the Submit
    assert main.load_unfinished_by_hand() == []


def test_finish_works_for_jobs_logged_before_details_were_saved(pipeline, sandbox):
    pipeline.jobs = [make_job(company="Wall", url="https://x.com/1")]
    pipeline.results = {"Wall": ("BLOCKED", "CAPTCHA")}
    asyncio.run(main.run(args(auto=True)))
    for f in (sandbox / "output").rglob("job.json"):
        f.unlink()
    item, = main.load_unfinished_by_hand()
    assert item["job"].url == "https://x.com/1" and item["cover_pdf"] != item["resume_pdf"]


def test_crashed_application_is_tried_once_more_by_the_next_run(pipeline, sandbox):
    pipeline.jobs = [make_job(company="Alpha")]
    pipeline.results = {"Alpha": ("ERROR", "Agent crashed")}
    asyncio.run(main.run(args(auto=True)))
    assert [i["job_obj"].company for i in main.load_pending()] == ["Alpha"]
    pipeline.jobs = []
    asyncio.run(main.run(args(auto=True)))
    assert len(pipeline.applied) == 2 and main.load_pending() == []
    assert [i["status"] for i in main.load_unfinished_by_hand()] == ["NOT_SUBMITTED"]   # now it is yours


# ---- the queue and the resume score ----------------------------------------------------
def test_auto_run_applies_best_first_and_keeps_the_rest_for_the_next_run(pipeline, sandbox):
    pipeline.jobs = jobs("Ok", "Best", "Good", "Poor")
    FakeTailor.scores = {"Ok": 5, "Best": 10, "Good": 7, "Poor": 3}
    pipeline.run(auto=True, max_apps=2)
    assert [c for c, _ in pipeline.applied] == ["Best", "Good"]
    assert [(i["job_obj"].company, i["score"]) for i in main.load_queue()] == [("Ok", 5)]
    pipeline.jobs = jobs("Ok", "New")          # the search may or may not find it again
    FakeTailor.scores = {"Ok": 1, "New": 6}    # it isn't scored again
    pipeline.run(auto=True)
    assert [c for c, _ in pipeline.applied][2:] == ["New", "Ok"] and main.load_queue() == []


def test_limit_while_writing_a_resume_keeps_the_whole_queue(pipeline, sandbox):
    pipeline.jobs = jobs("A", "B")
    main.log_application(pipeline.jobs[0], 8, "ERROR", "an earlier crash")
    FakeTailor.fail_tailoring = main.FatalAIError("daily limit")
    with pytest.raises(main.FatalAPIError):
        pipeline.run(auto=True)
    assert [i["job_obj"].company for i in main.load_queue()] == ["A", "B"]


def test_limit_while_scoring_still_applies_to_scored_jobs(pipeline, sandbox, monkeypatch):
    pipeline.jobs = jobs("A", "B")
    real = FakeTailor.score_job
    def score(self, job):
        if job.company == "B":
            raise main.FatalAIError("daily limit")
        return real(self, job)
    monkeypatch.setattr(FakeTailor, "score_job", score)
    pipeline.run(auto=True)
    assert pipeline.applied == [("A", True)]
    assert [(i["job_obj"].company, i["score"]) for i in main.load_queue()] == [("B", None)]


def test_old_queue_entries_expire(sandbox):
    item = {"job_obj": make_job(), "score": 8, "reasoning": "", "added": "2026-01-01 00:00"}
    main.save_queue([item])
    assert main.load_queue() == []


def test_resume_below_target_is_still_sent_and_says_what_is_missing(pipeline, sandbox, monkeypatch):
    monkeypatch.setattr(FakeTailor, "resume_score", 6)
    pipeline.jobs = jobs("A")
    pipeline.run(auto=True)
    assert pipeline.applied == [("A", True)]
    assert "Tailored resume 6/10. Not in your resume: Azure." in log_rows(sandbox)[0]["Notes"]


# ---- a new master resume ---------------------------------------------------------------
def new_resume(sandbox):
    path = sandbox / "master_resume.txt"
    path.write_text(path.read_text(encoding="utf-8") + "\nCERTIFICATIONS\nCKA\n", encoding="utf-8")


def test_new_master_resume_rescores_the_queue_and_remakes_saved_pdfs(pipeline, sandbox):
    pipeline.jobs = jobs("Retry", "Queued")
    FakeTailor.scores = {"Retry": 9, "Queued": 6}
    pipeline.results = {"Retry": ("ERROR", "Agent crashed")}
    pipeline.run(auto=True, max_apps=1)
    old_pdf, = [i["resume_pdf"] for i in main.load_pending()]
    main.Path(old_pdf).write_bytes(b"old resume")

    new_resume(sandbox)
    pipeline.jobs, pipeline.results, pipeline.applied = [], {}, []
    FakeTailor.scores = {"Retry": 7, "Queued": 10}
    pipeline.run(auto=True)
    assert [c for c, _ in pipeline.applied] == ["Queued", "Retry"]     # by their new scores
    assert main.Path(old_pdf).read_bytes() != b"old resume"
    assert main.load_queue() == main.load_pending() == []


def test_unchanged_resume_keeps_scores_and_pdfs(pipeline, sandbox):
    pipeline.jobs = jobs("Retry", "Queued")
    pipeline.results = {"Retry": ("ERROR", "Agent crashed")}
    pipeline.run(auto=True, max_apps=1)
    pipeline.jobs, pipeline.results = [], {}
    FakeTailor.fail_scoring = AssertionError("must not score again")
    pipeline.run(auto=True)
    assert [c for c, _ in pipeline.applied] == ["Retry", "Retry", "Queued"]


def test_finish_makes_a_new_resume_after_a_change_or_leaves_the_job_to_you(pipeline, sandbox, capsys):
    pipeline.jobs = jobs("Wall")
    pipeline.results = {"Wall": ("BLOCKED", "CAPTCHA")}
    pipeline.run(auto=True)
    pdf = main.load_unfinished_by_hand()[0]["resume_pdf"]
    pdf.write_bytes(b"old resume")
    new_resume(sandbox)
    pipeline.results, pipeline.applied = {}, []
    details = pdf.parent / "job.json"
    saved = details.read_text()
    details.unlink()                                  # logged before the job's text was saved
    pipeline.run(finish=True)
    assert pipeline.applied == [] and "Apply by hand" in capsys.readouterr().out
    details.write_text(saved)
    pipeline.run(finish=True)
    assert pipeline.applied == [("Wall", False)] and pdf.read_bytes() != b"old resume"


def test_job_you_submitted_by_hand_is_not_tried_again(tmp_path):
    a, b = make_job(company="Aroha Technologies", url="https://x.com/1"), make_job(company="Acme", url="https://x.com/2")
    for name in ("r.pdf", "c.pdf"):
        (tmp_path / name).write_bytes(b"%PDF")
    main.remember_pending(a, 8, "", tmp_path / "r.pdf", tmp_path / "c.pdf", "")
    main.save_queue([{"job_obj": j, "score": 7, "reasoning": "", "added": "2999-01-01 00:00"} for j in (a, b)])
    assert main.mark_applied("nobody") == 0 and len(main.load_pending()) == 1
    assert main.mark_applied("aroha") == 1 and main.mark_applied("aroha") == 1
    assert main.load_pending() == [] and [i["job_obj"].company for i in main.load_queue()] == ["Acme"]
    assert "https://x.com/1" in main.LOG_PATH.read_text() and "SUBMITTED" in main.LOG_PATH.read_text()


def test_low_scores_are_applied_to_on_dice_only_but_never_junior_jobs(pipeline, sandbox):
    dice = [make_job(company=c, url=f"https://www.dice.com/job-detail/{c}", apply_url="", site="dice") for c in ("Low", "Junior Co", "Mid")]
    pipeline.jobs = jobs("Top", "Poor", "Junior Inc") + dice
    FakeTailor.scores = {"Low": 2, "Junior Co": 6, "Mid": 6, "Top": 10, "Poor": 3, "Junior Inc": 9}
    pipeline.run(auto=True)
    assert [c for c, _ in pipeline.applied] == ["Mid", "Low", "Top"]
    skipped = {r["Company"]: r["Notes"] for r in log_rows(sandbox) if r["Status"] == "SKIPPED_LOW_SCORE"}
    assert set(skipped) == {"Junior Co", "Poor", "Junior Inc"} and skipped["Junior Co"].startswith("Entry-level or low-paid")


def dice_job(company, **kw):
    return make_job(**{"company": company, "url": f"https://www.dice.com/job-detail/{company}", "apply_url": "", "site": "dice", **kw})


def test_same_resume_run_sends_the_master_resume_to_dice_only_without_ai(pipeline, sandbox, monkeypatch):
    seen = {}

    async def fake_apply(job, profile, resume_pdf, cover_pdf, cover_text, **kw):
        assert kw["form_only"] and kw["auto"] and cover_pdf is None and resume_pdf.is_file()
        seen[job.company] = resume_pdf
        return {"Odd": ("FORM_NOT_KNOWN", "x")}.get(job.company, ("SUBMITTED", "ok"))

    monkeypatch.setattr(main, "apply_to_job", fake_apply)
    FakeTailor.fail_scoring = FakeTailor.fail_tailoring = AssertionError("no AI in this run")
    monkeypatch.setattr(main, "fetch_jobs", lambda cfg, log, dice_cfg=None: pipeline.jobs if cfg["sites"] == ["dice"] else [])
    main.save_queue([{"job_obj": jobs("Indeed Co")[0], "score": 7, "reasoning": "", "added": "2999-01-01 00:00"},
                     {"job_obj": dice_job("Waiting"), "score": 6, "reasoning": "", "added": "2999-01-01 00:00"}])
    pipeline.jobs = [dice_job("A"), dice_job("Odd"), dice_job("Cheap", description="Pay: $60,000 - $75,000\n\nDevOps")]
    assert pipeline.run(same_resume=True) == 0
    assert list(seen) == ["Waiting", "A", "Odd"] and len(set(seen.values())) == 1
    assert {i["job_obj"].company for i in main.load_queue()} == {"Indeed Co", "Odd"}   # for the next normal run
    assert {r["Company"]: r["Status"] for r in log_rows(sandbox)} == {"Waiting": "SUBMITTED", "A": "SUBMITTED",
                                                                      "Cheap": "SKIPPED_LOW_SCORE"}


@pytest.mark.parametrize("status,tried", [("APPROVED_UNCONFIRMED", 3), ("LOGIN_REQUIRED", 1), ("RETRY_BROWSER", 3), ("BLOCKED", 5)])
def test_same_resume_run_stops_when_something_is_wrong(pipeline, status, tried):
    pipeline.jobs = [dice_job(c) for c in "ABCDE"]
    pipeline.results = dict.fromkeys("ABCDE", (status, "x"))
    pipeline.run(same_resume=True)
    assert len(pipeline.applied) == tried


def test_auto_run_goes_on_when_the_browser_did_not_open_once(pipeline, sandbox):
    pipeline.jobs = [dice_job(c) for c in "ABCDEF"]
    pipeline.results = {c: ("RETRY_BROWSER", "slow") for c in "ACDE"}
    assert pipeline.run(auto=True) == 2
    assert [c for c, _ in pipeline.applied] == list("ABCDE")   # one failure is passed over, three in a row are not
    assert {i["job_obj"].company for i in main.load_pending()} == set("ACDE")
    assert [i["job_obj"].company for i in main.load_queue()] == ["F"]


def test_auto_run_leaves_dice_alone_when_it_stops_confirming(pipeline, sandbox):
    pipeline.jobs = [dice_job(c) for c in "ABCDE"] + jobs("Indeed Co")
    pipeline.results = dict.fromkeys("BCDE", ("APPROVED_UNCONFIRMED", "x"))
    pipeline.run(auto=True)
    assert [c for c, _ in pipeline.applied] == ["A", "B", "C", "D", "Indeed Co"]
    assert [i["job_obj"].company for i in main.load_queue()] == ["E"]


@pytest.fixture
def waits(monkeypatch, sandbox):
    """The pauses a run makes, without waiting."""
    path = sandbox / "config.json"
    path.write_text(path.read_text().replace('"minutes_between_applications": 0', '"minutes_between_applications": 4'))
    seen, clock = [], [1000.0]

    async def sleep(s):
        seen.append(round(s))
        clock[0] += s

    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    monkeypatch.setattr(main.time, "time", lambda: clock[0])
    return seen


@pytest.mark.parametrize("mode", [{"auto": True}, {"same_resume": True}])
def test_dice_applications_keep_their_distance(pipeline, waits, mode):
    pipeline.jobs = [dice_job(c) for c in "ABC"]
    assert pipeline.run(**mode) == 0
    assert waits == [240, 240] and len(pipeline.applied) == 3


def test_break_that_dice_asks_for_is_taken(pipeline, sandbox, waits):
    pipeline.jobs = [dice_job(c) for c in "ABCD"] + jobs("Indeed Co")
    pipeline.results = {"B": ("DICE_BREAK", "x")}
    pipeline.run(auto=True)
    assert [c for c, _ in pipeline.applied] == ["A", "Indeed Co", "B"]
    assert "B" not in {r["Company"] for r in log_rows(sandbox)}
    main.RUN_COUNTS.clear()
    pipeline.jobs, pipeline.results = [], {}
    pipeline.run(auto=True)   # the next run sends the others
    assert [c for c, _ in pipeline.applied][3:] == ["B", "C", "D"] and main.load_queue() == main.load_pending() == []


def test_break_ends_the_same_resume_run(pipeline, sandbox, waits):
    pipeline.jobs = [dice_job(c) for c in "ABC"]
    pipeline.results = {"B": ("DICE_BREAK", "x")}
    assert pipeline.run(same_resume=True) == 0
    assert [i["job_obj"].company for i in main.load_queue()] == ["B", "C"]


def test_unconfirmed_job_that_did_not_go_through_is_queued_again(sandbox, monkeypatch):
    monkeypatch.setattr(main, "full_description", lambda job: "text")
    main.log_application(dice_job("Quantum"), 7, "APPROVED_UNCONFIRMED", "x")
    main.log_application(dice_job("Acme"), 7, "SUBMITTED", "x")
    assert main.mark_not_sent("acme") == 0 and main.mark_not_sent("quantum") == 1 and main.mark_not_sent("quantum") == 0
    assert [(i["job_obj"].company, i["score"]) for i in main.load_queue()] == [("Quantum", None)]


def test_browser_agent_comes_after_all_jobs_the_form_script_can_do(pipeline, sandbox, monkeypatch):
    calls = []

    async def fake_apply(job, *a, form_only=False, use_dice_form=True, **kw):
        calls.append((job.company, "script" if form_only else "agent"))
        if form_only and job.company == "Odd":
            return "FORM_NOT_KNOWN", "x"
        assert form_only or not (use_dice_form and main.is_dice(job))
        return "SUBMITTED", "ok"

    monkeypatch.setattr(main, "apply_to_job", fake_apply)
    pipeline.jobs = jobs("Indeed Co") + [dice_job("Odd"), dice_job("A")]
    FakeTailor.scores = {"Odd": 9, "A": 5, "Indeed Co": 10}
    pipeline.run(auto=True)
    assert calls == [("Odd", "script"), ("A", "script"), ("Odd", "agent"), ("Indeed Co", "agent")]
    assert main.load_pending() == [] and len(log_rows(sandbox)) == 3


def test_saved_jobs_that_need_the_agent_do_not_go_first_in_the_next_run(pipeline, sandbox, monkeypatch):
    order = []

    async def fake_apply(job, *a, form_only=False, **kw):
        order.append((job.company, form_only))
        return ("FORM_NOT_KNOWN", "x") if form_only and job.company == "Odd" else ("ERROR", "429 RESOURCE_EXHAUSTED") \
            if job.company == "Odd" else ("SUBMITTED", "ok")

    monkeypatch.setattr(main, "apply_to_job", fake_apply)
    pipeline.jobs = [dice_job("Odd")]
    with pytest.raises(main.FatalAPIError):
        pipeline.run(auto=True)
    pipeline.jobs = [dice_job("New")]
    order.clear()
    with pytest.raises(main.FatalAPIError):
        pipeline.run(auto=True)
    assert order == [("Odd", True), ("New", True), ("Odd", False)]   # the script's try costs no AI requests


# ---- LinkedIn, Indeed and Monster: the agent makes the resume, you send the application ----
def board_job(company, url):
    return make_job(company=company, url=url, apply_url=url, site="")


@pytest.fixture
def hand_over(sandbox):
    path = sandbox / "config.json"
    config = json.loads(path.read_text())
    config["applier"]["site_only_jobs"] = "hand_over"
    path.write_text(json.dumps(config))


@pytest.mark.parametrize("mode", [{"auto": True}, {"yes": False}, {"dry_run": True}])
def test_jobs_that_can_only_be_sent_on_these_sites_are_left_out_without_ai(pipeline, sandbox, monkeypatch, capsys, mode):
    searched = []
    monkeypatch.setattr(main, "fetch_jobs", lambda cfg, log, dice_cfg=None: searched.extend(cfg["sites"]) or list(pipeline.jobs))
    monkeypatch.setattr(FakeTailor, "score_job", lambda *a: pytest.fail("AI request"))
    old = board_job("Queued", "https://www.linkedin.com/jobs/view/7")
    if "dry_run" not in mode:
        main.save_queue([{"job_obj": old, "score": 9, "reasoning": "", "added": "2999-01-01 00:00", "made_from": "x"}])
    pipeline.jobs = [board_job("In", "https://www.indeed.com/viewjob?jk=1")]
    assert pipeline.run(**mode) == 0
    assert "linkedin" not in searched and pipeline.applied == [] and main.load_queue() == []
    rows = log_rows(sandbox)
    assert {r["Status"] for r in rows} == {"SKIPPED_SITE"} and len(rows) == (1 if "dry_run" in mode else 2)
    main.report()
    assert f"LinkedIn, Indeed or Monster: {len(rows)}" in capsys.readouterr().out


def test_a_saved_job_on_these_sites_is_left_out_too(pipeline, sandbox, tmp_path):
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"x")
    job = board_job("Li", "https://www.linkedin.com/jobs/view/1")
    main.remember_pending(job, 8, "", pdf, pdf, "x")
    ran = asyncio.run(main.apply_step(job, 8, "", pdf, pdf, "x", args(auto=True), main.load_json("config.json"), {}))
    assert ran is False and main.load_pending() == [] and log_rows(sandbox)[0]["Status"] == "SKIPPED_SITE"



@pytest.mark.parametrize("mode", [{"auto": True}, {"yes": False}])
def test_jobs_on_these_sites_are_handed_to_you_with_a_resume(pipeline, sandbox, hand_over, mode):
    pipeline.jobs = [board_job("Li", "https://www.linkedin.com/jobs/view/1"), board_job("In", "https://www.indeed.com/viewjob?jk=1")]
    assert pipeline.run(**mode) == 0
    assert pipeline.applied == []
    rows = log_rows(sandbox)
    assert [r["Status"] for r in rows] == ["APPLY_YOURSELF"] * 2
    assert rows[0]["Notes"].startswith("PDF: ") and "https://www.linkedin.com/jobs/view/1" in rows[0]["Notes"]
    assert [t["status"] for t in main.RUN_TAILORED] == ["APPLY_YOURSELF"] * 2
    assert main.load_queue() == [] and main.load_unfinished_by_hand() == []


def test_jobs_you_send_yourself_come_last_and_count_toward_the_maximum(pipeline, sandbox, hand_over):
    pipeline.jobs = [board_job("Li", "https://www.linkedin.com/jobs/view/1"), *jobs("Site"), dice_job("D"),
                     board_job("Li2", "https://www.linkedin.com/jobs/view/2")]
    FakeTailor.scores = {"Li": 10, "Site": 6, "D": 5, "Li2": 9}
    pipeline.run(auto=True, max_apps=3)
    assert [r["Company"] for r in log_rows(sandbox)] == ["D", "Site", "Li"]
    assert [i["job_obj"].company for i in main.load_queue()] == ["Li2"]


def test_a_job_you_sent_yourself_can_be_noted(pipeline, sandbox, hand_over):
    pipeline.jobs = [board_job("Acme One", "https://www.linkedin.com/jobs/view/1"), board_job("Acme Two", "https://www.linkedin.com/jobs/view/2")]
    pipeline.run(auto=True)
    assert main.mark_applied("acme") == 0 and main.mark_applied("acme two") == 1
    last = log_rows(sandbox)[-1]
    assert (last["Company"], last["Status"]) == ("Acme Two", "SUBMITTED") and last["Notes"].startswith("PDF: ")


# ---- company sites next to Dice ----------------------------------------------------------
def test_company_sites_use_the_pauses_between_dice_applications(pipeline, waits):
    pipeline.jobs = [dice_job(c) for c in "ABC"] + jobs("Good", "Best") + [
        make_job(company="Wd", url="https://www.indeed.com/viewjob?jk=9", apply_url="https://x.wd5.myworkdayjobs.com/1", site="indeed")]
    FakeTailor.scores = {"Best": 9, "Good": 7, "Wd": 10}
    assert pipeline.run(auto=True) == 0
    # The clock only moves in sleep() here, so every pause is long enough for all company sites.
    assert [c for c, _ in pipeline.applied] == ["A", "Best", "Good", "Wd", "B", "C"]


def test_dice_goes_on_when_the_browser_agent_runs_out_of_ai_requests(pipeline, sandbox, waits):
    pipeline.jobs = [dice_job(c) for c in "ABC"] + jobs("One", "Two")
    pipeline.results = {"One": ("ERROR", "429 RESOURCE_EXHAUSTED")}
    with pytest.raises(main.FatalAPIError):   # the report says that the limit was reached
        pipeline.run(auto=True)
    assert [c for c, _ in pipeline.applied] == ["A", "One", "B", "C"]
    assert [i["job_obj"].company for i in main.load_pending()] == ["One"]
    assert [i["job_obj"].company for i in main.load_queue()] == ["Two"]
    assert "2 saved for the next run" in main.left_out_lines()


def test_email_says_what_was_left_out_and_why(pipeline, sandbox):
    pipeline.jobs = [board_job("In", "https://www.indeed.com/viewjob?jk=1"), *jobs("Low", "Junior X", "Ok")]
    FakeTailor.scores = {"Low": 2}
    pipeline.run(auto=True)
    lines = main.left_out_lines()
    assert "1 can only be sent inside Indeed, which doesn't allow bots" in lines
    assert "1 entry-level or low-paid" in lines and "1 below your match score" in lines
    row = main.record_run(args(auto=True), main.datetime.now(), "ok")
    assert (row["Tailored"], row["Submitted"]) == (1, 1)


def test_dice_jobs_wait_when_dice_signed_the_agent_out(pipeline, sandbox, waits):
    pipeline.jobs = [dice_job(c) for c in "ABC"] + jobs("Site")
    pipeline.results = {"A": ("LOGIN_REQUIRED", "Dice asks you to log in. Log in to Dice again")}
    assert pipeline.run(auto=True) == 0
    assert [c for c, _ in pipeline.applied] == ["A", "Site"]
    assert [i["job_obj"].company for i in main.load_pending()] == ["A"] and len(main.load_queue()) == 2
    assert main.left_out_lines()[0].startswith("DICE SIGNED YOU OUT")
    assert {r["Company"] for r in log_rows(sandbox)} == {"Site"}


def test_agents_own_reports_do_not_stop_the_dice_jobs(pipeline, sandbox, monkeypatch):
    async def fake_apply(job, *a, **kw):
        return "APPROVED_UNCONFIRMED", f"{main.AGENT_SAYS_SENT} ok"

    monkeypatch.setattr(main, "apply_to_job", fake_apply)
    monkeypatch.setattr(main.asyncio, "sleep", lambda s: __import__("asyncio").wait_for(_nothing(), 1))
    pipeline.jobs = [dice_job(c) for c in "ABCDE"]
    pipeline.run(auto=True, max_apps=5)
    assert len(log_rows(sandbox)) == 5 and not main.dice_waits()


async def _nothing():
    pass


def test_extra_dice_searches_need_a_good_score_and_are_scored_last(pipeline, sandbox, monkeypatch):
    monkeypatch.setattr(main.asyncio, "sleep", lambda s: __import__("asyncio").wait_for(_nothing(), 1))
    config = json.loads((sandbox / "config.json").read_text())
    config["dice"] = {"min_match_score": 0, "extra_min_match_score": 5, "extra_max_per_run": 2}
    (sandbox / "config.json").write_text(json.dumps(config))
    pipeline.jobs = [dice_job("Bad", extra=True), dice_job("Good", extra=True), dice_job("Later", extra=True), dice_job("Usual")]
    FakeTailor.scores = {"Bad": 3, "Good": 9, "Usual": 2}
    pipeline.run(auto=True, max_apps=5)
    assert [c for c, _ in pipeline.applied] == ["Good", "Usual"]   # best first, and the usual rule still sends a low score
    assert [r["Company"] for r in log_rows(sandbox)][0] == "Bad"
    assert [(i["job_obj"].company, i["job_obj"].extra) for i in main.load_queue()] == [("Later", True)]
    assert "https://www.dice.com/job-detail/bad" in main.scraper.load_processed(main.LOG_PATH, 0)[0]   # not scored again


def test_same_resume_run_leaves_extra_jobs_out(pipeline, sandbox, monkeypatch):
    main.save_queue([{"job_obj": dice_job("Extra", extra=True), "score": None, "reasoning": "", "added": "2999-01-01 00:00"}])
    assert pipeline.run(same_resume=True) == 0
    assert pipeline.applied == [] and len(main.load_queue()) == 1


def test_dice_jobs_can_be_handed_over_without_opening_dice(pipeline, sandbox, monkeypatch):
    config = json.loads((sandbox / "config.json").read_text())
    config["applier"]["dice_submit"] = "hand_over"
    (sandbox / "config.json").write_text(json.dumps(config))
    pipeline.jobs = [dice_job("A"), *jobs("Own")]
    pipeline.run(auto=True, max_apps=5)
    assert [c for c, _ in pipeline.applied] == ["Own"]
    assert {r["Company"]: r["Status"] for r in log_rows(sandbox)} == {"A": "APPLY_YOURSELF", "Own": "SUBMITTED"}
    monkeypatch.setattr(main.subprocess, "run", lambda *a, **k: pytest.fail("Dice must not be opened"))
    main.LAST_DICE.append(1.0)
    assert main.sync_dice_after_run(main.datetime.now()) == []
    assert pipeline.run(same_resume=True) == 2 and len(pipeline.applied) == 1
