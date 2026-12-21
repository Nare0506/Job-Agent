"""gemini_browser.py: waiting out an overloaded model and moving to the next one."""

import asyncio
from types import SimpleNamespace

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.google import GoogleModel

import gemini_browser


@pytest.fixture
def ask(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    calls, slept = [], []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(gemini_browser.asyncio, "sleep", sleep)

    def go(models, answer):
        async def request(self, *args):
            calls.append(self._model_name)
            result = answer(self._model_name, len(calls))
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(GoogleModel, "request", request)
        model = gemini_browser.PatientChatGoogle(models).pydantic_model()
        return asyncio.run(model.request([], None, None)), model, calls, slept

    return go


BUSY = ModelHTTPError(503, "A", {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}})


def test_waits_for_a_busy_model(ask):
    result, _, calls, slept = ask(["A", "B"], lambda m, n: BUSY if n < 3 else "ok")
    assert result == "ok" and calls == ["A"] * 3 and slept == [5, 15]


def test_moves_on_and_drops_the_old_models_signatures(ask):
    result, model, calls, _ = ask(["A", "B"], lambda m, n: BUSY if m == "A" else "ok")
    assert result == "ok" and calls == ["A"] * 5 + ["B"] and model.model_name == "B"
    assert model.accepts_stateless_artifacts(SimpleNamespace(model_name="A"), None) is False


def test_daily_limit_moves_on_without_waiting(ask):
    used_up = ModelHTTPError(429, "A", {"error": {"message": "limit", "quotaId": "GenerateRequestsPerDayPerProject"}})
    _, _, calls, slept = ask(["A", "B"], lambda m, n: used_up if m == "A" else "ok")
    assert calls == ["A", "B"] and slept == []


def test_gives_up_when_every_model_is_busy_and_other_errors_are_not_retried(ask):
    with pytest.raises(ModelHTTPError):
        ask(["A"], lambda m, n: BUSY)
    with pytest.raises(ModelHTTPError):
        ask(["A", "B"], lambda m, n: ModelHTTPError(400, "A", "bad request"))
