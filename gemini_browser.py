"""
gemini_browser.py - Gemini for the browser agent, with patience.

Free Gemini models often answer "503 high demand" for a minute or two. browser-use gives up after
three quick tries, which would throw away a half-filled application. This model waits longer, then
carries on with the next free model in the same browser window. A "paid:" model at the end of the
list uses the paid key, within the monthly budget (see ai_costs.py).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from browser_use import ChatGoogle
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.providers.google import GoogleProvider

import ai_costs
from llm import PAID, PAID_KEY_NAME, classify_gemini_error, clean_key, retry_delay, short, within_budget

logger = logging.getLogger(__name__)

WAITS = (5, 15, 30, 60)   # seconds between tries of one model
MAX_WAIT = 90


class PatientGoogleModel(GoogleModel):
    def __init__(self, models: list[str], budget: float = 0.0, **kwargs):
        super().__init__(models[0], **kwargs)
        self._backups = list(models[1:])
        self._switched: datetime | None = None
        self._paid, self._budget = False, budget

    def accepts_stateless_artifacts(self, message, *args, **kwargs):
        # A "thought signature" is only valid for the model that wrote it. Pydantic AI sends Google's
        # documented placeholder for the ones refused here.
        if self._switched:
            written = getattr(message, "timestamp", None)
            same = str(getattr(message, "model_name", "") or "").startswith(self._model_name)
            if not same or written is None or written < self._switched:
                return False
        return super().accepts_stateless_artifacts(message, *args, **kwargs)

    async def request(self, messages, model_settings, model_request_parameters):
        tries = 0
        while True:
            try:
                if self._paid and not within_budget(self._budget):
                    raise ModelHTTPError(429, self._model_name, "RESOURCE_EXHAUSTED: the free quota and this month's "
                                                                "AI budget are used up (limit per day / month)")
                response = await super().request(messages, model_settings, model_request_parameters)
                self._record(response)
                return response
            except ModelAPIError as exc:
                kind = classify_gemini_error(exc)
                if self._paid and kind in {"fatal", "next_model"} and "RESOURCE_EXHAUSTED" not in str(exc):
                    raise ModelHTTPError(429, self._model_name, "RESOURCE_EXHAUSTED: the free quota is used up and Google "
                                                                f"refused the paid key: {short(exc)}") from exc
                if kind in {"wait", "server"} and tries < len(WAITS):
                    delay = min(max(WAITS[tries], retry_delay(exc) if kind == "wait" else 0), MAX_WAIT)
                    tries += 1
                    print(f"   Gemini {self._model_name} is busy; trying again in {delay:.0f}s", flush=True)
                    await asyncio.sleep(delay)
                    continue
                if kind in {"wait", "server", "next_model"} and self._backups:
                    logger.warning("Gemini %s unavailable (%s)", self._model_name, short(exc))
                    self._use(self._backups.pop(0))
                    tries = 0
                    continue
                raise


    def _use(self, model: str) -> None:
        self._paid, self._model_name = model.startswith(PAID), model.removeprefix(PAID)
        if self._paid:
            self._provider = GoogleProvider(api_key=clean_key(PAID_KEY_NAME))
        self._switched = datetime.now(timezone.utc)
        self.__dict__.pop("profile", None)   # cached per model
        print(f"   Continuing with {self._model_name}{' (paid key)' if self._paid else ''}", flush=True)

    def _record(self, response) -> None:
        used = getattr(response, "usage", None)
        count = lambda name: getattr(used, name, None) or 0
        ai_costs.record("applying", self._model_name, self._paid, count("input_tokens"), count("cache_read_tokens"),
                        count("output_tokens"))


class PatientChatGoogle(ChatGoogle):
    def __init__(self, models: list[str], budget: float = 0.0):
        super().__init__(models[0])
        self.models, self.budget = list(models), budget

    def pydantic_model(self):
        plain = super().pydantic_model()   # finds the API key and builds the provider
        return PatientGoogleModel(self.models, budget=self.budget, provider=plain._provider)
