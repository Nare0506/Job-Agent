"""
dice.py - Job discovery on Dice.

python-jobspy doesn't cover Dice, so this uses Dice's own free, public job search service
(https://www.dice.com/about/mcp), which needs no key and no login. Applying still happens in
the browser with your saved Dice login (see applier.py).

What to search for is set under "dice" in config.json. Anything left out there falls back to
the general "search" settings.

    python dice.py        # print what a Dice search finds right now; applies to nothing
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

MCP_URL = "https://mcp.dice.com/mcp"
PROTOCOL_VERSION = "2025-06-18"
TIMEOUT = 45
SECONDS_BETWEEN_CALLS = 0.5
# Dice's limit is per minute and shared by everyone using the service without a key.
RATE_LIMIT_WAITS = (15, 30, 60)
MAX_TOTAL_WAIT = 600   # per run; after that, jobs without a description are left for the next run


class DiceError(RuntimeError):
    """Dice's job search couldn't be reached or refused the request."""


class DiceClient:
    """Minimal client for the two Dice tools we need: search_jobs and get_job_details."""

    def __init__(self, url: str = MCP_URL):
        self.url = url
        self.http = requests.Session()
        self.http.headers.update({"Accept": "application/json, text/event-stream"})
        self._id = 0
        self._ready = False
        self._waited = 0

    def _post(self, payload: dict) -> requests.Response:
        try:
            resp = self.http.post(self.url, json=payload, timeout=TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as exc:
            raise DiceError(f"Dice request failed: {exc}") from exc
        return resp

    def _request(self, method: str, params: dict) -> dict:
        self._id += 1
        resp = self._post({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        if session := resp.headers.get("Mcp-Session-Id"):
            self.http.headers["Mcp-Session-Id"] = session
        message = _parse_reply(resp, self._id)
        if message.get("error"):
            raise DiceError(f"Dice returned an error: {message['error'].get('message', message['error'])}")
        return message.get("result") or {}

    def _start(self) -> None:
        if self._ready:
            return
        self._request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                     "clientInfo": {"name": "job-agent", "version": "1.0"}})
        self.http.headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._ready = True

    def call(self, tool: str, arguments: dict) -> dict:
        for wait in RATE_LIMIT_WAITS:
            try:
                return self._call_once(tool, arguments)
            except DiceError as exc:
                limited = "rate limit" in str(exc).lower() or "429" in str(exc)
                if not limited or self._waited + wait > MAX_TOTAL_WAIT:
                    raise
                self._waited += wait
                logger.info("Dice is busy (rate limit); trying again in %ss", wait)
                time.sleep(wait)
        return self._call_once(tool, arguments)

    def _call_once(self, tool: str, arguments: dict) -> dict:
        self._start()
        result = self._request("tools/call", {"name": tool, "arguments": arguments})
        text = "\n".join(c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text")
        if result.get("isError"):
            raise DiceError(f"Dice {tool} failed: {text[:300]}")
        data = result.get("structuredContent")
        if data is None:
            try:
                data = json.loads(text)
            except ValueError as exc:
                raise DiceError(f"Dice {tool} returned something unreadable: {text[:200]}") from exc
        if set(data) == {"result"} and isinstance(data["result"], dict):
            data = data["result"]
        return data

    def search(self, **filters) -> list[dict]:
        return self.call("search_jobs", {k: v for k, v in filters.items() if v not in (None, "", [])}).get("data") or []

    def description(self, guid: str) -> str:
        details = self.call("get_job_details", {"job_id": guid})
        skills = [s.get("name", "") if isinstance(s, dict) else str(s) for s in details.get("skills") or []]
        text = _plain_text(details.get("description") or "")
        if text and any(skills):
            text += "\n\nSkills: " + ", ".join(s for s in skills if s)
        return text


def _plain_text(markup: str) -> str:
    """Dice descriptions are HTML full of styling; keep the words, line breaks and bullets."""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", markup)
    text = re.sub(r"(?i)<li\b[^>]*>", "\n- ", text)
    text = re.sub(r"(?i)<br\s*/?>|</?(?:p|div|ul|ol|h[1-6]|tr|table)\b[^>]*>", "\n", text)
    text = html.unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", text)).replace("\xa0", " ")
    text = "\n".join(re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _parse_reply(resp: requests.Response, request_id: int) -> dict:
    """The JSON-RPC reply, whether the server answered with plain JSON or an event stream."""
    resp.encoding = "utf-8"
    try:
        if "text/event-stream" not in resp.headers.get("Content-Type", ""):
            return resp.json()
        for block in resp.text.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(line[5:].strip() for line in block.split("\n") if line.startswith("data:"))
            if data and (message := json.loads(data)).get("id") == request_id:
                return message
    except ValueError as exc:
        raise DiceError("Dice returned a reply that isn't valid JSON") from exc
    raise DiceError("Dice closed the connection without answering")


def posted_date(hours_old: int) -> str | None:
    """Dice only filters by 1, 3 or 7 days: pick the smallest that covers hours_old."""
    for hours, value in ((24, "ONE"), (72, "THREE"), (168, "SEVEN")):
        if hours_old <= hours:
            return value
    return None


def settings(search_cfg: dict, dice_cfg: dict | None) -> dict:
    """The Dice search settings, with the general search settings filling the gaps."""
    cfg = dict(dice_cfg or {})
    for key, default in (("search_terms", []), ("locations", [""]), ("results_per_search", 15), ("hours_old", 24)):
        cfg[key] = cfg.get(key) or search_cfg.get(key) or default
    if cfg.get("c2c_only") and not cfg.get("employment_types"):
        # Many C2C jobs are posted as plain "Contract" and mention C2C only in the text.
        cfg["employment_types"] = ["THIRD_PARTY", "CONTRACTS"]
    if not cfg.get("workplace_types") and search_cfg.get("is_remote"):
        cfg["workplace_types"] = ["Remote"]
    return cfg


def excluded(row: dict, cfg: dict) -> bool:
    title = str(row.get("title") or "").lower()
    company = str(row.get("companyName") or "").lower()
    wanted = cfg.get("title_must_contain") or []
    return (bool(wanted) and not any(w.lower() in title for w in wanted)
            or any(w.lower() in title for w in cfg.get("exclude_title_words") or [])
            or any(c.lower() in company for c in cfg.get("exclude_companies") or []))


_NO_C2C = re.compile(
    r"\b(?:no|not|without|cannot|can't|don't|unable to)\b[^.\n]{0,30}\b(?:c2c|corp[ -]*(?:to|2)[ -]*corp|third[ -]part(?:y|ies))\b"
    r"|\b(?:c2c|corp[ -]*(?:to|2)[ -]*corp)\b[^.\n]{0,25}\b(?:not|no)\b"
    r"|\b(?:only|strictly)\s*(?:on\s*)?w-?2\b|\bw-?2\s*(?:only|candidates only|profiles\b|candidates\b)", re.I)
_C2C = re.compile(r"\b(?:c2c|corp[ -]*(?:to|2)[ -]*corp)\b", re.I)
# "C2C or W2 only" accepts C2C, so it is read as plain "C2C" before looking for refusals.
_EITHER = re.compile(r"\bc2c\s*(?:or|and|,|/|&)\s*w-?2\b|\bw-?2\s*(?:or|and|,|/|&)\s*c2c\b", re.I)
_CLEARANCE = re.compile(
    r"\bts\s*/\s*sci\b|\bpolygraph\b|\btop[ -]secret\b|\bsecret clearance\b"
    r"|\b(?:security|dod|government|active|secret) clearance\b|\bclearance\b[^.\n]{0,20}\brequired\b", re.I)
_NO_CLEARANCE = re.compile(
    r"\b(?:no|not|without)\b[^.\n]{0,25}\bclearance\b|\bclearance\b[^.\n]{0,15}\b(?:not|isn't)\b[^.\n]{0,15}\b(?:required|needed|necessary)\b", re.I)
_LOCAL_ONLY = re.compile(
    r"\b(?:only|strictly)\s+locals?\b|\blocals?\s*(?:candidates?|applicants?|profiles?|consultants?|residents?)?\s*(?:is |are )?(?:only|required)\b"
    r"|\b(?:must|need to|should) be (?:a )?local\b|\bno relocation (?:candidates|allowed)\b|\bnon-?locals?\b[^.\n]{0,20}\bnot\b", re.I)


def reject_reason(row: dict, text: str, cfg: dict) -> str:
    """Why a job doesn't meet the rules that need its full text, or "" when it does."""
    text = f"{row.get('title') or ''}\n{text}"
    if cfg.get("c2c_only"):
        if _NO_C2C.search(re.sub(r"(?i)c2c\s+only", "C2C", _EITHER.sub("C2C", text))):
            return "doesn't take corp-to-corp"
        if not cfg.get("c2c_include_unstated") and "third party" not in str(row.get("employmentType") or "").lower() and not _C2C.search(text):
            return "doesn't say it takes corp-to-corp"
    if cfg.get("skip_security_clearance") and _CLEARANCE.search(_NO_CLEARANCE.sub(" ", text)):
        return "needs a security clearance"
    if cfg.get("skip_local_only") and _LOCAL_ONLY.search(text):
        return "local candidates only"
    return ""


def _location(row: dict) -> str:
    loc = row.get("jobLocation") or row.get("location") or ""
    if isinstance(loc, dict):
        loc = loc.get("displayName") or ", ".join(str(loc[k]) for k in ("city", "state", "country") if loc.get(k))
    return str(loc) or ("Remote" if row.get("isRemote") else "")


def search_rows(search_cfg: dict, dice_cfg: dict | None, client: DiceClient | None = None):
    """
    Yield one row per Dice listing, with the same column names jobspy uses. "description" is a
    function, so the full text is only downloaded for jobs that turn out to be new.
    """
    cfg = settings(search_cfg, dice_cfg)
    client = client or DiceClient()
    # The extra terms come last, so a job that both find counts as an ordinary one.
    for term, extra in [*((t, False) for t in cfg["search_terms"]), *((t, True) for t in (cfg.get("extra_search_terms") or []) if cfg.get("extra_searches", True))]:
        for location in cfg["locations"]:
            logger.info("Searching Dice for '%s' in '%s'", term, location)
            try:
                rows = client.search(
                    keyword=term, location=location, jobs_per_page=min(int(cfg["results_per_search"]), 100),
                    posted_date=posted_date(int(cfg["hours_old"])), sort="relevance",
                    workplace_types=cfg.get("workplace_types"), employment_types=cfg.get("employment_types"),
                    employer_types=cfg.get("employer_types"),
                    # Only ever narrow the search: false would ask for jobs WITHOUT these.
                    easy_apply=extra or cfg.get("easy_apply_only") or None,   # extra: only forms that need no browser agent
                    willing_to_sponsor=cfg.get("willing_to_sponsor_only") or None)
            except DiceError as exc:
                logger.warning("Dice search failed for '%s' / '%s': %s", term, location, exc)
                continue
            for row in rows:
                # Some employers' names arrive as "JPMorgan Chase &amp; Co."
                row = {**row, **{k: html.unescape(row.get(k) or "") for k in ("title", "companyName")}}
                guid = row.get("guid") or ""
                url = row.get("detailsPageUrl") or (f"https://www.dice.com/job-detail/{guid}" if guid else "")
                if not url or excluded(row, cfg) or (extra and any(
                        w.lower() in row["title"].lower() for w in cfg.get("extra_exclude_title_words") or [])):
                    continue
                yield {"title": row.get("title"), "company": row.get("companyName"), "location": _location(row),
                       "job_url": url.split("?")[0], "job_url_direct": None, "site": "dice",
                       "extra": extra, "date_posted": str(row.get("postedDate") or "")[:10],
                       "description": lambda g=guid, r=row: _describe(client, g, r, cfg)}
            time.sleep(SECONDS_BETWEEN_CALLS)


def _describe(client: DiceClient, guid: str, row: dict, cfg: dict) -> str:
    """Full description ("" skips the job), headed by the facts Dice keeps outside it (pay, job type, sponsorship)."""
    try:
        text = client.description(guid) if guid else ""
        time.sleep(SECONDS_BETWEEN_CALLS)
    except DiceError as exc:
        logger.warning("No Dice description for '%s': %s", row.get("title"), exc)
        return ""
    if not text:
        return ""
    if reason := reject_reason(row, text, cfg):
        logger.info("Skipping '%s' at %s: %s", row.get("title"), row.get("companyName"), reason)
        return ""
    facts = [("Employment type", row.get("employmentType")), ("Pay", row.get("salary")),
             ("Workplace", ", ".join(row.get("workplaceTypes") or [])),
             # Most employers leave this box unticked, so false says nothing about sponsorship.
             ("Willing to sponsor", "Yes" if row.get("willingToSponsor") else "")]
    return "\n".join(f"{k}: {v}" for k, v in facts if v) + "\n\n" + text


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    config = json.loads((Path(__file__).resolve().parent / "config.json").read_text(encoding="utf-8"))
    found = {r["job_url"]: r for r in search_rows(config["search"], config.get("dice"))}
    for r in found.values():
        print(f"{r['date_posted']}  {r['title']} | {r['company']} | {r['location']}\n            {r['job_url']}")
    print(f"\n{len(found)} jobs on Dice")
