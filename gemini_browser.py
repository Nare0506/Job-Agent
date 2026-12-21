"""
gemini_browser.py - Gemini for the browser agent, with patience.

Free Gemini models often answer "503 high demand" for a minute or two. browser-use gives up after
three quick tries, which would throw away a half-filled application. This model waits longer, then
carries on with the next free model in the same browser window.
"""

from __future__ import annotations

import asyncio
import logging

from browser_use import ChatGoogle
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.models.google import GoogleModel

from llm import classify_gemini_error, retry_delay, short

logger = logging.getLogger(__name__)

WAITS = (5, 15, 30, 60)   # seconds between tries of one model
MAX_WAIT = 90


class PatientGoogleModel(GoogleModel):
    def __init__(self, models: list[str], **kwargs):
        super().__init__(models[0], **kwargs)
        self._backups = list(models[1:])
        self._switched = False

    def accepts_stateless_artifacts(self, message, *args, **kwargs):
        # A "thought signature" is only valid for the model that wrote it. Pydantic AI sends Google's
        # documented placeholder for the ones refused here.
        if self._switched and not str(getattr(message, "model_name", "") or "").startswith(self._model_name):
            return False
        return super().accepts_stateless_artifacts(message, *args, **kwargs)

    async def request(self, messages, model_settings, model_request_parameters):
        tries = 0
        while True:
            try:
                return await super().request(messages, model_settings, model_request_parameters)
            except ModelAPIError as exc:
                kind = classify_gemini_error(exc)
                if kind in {"wait", "server"} and tries < len(WAITS):
                    delay = min(max(WAITS[tries], retry_delay(exc) if kind == "wait" else 0), MAX_WAIT)
                    tries += 1
                    print(f"   Gemini {self._model_name} is busy; trying again in {delay:.0f}s", flush=True)
                    await asyncio.sleep(delay)
                    continue
                if kind in {"wait", "server", "next_model"} and self._backups:
                    logger.warning("Gemini %s unavailable (%s)", self._model_name, short(exc))
                    self._model_name, self._switched, tries = self._backups.pop(0), True, 0
                    self.__dict__.pop("profile", None)   # cached per model
                    print(f"   Continuing with {self._model_name}", flush=True)
                    continue
                raise


class PatientChatGoogle(ChatGoogle):
    def __init__(self, models: list[str]):
        super().__init__(models[0])
        self.models = list(models)

    def pydantic_model(self):
        plain = super().pydantic_model()   # finds the API key and builds the provider
        return PatientGoogleModel(self.models, provider=plain._provider)
