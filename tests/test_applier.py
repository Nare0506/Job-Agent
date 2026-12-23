import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import make_job

import applier
from applier import RETRY_BROWSER, ApplicationOutcome, _build_tools, _task_prompt, apply_to_job


class FakeDesk:
    def __init__(self):
        self.questions = []

    def answer(self, question, options="", field_type=""):
        self.questions.append((question, options, field_type))
        return "Yes\n(confidence: high; resume)"


def tools_by_name(state, auto, desk=None):
    tools = _build_tools(state, desk or FakeDesk(), auto)
    return {t.name: t.function for t in tools.functions}


def new_state():
    from datetime import datetime
    return {"approval_requested": False, "approved": False, "started": datetime.now().astimezone()}


# ---- the custom browser tools ---------------------------------------------------------
def test_interactive_submit_needs_a_typed_yes(monkeypatch):
    state = new_state()
    fns = tools_by_name(state, auto=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "no")
    assert fns["request_submit_approval"]("All filled").startswith("REJECTED")
    assert state == {**state, "approval_requested": True, "approved": False, "summary": "All filled"}

    monkeypatch.setattr("builtins.input", lambda prompt="": " Y ")
    assert fns["request_submit_approval"]("All filled").startswith("APPROVED")
    assert state["approved"] is True


def test_auto_mode_approves_without_asking(monkeypatch):
    state = new_state()
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("auto mode must not wait for input"))
    fns = tools_by_name(state, auto=True)
    assert fns["request_submit_approval"]("done").startswith("APPROVED")
    assert state["approved"] is True
    assert "ask_human" not in fns


def test_interactive_mode_has_ask_human(monkeypatch):
    fns = tools_by_name(new_state(), auto=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    assert fns["ask_human"]("Log in please") == "done"


def test_answer_question_goes_to_the_answer_desk():
    desk = FakeDesk()
    fns = tools_by_name(new_state(), auto=True, desk=desk)
    assert fns["answer_question"]("Do you know Docker?", "Yes | No", "radio").startswith("Yes")
    assert desk.questions == [("Do you know Docker?", "Yes | No", "radio")]


def test_email_code_auto_mode_without_imap_blocks():
    fns = tools_by_name(new_state(), auto=True)
    assert "blocked" in fns["get_email_verification_code"]("greenhouse")


def test_email_code_interactive_asks_the_person(monkeypatch):
    fns = tools_by_name(new_state(), auto=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "123456")
    assert fns["get_email_verification_code"]() == "CODE: 123456"


def test_email_code_read_from_inbox(monkeypatch):
    monkeypatch.setenv("EMAIL_IMAP_USER", "u")
    monkeypatch.setenv("EMAIL_IMAP_PASSWORD", "p")
    monkeypatch.setattr(applier, "fetch_verification_code", lambda since, hint: "654321")
    assert tools_by_name(new_state(), auto=True)["get_email_verification_code"]("gh") == "CODE: 654321"


def test_task_prompt(job, profile, tmp_path):
    p = _task_prompt(job, profile, tmp_path / "r.pdf", tmp_path / "c.pdf", "Dear team", auto=False)
    assert "NEVER click the final Submit" in p
    assert str((tmp_path / "r.pdf").resolve()) in p
    assert "jane.doe@example.com" in p and "Dear team" in p
    assert "ask_human" in p and "Nobody is at the keyboard" not in p
    auto = _task_prompt(job, profile, tmp_path / "r.pdf", tmp_path / "c.pdf", "x", auto=True)
    assert "Nobody is at the keyboard" in auto and "call ask_human" not in auto


# ---- apply_to_job with a fake browser and agent -----------------------------------------
class FakeBrowser:
    instances = []
    fail_start = False

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.killed = False
        FakeBrowser.instances.append(self)

    async def start(self):
        if FakeBrowser.fail_start:
            raise RuntimeError("Chrome failed to start\nmore details")

    async def kill(self):
        self.killed = True


def fake_agent(outcome, approve=None, crash=False, status="completed"):
    """approve=None: the agent never asks for approval; True/False: it asks and the person answers."""

    class FakeAgent:
        def __init__(self, task, llm, browser, tools, output_model_schema, judge):
            self.tools = {t.name: t.function for t in tools.functions}
            assert output_model_schema is ApplicationOutcome and judge is False

        async def run(self, max_steps, timeout):
            FakeAgent.timeout = timeout
            if crash:
                raise RuntimeError("CDP disconnected")
            if approve is not None:
                self.tools["request_submit_approval"]("summary")
            return SimpleNamespace(structured_output=outcome, status=status, error=None, steps=12, duration_s=300.0)

    return FakeAgent


@pytest.fixture
def run_apply(monkeypatch, job, profile, tmp_path):
    FakeBrowser.instances.clear()
    FakeBrowser.fail_start = False
    monkeypatch.setattr(applier, "Browser", FakeBrowser)
    monkeypatch.setattr(applier, "ChatAnthropic", lambda model: SimpleNamespace(model=model, provider="anthropic"))
    monkeypatch.setattr(applier, "PatientChatGoogle", lambda models, budget=0: SimpleNamespace(model=models[0], provider="google", models=models))
    monkeypatch.setattr(applier, "AnswerDesk", lambda *a, **k: FakeDesk())
    monkeypatch.setattr(applier, "free_profile", lambda: None)
    monkeypatch.setattr(applier, "browser_executable", lambda: "/usr/bin/chrome")
    monkeypatch.setattr(applier, "profile_dir", lambda: tmp_path / "profile")

    def go(agent_cls, auto=False, answer="y", **kw):
        monkeypatch.setattr(applier, "Agent", agent_cls)
        monkeypatch.setattr("builtins.input", lambda prompt="": answer)
        return asyncio.run(apply_to_job(job, profile, tmp_path / "r.pdf", tmp_path / "c.pdf", "letter", auto=auto, **kw))

    return go


def outcome(status, notes="ok"):
    return ApplicationOutcome(status=status, notes=notes)


def test_submitted_after_approval(run_apply):
    assert run_apply(fake_agent(outcome("submitted"), approve=True)) == ("SUBMITTED", "ok (12 steps, 5 min)")
    b = FakeBrowser.instances[0]
    assert b.kwargs["headless"] is False and b.kwargs["executable_path"] == "/usr/bin/chrome"
    assert b.killed is False  # interactive: the window stays open for you


def test_gemini_drives_the_browser_when_configured(run_apply):
    seen = {}

    class Agent(fake_agent(outcome("not_submitted"))):
        def __init__(self, task, llm, **kw):
            seen["llm"] = llm
            super().__init__(task, llm, **kw)

    run_apply(Agent, auto=True, provider="gemini", model="gemini-3.8-flash", headless=True)
    assert (seen["llm"].provider, seen["llm"].model) == ("google", "gemini-3.8-flash")
    assert FakeBrowser.instances[0].kwargs["headless"] is True


def test_submitted_without_approval_is_flagged(run_apply):
    assert run_apply(fake_agent(outcome("submitted"), approve=None))[0] == "SUBMITTED_WITHOUT_APPROVAL"


def test_rejected_is_not_submitted_even_if_agent_says_submitted(run_apply):
    assert run_apply(fake_agent(outcome("submitted"), approve=False), answer="n")[0] == "SUBMITTED_WITHOUT_APPROVAL"
    assert run_apply(fake_agent(outcome("error"), approve=False), answer="n")[0] == "NOT_SUBMITTED"


def test_approved_but_no_confirmation(run_apply):
    assert run_apply(fake_agent(outcome("not_submitted"), approve=True))[0] == "APPROVED_UNCONFIRMED"


def test_already_applied(run_apply):
    status, notes = run_apply(fake_agent(outcome("not_submitted", "ALREADY_APPLIED on 12/01")))
    assert status == "ALREADY_APPLIED"


def test_login_required_passes_through(run_apply):
    assert run_apply(fake_agent(outcome("login_required", "LinkedIn login wall"), approve=None), auto=True)[0] == "LOGIN_REQUIRED"


def test_auto_mode_closes_browser(run_apply):
    run_apply(fake_agent(outcome("submitted"), approve=True), auto=True)
    assert FakeBrowser.instances[0].killed is True


def test_agent_crash_is_error(run_apply):
    status, notes = run_apply(fake_agent(None, crash=True))
    assert status == "ERROR" and "CDP disconnected" in notes


def test_agent_did_not_finish(run_apply):
    status, notes = run_apply(fake_agent(None, status="max_steps"))
    assert status == "ERROR" and "max_steps" in notes


def test_browser_that_cannot_start_means_retry(run_apply, monkeypatch):
    FakeBrowser.fail_start = True
    monkeypatch.setattr(applier, "profile_in_use", lambda: False)
    status, notes = run_apply(fake_agent(outcome("submitted")))
    assert status == RETRY_BROWSER
    assert "Chrome failed to start" in notes and "more details" not in notes
    assert FakeBrowser.instances[0].killed is True


def test_busy_profile_means_retry(run_apply, monkeypatch):
    monkeypatch.setattr(applier, "free_profile", lambda: "Profile is open")
    assert run_apply(fake_agent(outcome("submitted"))) == (RETRY_BROWSER, "Profile is open")
    assert FakeBrowser.instances == []


def test_stopping_after_approval_is_never_an_error_that_gets_retried(run_apply):
    assert run_apply(fake_agent(None, approve=True))[0] == "APPROVED_UNCONFIRMED"


def test_unattended_run_that_forgot_to_ask_is_still_submitted(run_apply):
    assert run_apply(fake_agent(outcome("submitted"), approve=None), auto=True)[0] == "SUBMITTED"


def test_closed_job_is_not_something_you_must_do(run_apply):
    assert run_apply(fake_agent(outcome("job_closed", "expired"), approve=None), auto=True)[0] == "JOB_CLOSED"


def test_unattended_run_out_of_steps_is_an_error_to_retry_with_its_cost(run_apply):
    agent = fake_agent(outcome("not_submitted", "Reached step 1 of 2"), approve=None)
    status, notes = run_apply(agent, auto=True)
    assert status == "ERROR" and "Reached step 1 of 2 (12 steps, 5 min)" in notes
    assert agent.timeout == 50 * 60
    assert run_apply(agent)[0] == "NOT_SUBMITTED"   # with you there, it is your decision


def test_dice_jobs_start_at_the_application_form(profile, tmp_path):
    from applier import _task_prompt
    dice = make_job(url="https://www.dice.com/job-detail/b693c5c1-4035-44be-8ed2-a22b83686155",
                    apply_url="https://www.dice.com/job-detail/b693c5c1-4035-44be-8ed2-a22b83686155")
    prompt = lambda job: _task_prompt(job, profile, tmp_path / "r.pdf", tmp_path / "c.pdf", "letter", True)
    assert "https://www.dice.com/job-applications/b693c5c1-4035-44be-8ed2-a22b83686155/wizard" in prompt(dice)
    assert "About Dice" not in prompt(make_job(url="https://indeed.com/1", apply_url="https://acme.com/1"))


# ---- nothing is sent twice ---------------------------------------------------------------
@pytest.fixture
def dice_script(monkeypatch):
    """The Dice form script with its browser replaced. `then` is what happens after Submit was approved."""
    monkeypatch.setattr(applier.dice_form, "form_url", lambda job: "https://www.dice.com/job-applications/x/wizard")

    def setup(then, ask=True):
        async def fake(job, resume, cover, answer, approve, *rest, **kw):
            if ask:
                approve("summary")
            if isinstance(then, BaseException):
                raise then
            return then
        monkeypatch.setattr(applier.dice_form, "apply_on_dice", fake)
    return setup


@pytest.mark.parametrize("then", [RuntimeError("Target closed"), None])
@pytest.mark.parametrize("auto", [True, False])
def test_approved_dice_form_is_never_handed_to_the_agent(run_apply, dice_script, then, auto):
    dice_script(then)
    status, _ = run_apply(fake_agent(outcome("submitted"), approve=True), auto=auto)
    assert status == "APPROVED_UNCONFIRMED" and FakeBrowser.instances == []


@pytest.mark.parametrize("failures,status", [(1, "SUBMITTED"), (2, "RETRY_BROWSER")])
def test_browser_that_does_not_open_is_tried_once_more(run_apply, monkeypatch, failures, status):
    monkeypatch.setattr(applier.dice_form, "form_url", lambda job: "https://www.dice.com/job-applications/x/wizard")
    monkeypatch.setattr(applier, "REOPEN_SECONDS", 0)
    closed, tries = [], []

    async def fake(*args, **kw):
        tries.append(1)
        if len(tries) <= failures:
            raise applier.dice_form.BrowserNotOpened("Timeout 180000ms exceeded.")
        return "SUBMITTED", "ok"

    monkeypatch.setattr(applier.dice_form, "apply_on_dice", fake)
    monkeypatch.setattr(applier, "close_profile_browser", lambda: closed.append(1))
    assert run_apply(fake_agent(outcome("submitted")), auto=True, form_only=True)[0] == status
    assert len(tries) == 2 and len(closed) == failures and FakeBrowser.instances == []


def test_dice_form_that_stops_before_submit_goes_to_the_agent(run_apply, dice_script):
    dice_script(RuntimeError("no browser"), ask=False)
    assert run_apply(fake_agent(outcome("submitted"), approve=True))[0] == "SUBMITTED"


def test_the_agents_word_alone_does_not_confirm_a_dice_application(run_apply, dice_script):
    dice_script(None, ask=False)
    status, notes = run_apply(fake_agent(outcome("submitted"), approve=True), auto=True)
    assert status == "APPROVED_UNCONFIRMED" and notes.startswith(applier.AGENT_SAYS_SENT)
    dice_script(("SUBMITTED", "Dice confirmed the application"))
    assert run_apply(fake_agent(outcome("error")), auto=True)[0] == "SUBMITTED"


def test_agent_waits_until_the_forms_browser_is_gone(run_apply, dice_script, monkeypatch):
    dice_script(None, ask=False)
    answers_ = iter([None, "still open"])
    monkeypatch.setattr(applier, "free_profile", lambda: next(answers_))
    assert run_apply(fake_agent(outcome("submitted"))) == (RETRY_BROWSER, "still open")
    assert FakeBrowser.instances == []


def test_run_that_was_killed_after_approval_does_not_send_the_job_again(run_apply, dice_script):
    dice_script(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        run_apply(fake_agent(outcome("submitted")))
    dice_script(("SUBMITTED", "twice"))
    status, notes = run_apply(fake_agent(outcome("submitted")))
    assert status == "APPROVED_UNCONFIRMED" and "cut off" in notes
    assert run_apply(fake_agent(outcome("submitted")))[0] == "SUBMITTED"   # you asked for it again after checking


def test_finished_applications_leave_no_mark(run_apply):
    run_apply(fake_agent(outcome("submitted"), approve=True))
    assert applier._started() == {}


def test_never_opens_linkedin_indeed_or_monster(run_apply, profile, tmp_path):
    from applier import _task_prompt
    FakeBrowser.instances.clear()
    li = "https://www.linkedin.com/jobs/view/9"
    status, _ = asyncio.run(applier.apply_to_job(make_job(url=li, apply_url=li), profile, tmp_path / "r.pdf", tmp_path / "c.pdf", "x"))
    assert status == "BLOCKED" and FakeBrowser.instances == []
    prompt = _task_prompt(make_job(url=li, apply_url="https://acme.com/1"), profile, tmp_path / "r.pdf", tmp_path / "c.pdf", "x", True)
    assert li not in prompt and "Never open LinkedIn" in prompt
