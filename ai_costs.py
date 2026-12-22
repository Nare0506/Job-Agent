"""
ai_costs.py - What every Gemini request used, and the monthly limit for the paid key.

With GEMINI_PAID_API_KEY in .env, the agent uses the free models first and the paid key only when
their daily limits are used up. Every request is written to ai_usage.csv, and the paid key is not
used once this month's requests on it have cost ai.monthly_budget_usd (config.json).

The costs are worked out here from the token counts Google returns, so they can differ a little from
the bill (a request that Google charged but whose answer never arrived isn't counted). Prepaid
credit in Google AI Studio with auto-reload off is the hard limit.
"""

from __future__ import annotations

import csv
import logging
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

USAGE_PATH = Path(__file__).resolve().parent / "ai_usage.csv"
FIELDS = ["Time", "Work", "Job", "Model", "Key", "Input tokens", "Cached tokens", "Output tokens", "Cost USD"]

# USD per million tokens: input, cached input, output. https://ai.google.dev/gemini-api/docs/pricing
PRICES = {
    "gemini-3.1-flash-lite": (0.25, 0.025, 1.50),
    "gemini-3.5-flash-lite": (0.30, 0.03, 2.50),
    "gemini-3.6-flash": (1.50, 0.15, 7.50),   # from January 1, 2027; half of this before
    "gemini-3.8-flash": (1.50, 0.15, 7.50),
}
UNKNOWN_PRICE = (1.50, 1.50, 9.00)   # a model that isn't listed counts as an expensive one
HALF_PRICE_UNTIL = {"gemini-3.6-flash": date(2027, 1, 1), "gemini-3.8-flash": date(2027, 1, 1)}

current_job = ""   # set by main.py, so an application's requests can be added up


def cost(model: str, input_tokens: int, cached_tokens: int, output_tokens: int, day: date | None = None) -> float:
    fresh, cached, output = PRICES.get(model, UNKNOWN_PRICE)
    total = (max(input_tokens - cached_tokens, 0) * fresh + cached_tokens * cached + output_tokens * output) / 1e6
    return total / 2 if (day or date.today()) < HALF_PRICE_UNTIL.get(model, date.min) else total


def record(work: str, model: str, paid: bool, input_tokens: int, cached_tokens: int, output_tokens: int) -> None:
    """Add one request. Raises OSError for a paid request that can't be written: the limit depends on it."""
    price = cost(model, input_tokens, cached_tokens, output_tokens)
    try:
        new = not USAGE_PATH.exists()
        with USAGE_PATH.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            if new:
                w.writeheader()
            w.writerow({"Time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "Work": work, "Job": current_job,
                        "Model": model, "Key": "paid" if paid else "free", "Input tokens": input_tokens,
                        "Cached tokens": cached_tokens, "Output tokens": output_tokens, "Cost USD": f"{price:.6f}"})
    except OSError:
        if paid:
            raise
        logger.warning("Could not write %s", USAGE_PATH.name)


def rows(month: str = "") -> list[dict]:
    if not USAGE_PATH.exists():
        return []
    with USAGE_PATH.open(newline="", encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if (r.get("Time") or "").startswith(month)]


def spent_this_month() -> float:
    return sum(float(r["Cost USD"] or 0) for r in rows(datetime.now().strftime("%Y-%m")) if r["Key"] == "paid")


def summary(budget: float, paid_key: bool) -> list[str]:
    """Lines for `python main.py --report`."""
    month = rows(datetime.now().strftime("%Y-%m"))
    if not month:
        return []
    lines = ["AI use this month:"]
    if paid_key:
        lines.append(f"   Paid key: ${spent_this_month():.2f} of your ${budget:.2f} limit")
    free = sum(1 for r in month if r["Key"] == "free")
    lines.append(f"   Requests: {free} free, {len(month) - free} paid")
    applications: dict[str, list[dict]] = defaultdict(list)
    for r in month:
        if r["Work"] == "applying" and r["Job"]:
            applications[r["Job"]].append(r)
    if applications:
        n = len(applications)
        requests = [r for rs in applications.values() for r in rs]
        tokens = sum(int(r["Input tokens"] or 0) + int(r["Output tokens"] or 0) for r in requests)
        price = sum(cost("gemini-3.5-flash-lite", int(r["Input tokens"] or 0), int(r["Cached tokens"] or 0),
                         int(r["Output tokens"] or 0)) for r in requests)
        lines.append(f"   Average application ({n} so far): {len(requests) / n:.0f} requests, {tokens / n:,.0f} tokens; "
                     f"about ${price / n:.2f} if all of it were paid (gemini-3.5-flash-lite)")
    return lines
