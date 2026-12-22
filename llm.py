"""
llm.py - The AI behind the agent: Google Gemini (free tier, the default) or Claude.

config.json:
    "ai": {
        "provider": "gemini",                  # "gemini" (free with a Google AI Studio key) or "claude"
        "gemini_model": "gemini-3.8-flash",
        "gemini_fallback_models": ["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        "gemini_scoring_models": ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"],
        "gemini_browser_model": "gemini-3.6-flash",   # fills in applications
        "gemini_browser_fallback_models": ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        "gemini_paid_model": "gemini-3.5-flash-lite",   # with GEMINI_PAID_API_KEY: used when the free limits run out
        "monthly_budget_usd": 10,              # the paid key stops here each month (see ai_costs.py)
        "claude_model": "claude-opus-5-5",
        "seconds_between_calls": 6             # stay under the free tier's requests-per-minute cap
    }

The provider is used for everything: scoring and tailoring, answering application questions,
the browser agent that fills in applications, and reading your applied-jobs pages (portal sync).

Keys come from .env: GEMINI_API_KEY for Gemini, ANTHROPIC_API_KEY for Claude.

Gemini's free tier has a cap per minute and a cap per day for each model: about 20 requests a day
for a Flash model and 500 for a Flash-Lite one. So each kind of work starts on its own model:
scoring (one request per job found) on Flash-Lite, resumes and answers on the best Flash model,
and the browser agent (dozens of requests per application) on another Flash model, then Flash-Lite. A per-minute 429 is
waited out and retried. When a model's daily cap is used up (or the model isn't offered on the
free tier), the next model in gemini_fallback_models is tried. Last comes the paid key, if there is one. When none is left, FatalAIError
stops the run; jobs that weren't scored aren't logged, so the next run picks them up.
"""

from __future__ import annotations

import logging
import os
import re
import time

from pydantic import BaseModel

import ai_costs

logger = logging.getLogger(__name__)

DEFAULTS = {
    "provider": "gemini",
    "gemini_model": "gemini-3.8-flash",
    "gemini_fallback_models": ["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
    "gemini_scoring_models": ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"],
    "gemini_browser_model": "gemini-3.6-flash",
    "gemini_browser_fallback_models": ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
    "gemini_paid_model": "gemini-3.5-flash-lite",
    "monthly_budget_usd": 10,
    "claude_model": "claude-opus-5-5",
    "seconds_between_calls": 6,
}

# Server-side fallback (Claude): if the main model declines a request for policy reasons, the
# API retries on its default fallback model instead of returning a refusal.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class FatalAIError(Exception):
    """The AI can't be used at all right now (no key, bad key, quota used up), so stop the run."""


def ai_config(config: dict) -> dict:
    """config.json "ai" merged over the defaults."""
    cfg = {**DEFAULTS, **(config.get("ai") or {})}
    cfg["provider"] = str(cfg["provider"]).lower().strip()
    if cfg["provider"] not in {"gemini", "claude"}:
        raise ValueError(f'config.json ai.provider must be "gemini" or "claude", not {cfg["provider"]!r}')
    return cfg


PAID = "paid:"   # "paid:<model>" in a list of models means: with GEMINI_PAID_API_KEY, within the monthly budget


def paid_models(config: dict) -> list[str]:
    """["paid:<model>"] if a paid key is set up, else []."""
    cfg = ai_config(config)
    if cfg["provider"] != "gemini" or not cfg["gemini_paid_model"] or float(cfg["monthly_budget_usd"]) <= 0:
        return []
    return [PAID + cfg["gemini_paid_model"]] if clean_key(PAID_KEY_NAME) else []


def within_budget(budget: float) -> bool:
    if (spent := ai_costs.spent_this_month()) < budget:
        return True
    logger.warning("The paid Gemini key reached this month's limit ($%.2f of $%.2f)", spent, budget)
    return False


def browser_model(config: dict) -> tuple[str, str]:
    """(provider, model) for the browser agent that fills in applications."""
    cfg = ai_config(config)
    if cfg["provider"] == "claude":
        return "claude", config.get("applier", {}).get("model") or cfg["claude_model"]
    return "gemini", cfg.get("gemini_browser_model") or cfg["gemini_model"]


def browser_models(config: dict) -> list[str]:
    """Gemini models for the browser agent, best first."""
    return list(dict.fromkeys([browser_model(config)[1], *ai_config(config)["gemini_browser_fallback_models"],
                               *paid_models(config)]))


def make_scoring_backend(config: dict):
    """Gemini only: a separate backend for scoring, so that it can't use up the models that write and apply."""
    cfg = ai_config(config)
    if cfg["provider"] != "gemini" or not cfg["gemini_scoring_models"]:
        return None
    return GeminiBackend([*cfg["gemini_scoring_models"], *paid_models(config)], work="scoring",
                         seconds_between_calls=float(cfg["seconds_between_calls"]),
                         budget=float(cfg["monthly_budget_usd"]))


def make_backend(config: dict, claude_model: str = ""):
    """The configured backend. claude_model overrides ai.claude_model (e.g. a cheaper model for sync)."""
    cfg = ai_config(config)
    if cfg["provider"] == "claude":
        return ClaudeBackend(claude_model or cfg["claude_model"])
    return GeminiBackend([cfg["gemini_model"], *cfg["gemini_fallback_models"], *paid_models(config)], work="writing",
                         seconds_between_calls=float(cfg["seconds_between_calls"]),
                         budget=float(cfg["monthly_budget_usd"]))


# --------------------------------------------------------------------------------------
# Claude
# --------------------------------------------------------------------------------------
class ClaudeBackend:
    name = "Claude"

    def __init__(self, model: str):
        import anthropic

        # Reads ANTHROPIC_API_KEY (or an `ant auth login` profile) automatically.
        self.client = anthropic.Anthropic()
        self.model = model

    def parse(self, *, system: str, context: str, prompt: str, schema: type[BaseModel], effort: str,
              max_tokens: int):
        response = self.client.beta.messages.parse(
            model=self.model,
            max_tokens=max_tokens,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            output_config={"effort": effort},
            system=[
                {"type": "text", "text": system},
                # The master resume is identical on every call, so cache it.
                *([{"type": "text", "text": context, "cache_control": {"type": "ephemeral"}}] if context else []),
            ],
            messages=[{"role": "user", "content": prompt}],
            output_format=schema,
        )
        if response.stop_reason == "refusal":
            raise RuntimeError("Claude declined this request")
        if response.stop_reason == "max_tokens" or response.parsed_output is None:
            raise RuntimeError(f"No valid structured output (stop_reason={response.stop_reason})")
        return response.parsed_output


# --------------------------------------------------------------------------------------
# Gemini (free tier)
# --------------------------------------------------------------------------------------
_RETRY_DELAY = re.compile(r"retry(?:Delay)?['\"]?\s*[:=]?\s*['\"]?(\d+(?:\.\d+)?)s", re.IGNORECASE)


# What Google AI Studio keys look like: AIza... (39 characters) or AQ....
_KEY = re.compile(r"AIza[0-9A-Za-z_\-]{35}(?![0-9A-Za-z_\-])|AQ\.[0-9A-Za-z._\-]{20,}")


def _strip_invisible(text: str) -> str:
    text = re.sub(r"\x1b\[[0-9;]*[~A-Za-z]", "", text)
    return re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u2060\ufeff]", "", text).strip()


def clean_key(name: str) -> str:
    """The key from the environment without the invisible characters a paste can add."""
    key = _strip_invisible(os.environ.get(name) or "").strip("'\"").strip()
    if found := _KEY.search(key):   # e.g. the whole "GEMINI_API_KEY=..." line was pasted
        key = found.group()
    if not key:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9._\-]+", key):
        raise FatalAIError(f"{name} in .env contains characters that don't belong in a key. Copy the key again from "
                           "https://aistudio.google.com/apikey and replace that line in .env.")
    os.environ[name] = key  # the browser agent reads it from here too
    return key


PAID_KEY_NAME = "GEMINI_PAID_API_KEY"
REQUEST_SECONDS = 300   # Google's library waits forever by default, and one lost answer then hangs the whole run


def _client(key: str):
    from google import genai
    from google.genai import types

    return genai.Client(api_key=key, http_options=types.HttpOptions(timeout=int(REQUEST_SECONDS * 1000)))


def _connection_errors() -> tuple:
    """No answer in time, or a dropped connection (google-genai uses httpx or httpx2, whichever is installed)."""
    found = []
    for name in ("httpx", "httpx2"):
        try:
            found.append(__import__(name).TransportError)
        except ImportError:
            pass
    return tuple(found)


class GeminiBackend:
    name = "Gemini"
    max_waits = 4           # per-minute 429s and 5xx errors waited out per request
    max_wait_seconds = 90

    def __init__(self, models: list[str], seconds_between_calls: float = 6.0, work: str = "other",
                 budget: float = 0.0):
        key = clean_key("GOOGLE_API_KEY") or clean_key("GEMINI_API_KEY")  # same order as Google's library
        if not key:
            raise FatalAIError("GEMINI_API_KEY is not set. Create a free key at https://aistudio.google.com/apikey "
                               "and put it in .env as GEMINI_API_KEY=...")
        self.client = _client(key)
        self.paid_client = (_client(clean_key(PAID_KEY_NAME))
                            if any(m.startswith(PAID) for m in models) else None)
        self.work, self.budget = work, budget
        self.models = [m for i, m in enumerate(models) if m and m not in models[:i]]
        self.gap = seconds_between_calls
        self._last_call = 0.0
        self.sleep = time.sleep

    def parse(self, *, system: str, context: str, prompt: str, schema: type[BaseModel], effort: str,
              max_tokens: int):
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=[system, context] if context else [system],
            response_mime_type="application/json",
            response_schema=schema,
        )
        while self.models:
            response = self._call(self.models[0], prompt, config)
            if response is not None:
                return _parsed(response, schema)
        paid = (f" The paid key can't be used either: this month's limit (${self.budget:.2f}) is reached, its credit "
                "is used up, or Google refused it." if self.paid_client else "")
        raise FatalAIError("The Gemini free tier's daily limit is used up for every configured model." + paid +
                           " The run stopped; the remaining jobs are tried on the next run (free limits reset at "
                           "midnight Pacific time).")

    def _call(self, model: str, prompt: str, config):
        """One request, waiting out short rate limits. None means: this model is done, try the next."""
        from google.genai import errors

        waits, paid, name = 0, model.startswith(PAID), model.removeprefix(PAID)
        while True:
            if paid and not within_budget(self.budget):
                self.models.pop(0)
                return None
            self._pace()
            try:
                client = self.paid_client if paid else self.client
                response = client.models.generate_content(model=name, contents=prompt, config=config)
                self._record(name, paid, response)
                return response
            except errors.APIError as exc:
                kind = classify_gemini_error(exc)
                if paid and kind == "fatal":   # the free key still works, so this isn't fatal for the run
                    logger.warning("The paid Gemini key was refused: %s", short(exc))
                    kind = "next_model"
                if kind == "fatal":
                    raise FatalAIError(gemini_fatal_message(exc)) from exc
                if kind in {"wait", "server"} and waits < self.max_waits:
                    waits += 1
                    delay = retry_delay(exc) if kind == "wait" else 5 * 2 ** waits
                    logger.info("Gemini %s is busy or rate-limited; waiting %.0fs", model, min(delay, self.max_wait_seconds))
                    self.sleep(min(delay, self.max_wait_seconds))
                    continue
                if kind in {"next_model", "wait"} or (kind == "server" and len(self.models) > 1):
                    # Daily cap used up, model not offered, or still busy or rate-limited after waiting.
                    logger.warning("Gemini %s unavailable (%s); trying the next model", model, short(exc))
                    self.models.pop(0)
                    return None
                raise
            except _connection_errors() as exc:
                waits += 2   # each try can take REQUEST_SECONDS, so two tries per model
                logger.warning("No answer from Gemini %s (%s)", name, type(exc).__name__)
                if waits < self.max_waits:
                    self.sleep(5)
                    continue
                if len(self.models) == 1:
                    raise
                self.models.pop(0)
                return None

    def _record(self, model: str, paid: bool, response) -> None:
        used = getattr(response, "usage_metadata", None)
        count = lambda name: getattr(used, name, None) or 0
        ai_costs.record(self.work, model, paid, count("prompt_token_count"), count("cached_content_token_count"),
                        count("candidates_token_count") + count("thoughts_token_count"))

    def _pace(self) -> None:
        wait = self._last_call + self.gap - time.monotonic()
        if wait > 0:
            self.sleep(wait)
        self._last_call = time.monotonic()


def _parsed(response, schema: type[BaseModel]):
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, schema):
        return parsed
    text = getattr(response, "text", None)
    if text:
        try:
            return schema.model_validate_json(text)
        except Exception:
            pass
    reason = ""
    try:
        reason = str(response.candidates[0].finish_reason)
    except Exception:
        pass
    if "SAFETY" in reason or "PROHIBITED" in reason:
        raise RuntimeError("Gemini declined this request")
    raise RuntimeError(f"No valid structured output (finish_reason={reason or 'unknown'})")


def short(exc: Exception) -> str:
    return " ".join(str(exc).split())[:200]


def classify_gemini_error(exc) -> str:
    """fatal | wait (per-minute 429) | next_model (daily cap, unknown model) | server (5xx) | other."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    text = str(exc)
    low = text.lower()
    if code in (401, 403) or "api key not valid" in low or "api_key_invalid" in low:
        return "fatal"
    if code == 400 and "<html" in low:  # Google's web page error: the request (its key) is malformed
        return "fatal"
    if code == 400 and ("location is not supported" in low or "billing" in low):
        return "fatal"
    if code in (402, 404):   # 402: the paid key has no credit left
        return "next_model"
    if code == 429:
        if "perday" in low.replace(" ", "") or "per day" in low or "limit: 0" in low:
            return "next_model"
        return "wait"
    if code in (500, 502, 503, 504):
        return "server"
    return "other"


def gemini_fatal_message(exc) -> str:
    low = str(exc).lower()
    if "location is not supported" in low:
        return "The Gemini API isn't offered in this server's region. Use a server in the US."
    if "<html" in low:
        return ("Google couldn't read the request, which usually means GEMINI_API_KEY in .env was pasted wrongly. "
                "Copy the key again from https://aistudio.google.com/apikey and replace that line in .env.")
    return ("The Gemini API key was rejected. Check GEMINI_API_KEY in .env "
            f"(create one at https://aistudio.google.com/apikey). Details: {short(exc)}")


def ai_busy(text: str) -> bool:
    """True if this error text says Gemini itself was overloaded (nothing wrong with the job)."""
    low = (text or "").lower()
    return any(s in low for s in ("503", "unavailable", "overloaded", "high demand"))


def retry_delay(exc) -> float:
    match = _RETRY_DELAY.search(str(exc))
    return float(match.group(1)) + 1 if match else 30.0


def key_from_paste(raw: str) -> tuple[str, str]:
    """(key, what to tell the user) for what was typed at the key prompt. The key is never shown in full."""
    text = _strip_invisible(raw)
    if not text:
        hint = " Paste with Cmd+V, not Ctrl+V." if "\x16" in raw else ""
        return "", f"Nothing was pasted.{hint}"
    if found := _KEY.search(text):
        key = found.group()
        return key, f"Got a key: {len(key)} characters, starting with {key[:4]}."
    return "", (f"That isn't a Gemini key: it has {len(text)} characters, but a key has no spaces and starts with "
                "AIza or AQ. Your clipboard may hold something else. Copy the key again, then come back here and "
                "press Cmd+V.")


def set_key(name: str = "GEMINI_API_KEY") -> int:
    """Ask for a Gemini key until one works, and save it in .env. Same return codes as check()."""
    from getpass import getpass
    from pathlib import Path

    env = Path(__file__).resolve().parent / ".env"
    print("Copy your key from https://aistudio.google.com/apikey (use the copy button next to it).")
    for _ in range(5):
        raw = getpass("Paste the key here with Cmd+V and press Enter (nothing shows while you paste; just Enter to skip): ")
        if not raw:
            return 1
        key, message = key_from_paste(raw)
        print(message)
        if not key:
            continue
        other = "GEMINI_API_KEY" if name == PAID_KEY_NAME else PAID_KEY_NAME
        lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
        if f"{other}={key}" in lines:
            print("That is the same key as your other one. The paid key must come from a second Google project with "
                  "billing, so that the first one stays free.")
            continue
        lines = [l for l in lines if not l.startswith(f"{name}=")]
        env.write_text("\n".join([f"{name}={key}", *lines]) + "\n", encoding="utf-8")
        env.chmod(0o600)
        os.environ[name] = key
        code = check(name)
        if code != 1:
            return code
    return 1


def check(name: str = "GEMINI_API_KEY") -> int:
    """Is the AI key usable? 0 = yes, 1 = the key is missing or wrong, 2 = couldn't tell (e.g. no network)."""
    import json
    from pathlib import Path

    from dotenv import load_dotenv

    base = Path(__file__).resolve().parent
    load_dotenv(base / ".env")
    cfg = ai_config(json.loads((base / "config.json").read_text(encoding="utf-8")))
    if cfg["provider"] != "gemini":
        print("Using Claude; the Gemini key isn't needed.")
        return 0
    try:
        if name == PAID_KEY_NAME:
            _client(clean_key(name)).models.get(model=cfg["gemini_paid_model"])
        else:
            GeminiBackend([cfg["gemini_model"]]).client.models.get(model=cfg["gemini_model"])
    except FatalAIError as exc:
        print(exc)
        return 1
    except Exception as exc:
        if classify_gemini_error(exc) == "fatal":
            print(gemini_fatal_message(exc))
            return 1
        print(f"Couldn't check the Gemini key: {short(exc)}")
        return 2
    print("Gemini key: OK")
    if name == PAID_KEY_NAME:
        print(f"The agent uses it when the free limits run out, up to ${float(cfg['monthly_budget_usd']):.2f} a month.")
    return 0


if __name__ == "__main__":
    import sys

    # python llm.py: check the key. --set-key: replace it. --set-paid-key: add or replace the paid one.
    if "--set-paid-key" in sys.argv:
        raise SystemExit(set_key(PAID_KEY_NAME))
    raise SystemExit(set_key() if "--set-key" in sys.argv else check())
