"""llm.py: the Gemini (free tier) backend's retries, model fallbacks and fatal errors, and the config."""

import os

import pytest
from google.genai import errors

import ai_costs
import llm
import main
from llm import FatalAIError, GeminiBackend, ai_config, classify_gemini_error, make_backend, retry_delay
from tailor import FitScore, Tailor

SCORE = FitScore(score=8, reasoning="Good", matching_qualifications=["AWS"], missing_qualifications=[], entry_level_or_low_paid=False)


def quota_error(per: str = "Minute", delay: str = "37s", limit: int = 10):
    return errors.ClientError(429, {"error": {
        "code": 429, "status": "RESOURCE_EXHAUSTED",
        "message": f"Quota exceeded for metric: generate_content_free_tier_requests, limit: {limit}.",
        "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                     "violations": [{"quotaId": f"GenerateRequestsPer{per}PerProjectPerModel-FreeTier"}]},
                    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]}})


class FakeResponse:
    def __init__(self, parsed=None, text=None, finish_reason="STOP"):
        self.parsed, self.text = parsed, text
        self.candidates = [type("C", (), {"finish_reason": finish_reason})()]


class FakeGemini:
    """Replaces genai.Client(). Queue replies (FakeResponse or an exception to raise) with .queue."""

    def __init__(self):
        self.queue, self.calls = [], []
        self.models = self

    def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def gemini(monkeypatch):
    from google import genai

    client = FakeGemini()
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(genai, "Client", lambda *a, **k: client)
    return client


def backend(models=("m1", "m2")):
    b = GeminiBackend(list(models), seconds_between_calls=0)
    b.slept = []
    b.sleep = b.slept.append
    return b


def ask(b):
    return b.parse(system="sys", context="<master_resume>JANE</master_resume>", prompt="job", schema=FitScore,
                   effort="low", max_tokens=100)


def test_parse_returns_the_structured_reply(gemini):
    gemini.queue = [FakeResponse(parsed=SCORE)]
    assert ask(backend()) == SCORE
    call = gemini.calls[0]
    assert call["model"] == "m1" and call["contents"] == "job"
    assert call["config"].response_schema is FitScore
    assert call["config"].response_mime_type == "application/json"
    assert call["config"].system_instruction == ["sys", "<master_resume>JANE</master_resume>"]


def test_parse_falls_back_to_the_json_text(gemini):
    gemini.queue = [FakeResponse(text=SCORE.model_dump_json())]
    assert ask(backend()) == SCORE


@pytest.mark.parametrize("finish,message", [("SAFETY", "declined"), ("MAX_TOKENS", "No valid structured output")])
def test_empty_reply_raises(gemini, finish, message):
    gemini.queue = [FakeResponse(finish_reason=finish)]
    with pytest.raises(RuntimeError, match=message):
        ask(backend())


def test_per_minute_limit_is_waited_out(gemini):
    gemini.queue = [quota_error("Minute", "37s"), FakeResponse(parsed=SCORE)]
    b = backend()
    assert ask(b) == SCORE
    assert b.slept == [38.0]
    assert [c["model"] for c in gemini.calls] == ["m1", "m1"]


def test_daily_limit_moves_to_the_next_model_for_good(gemini):
    gemini.queue = [quota_error("Day"), FakeResponse(parsed=SCORE), FakeResponse(parsed=SCORE)]
    b = backend()
    ask(b)
    ask(b)
    assert [c["model"] for c in gemini.calls] == ["m1", "m2", "m2"]


def test_unknown_model_moves_to_the_next_model(gemini):
    gemini.queue = [errors.ClientError(404, {"error": {"code": 404, "message": "models/m1 is not found"}}),
                    FakeResponse(parsed=SCORE)]
    assert ask(backend()) == SCORE


def test_every_model_used_up_stops_the_run(gemini):
    gemini.queue = [quota_error("Day"), quota_error("Day")]
    with pytest.raises(FatalAIError, match="daily limit"):
        ask(backend())


def test_bad_key_stops_the_run(gemini):
    gemini.queue = [errors.ClientError(400, {"error": {"code": 400, "message": "API key not valid. Please pass a valid API key."}})]
    with pytest.raises(FatalAIError, match="GEMINI_API_KEY"):
        ask(backend())


def test_missing_key_stops_the_run(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(FatalAIError, match="aistudio.google.com"):
        GeminiBackend(["m1"])


def test_server_errors_are_retried_then_raised(gemini):
    busy = errors.ServerError(503, {"error": {"code": 503, "message": "overloaded"}})
    gemini.queue = [busy] * 5
    b = backend(models=["m1"])
    with pytest.raises(errors.ServerError):
        ask(b)
    assert len(b.slept) == GeminiBackend.max_waits


def test_overloaded_model_is_replaced_by_the_next(gemini):
    busy = errors.ServerError(503, {"error": {"code": 503, "message": "overloaded"}})
    gemini.queue = [busy] * 5 + [FakeResponse(parsed=SCORE)]
    assert ask(backend()) == SCORE
    assert gemini.calls[-1]["model"] != gemini.calls[0]["model"]


def test_browser_models_end_with_the_ones_that_have_a_large_daily_limit():
    assert llm.browser_models({}) == ["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert llm.browser_models({"ai": {"gemini_browser_fallback_models": []}}) == ["gemini-3.6-flash"]


def test_scoring_uses_its_own_models(gemini, master_resume, job):
    scoring = llm.make_scoring_backend({})
    assert scoring.models == ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
    assert llm.make_scoring_backend({"ai": {"provider": "claude"}}) is None

    used = []

    class Fake:
        def __init__(self, name):
            self.name = name

        def parse(self, **kw):
            used.append(self.name)
            return SCORE

    tailor = Tailor(master_resume, backend=Fake("writing"), scoring_backend=Fake("scoring"))
    assert tailor.score_job(job).score == 8 and used == ["scoring"]


def test_calls_are_spaced_out(gemini):
    gemini.queue = [FakeResponse(parsed=SCORE), FakeResponse(parsed=SCORE)]
    b = GeminiBackend(["m1"], seconds_between_calls=6)
    b.slept = []
    b.sleep = b.slept.append
    ask(b)
    ask(b)
    assert len(b.slept) == 1 and 5 < b.slept[0] <= 6


def test_classify_and_retry_delay():
    assert classify_gemini_error(quota_error("Minute")) == "wait"
    assert classify_gemini_error(quota_error("Day")) == "next_model"
    assert classify_gemini_error(quota_error("Minute", limit=0)) == "next_model"  # not on the free tier
    assert classify_gemini_error(errors.ClientError(403, {"error": {"code": 403, "message": "denied"}})) == "fatal"
    assert retry_delay(quota_error(delay="12s")) == 13.0
    assert retry_delay(errors.ClientError(429, {"error": {"code": 429, "message": "slow down"}})) == 30.0


def test_ai_config_defaults_to_gemini():
    assert ai_config({})["provider"] == "gemini"
    assert ai_config({"ai": {"provider": "Claude"}})["provider"] == "claude"
    with pytest.raises(ValueError):
        ai_config({"ai": {"provider": "gpt"}})


def test_make_backend_builds_the_configured_provider(gemini, fake_claude):
    g = make_backend({"ai": {"gemini_model": "a", "gemini_fallback_models": ["b", "a"]}})
    assert isinstance(g, GeminiBackend) and g.models == ["a", "b"]
    c = make_backend({"ai": {"provider": "claude", "claude_model": "claude-x"}})
    assert isinstance(c, llm.ClaudeBackend) and c.model == "claude-x"


def test_tailor_scores_with_gemini(gemini, master_resume, job):
    gemini.queue = [FakeResponse(parsed=SCORE)]
    result = Tailor(master_resume, backend=backend()).score_job(job)
    assert result.score == 8
    assert "JANE DOE" in gemini.calls[0]["config"].system_instruction[1]
    assert "Acme Corp" in gemini.calls[0]["contents"]


def test_fatal_ai_error_stops_the_pipeline():
    assert main.fatal_api_reason(FatalAIError("quota used up")) == "quota used up"


def test_answers_and_portal_sync_use_the_given_backend(gemini, job, profile, master_resume, sandbox):
    from answers import AnswerDesk, Decision
    from portals import PageReading, Reader

    gemini.queue = [FakeResponse(parsed=Decision(answer="Yes", confidence="high", reason="On resume", reusable=False)),
                    FakeResponse(parsed=PageReading(page_state="no_applications", applications=[], note="empty"))]
    b = backend()
    assert AnswerDesk(job, profile, master_resume, "unused", backend=b).answer("Do you know AWS?").startswith("Yes")
    assert "candidate_profile" in gemini.calls[0]["config"].system_instruction[1]
    assert Reader("unused", backend=b).read("Dice", "https://dice.com", "text", []).page_state == "no_applications"
    assert len(gemini.calls[1]["config"].system_instruction) == 1


def test_browser_model():
    assert llm.browser_model({}) == ("gemini", "gemini-3.6-flash")
    assert llm.browser_model({"ai": {"gemini_browser_model": "g"}}) == ("gemini", "g")
    assert llm.browser_model({"ai": {"provider": "claude"}, "applier": {"model": "claude-y"}}) == ("claude", "claude-y")


def test_pasted_key_is_cleaned_and_a_broken_one_stops_the_run(monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", " \x1b[200~AIza-good_key.1\x1b[201~\n")
    assert llm.clean_key("GEMINI_API_KEY") == "AIza-good_key.1" == os.environ["GEMINI_API_KEY"]
    monkeypatch.setenv("GEMINI_API_KEY", "AIza\u2019bad")
    with pytest.raises(FatalAIError, match="Copy the key again"):
        GeminiBackend(["m"])


def test_html_400_means_a_badly_pasted_key():
    exc = errors.ClientError(400, {"message": "<html><title>Error 400 (Bad Request)!!1</title></html>", "status": "Bad Request"})
    assert classify_gemini_error(exc) == "fatal"
    assert "pasted wrongly" in llm.gemini_fatal_message(exc)


GOOD_KEY = "AIza" + "a1_-B" * 7


@pytest.mark.parametrize("raw,key,says", [
    (GOOD_KEY, GOOD_KEY, "39 characters"),
    (f"\x1b[200~{GOOD_KEY}\x1b[201~", GOOD_KEY, "39"),
    (f' GEMINI_API_KEY="{GOOD_KEY}" ', GOOD_KEY, "39"),
    ("AQ.Ab8RN6" + "x" * 40, "AQ.Ab8RN6" + "x" * 40, "AQ."),
    ("\x16", "", "Cmd+V"),
    ("cd ~/job-agent && git pull", "", "isn't a Gemini key"),
])
def test_key_prompt_finds_the_key_and_never_shows_it(raw, key, says):
    got, message = llm.key_from_paste(raw)
    assert got == key and says in message
    assert not key or key not in message


def test_set_key_retries_until_the_key_works_and_keeps_other_settings(sandbox, monkeypatch):
    env = sandbox / ".env"
    env.write_text("EMAIL_TO=a@b.c\nGEMINI_API_KEY=\x16\n", encoding="utf-8")
    monkeypatch.setattr(llm, "__file__", str(sandbox / "llm.py"))
    monkeypatch.setenv("GEMINI_API_KEY", "")
    typed = iter(["not a key", GOOD_KEY])
    monkeypatch.setattr("getpass.getpass", lambda prompt: next(typed))
    monkeypatch.setattr(llm, "check", lambda name="GEMINI_API_KEY": 0)
    assert llm.set_key() == 0
    assert env.read_text(encoding="utf-8") == f"GEMINI_API_KEY={GOOD_KEY}\nEMAIL_TO=a@b.c\n"


# ---- the paid key --------------------------------------------------------------------
@pytest.fixture
def two_keys(monkeypatch):
    from google import genai

    clients = {"free-key": FakeGemini(), "paid-key": FakeGemini()}
    monkeypatch.setenv("GEMINI_API_KEY", "free-key")
    monkeypatch.setenv("GEMINI_PAID_API_KEY", "paid-key")
    monkeypatch.setattr(genai, "Client", lambda api_key, **kw: clients[api_key])
    return clients["free-key"], clients["paid-key"]


def billed(input_tokens):
    reply = FakeResponse(parsed=SCORE)
    reply.usage_metadata = type("U", (), {"prompt_token_count": input_tokens, "cached_content_token_count": 0,
                                          "candidates_token_count": 100, "thoughts_token_count": 100})()
    return reply


def test_paid_key_is_only_offered_when_it_is_set_and_has_a_budget(monkeypatch):
    assert llm.paid_models({}) == []
    monkeypatch.setenv("GEMINI_PAID_API_KEY", "paid-key")
    assert llm.paid_models({}) == ["paid:gemini-3.5-flash-lite"] == llm.browser_models({})[-1:]
    assert llm.paid_models({"ai": {"monthly_budget_usd": 0}}) == []


def test_paid_key_takes_over_after_the_free_limits_and_stops_at_the_budget(two_keys):
    free, paid = two_keys
    b = GeminiBackend(["m1", "paid:gemini-3.5-flash-lite"], seconds_between_calls=0, budget=0.05)
    free.queue = [billed(1000), quota_error("Day")]
    paid.queue = [billed(100_000), billed(100_000)]   # about 3 cents each
    for _ in range(3):
        assert ask(b) == SCORE
    assert len(free.calls) == 2 and [c["model"] for c in paid.calls] == ["gemini-3.5-flash-lite"] * 2
    assert ai_costs.spent_this_month() == pytest.approx(0.061)
    with pytest.raises(FatalAIError, match=r"month's limit \(\$0.05\)"):
        ask(b)
    assert len(paid.calls) == 2


def test_refused_paid_key_does_not_look_like_a_bad_free_key(two_keys):
    free, paid = two_keys
    free.queue = [quota_error("Day")]
    paid.queue = [errors.ClientError(402, {"error": {"code": 402, "message": "no credit"}})]
    with pytest.raises(FatalAIError, match="paid key can't be used"):
        ask(GeminiBackend(["m1", "paid:m"], seconds_between_calls=0, budget=5))


def test_prices_double_for_flash_in_2027():
    from datetime import date
    before, after = (ai_costs.cost("gemini-3.8-flash", 1_000_000, 0, 0, d) for d in (date(2026, 12, 31), date(2027, 1, 1)))
    assert (before, after) == (0.75, 1.5)
    assert ai_costs.cost("gemini-3.5-flash-lite", 1_000_000, 1_000_000, 0) == pytest.approx(0.03)


def test_report_shows_spending_and_the_average_application():
    for job in ("Acme - SRE", "Beta - DevOps"):
        ai_costs.current_job = job
        for _ in range(10):
            ai_costs.record("applying", "gemini-3.5-flash-lite", job.startswith("Beta"), 20_000, 0, 400)
    text = "\n".join(ai_costs.summary(10, True))
    assert "Paid key: $0.07 of your $10.00 limit" in text and "10 free, 10 paid" in text
    assert "10 requests, 204,000 tokens; about $0.07" in text


def test_request_that_never_answers_is_given_up_and_the_next_model_tried(gemini):
    import httpx
    gemini.queue = [httpx.ReadTimeout("no answer")] * 2 + [FakeResponse(parsed=SCORE)]
    b = backend()
    assert ask(b) == SCORE and [c["model"] for c in gemini.calls] == ["m1", "m1", "m2"]


def test_real_client_does_not_wait_forever(monkeypatch):
    import socket
    import time

    with socket.create_server(("127.0.0.1", 0)) as silent:   # accepts the request and never answers
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", f"http://127.0.0.1:{silent.getsockname()[1]}")
        for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(llm, "REQUEST_SECONDS", 0.5)
        b = GeminiBackend(["m1"], seconds_between_calls=0)
        b.sleep = lambda s: None
        start = time.monotonic()
        with pytest.raises(llm._connection_errors()):
            ask(b)
        assert time.monotonic() - start < 20
