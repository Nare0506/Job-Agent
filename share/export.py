#!/usr/bin/env python3
"""
export.py - Makes the view-only page from the live dashboard, every minute.

    python export.py <job-agent folder> <web folder>

It opens the agent's own dashboard inside this process (no server, no port), saves its page as
index.html, and saves what the page may show as data.json. So design changes and new charts reach
the shared page by themselves after a git pull. The page is static: there is nothing behind it that
could start, change or submit anything.

What may leave the server is an allow-list, in PUBLIC below: one function per dashboard address that
picks the fields to show. Left out on purpose: match reasons and notes (they quote your resume), PDFs,
email addresses and drafts, saved answers, run output and error texts, and links that aren't public
job postings. A new dashboard section stays hidden until it is added to SECTIONS and PUBLIC, or to
HIDDEN; tests/test_share.py fails until one of the two is done.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import runpy
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = 3   # the installed copy hands over to share/export.py in the job-agent folder when that is as new

SITE_KEYS = ("linkedin", "indeed", "dice", "monster", "ziprecruiter", "glassdoor", "google")
# Pages anyone can open. Other addresses can carry application ids or sign-in tokens.
POSTING_PATHS = {"linkedin": "/jobs/view/", "dice": "/job-detail/", "ziprecruiter": "/c/", "monster": "/job-openings/",
                 "glassdoor": "/job-listing/"}
SYNC_RESULTS = {"applied_jobs", "no_applications", "login_required", "captcha_or_blocked", "other_page", "error"}
RUN_FIELDS = ("Started", "Label", "Submitted", "Needs You", "New Jobs", "Duplicates Skipped", "Submitted Jobs")


# --------------------------------------------------------------------------------------
# What may be shown
# --------------------------------------------------------------------------------------
def posting_link(url: str) -> str:
    """The public job posting, without tracking, or "" when the address is anything else."""
    try:
        parsed = urlparse(str(url or "").strip())
        host = (parsed.hostname or "").lower()
    except ValueError:
        return ""
    key = next((k for k in SITE_KEYS if host == f"{k}.com" or host.endswith(f".{k}.com")), "")
    if not key or parsed.scheme not in {"http", "https"}:
        return ""
    if key == "indeed":
        job = parse_qs(parsed.query).get("jk", [""])[0]
        return f"https://{host}/viewjob?jk={job}" if re.fullmatch(r"[0-9a-f]{8,32}", job) else ""
    path = POSTING_PATHS.get(key)
    return f"https://{host}{parsed.path}" if path and parsed.path.startswith(path) else ""


def _text(value, limit: int = 200) -> str:
    return "" if value is None else str(value)[:limit]


def _code(value) -> str:
    """A status code. Anything else could be a sentence with private details in it."""
    return value if re.fullmatch(r"[A-Z_]{1,40}", str(value or "")) else "OTHER"


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _site(value) -> str:
    return value if value in SITE_KEYS else ""


def jobs(rows: list) -> list:
    return [{
        "id": _number(r.get("id")), "date": _text(r.get("date"), 16), "company": _text(r.get("company")), "title": _text(r.get("title")),
        "url": posting_link(r.get("url")), "score": _number(r.get("score")), "status": _code(r.get("status")),
        "site": _site(r.get("site")), "site_name": _text(r.get("site_name"), 40), "apply_where": _text(r.get("apply_where"), 80),
        "needs_login": None if r.get("needs_login") is None else False, "site_hint": "", "reason": "", "notes": "",
        "resume_pdf": "yes" if r.get("resume_pdf") else "", "cover_pdf": "",   # only whether there is one; the links are hidden
    } for r in rows]


def runs(data: dict) -> dict:
    latest = []
    for row in data.get("runs", []):
        result = re.match(r"ok|stopped|interrupted", _text(row.get("Result")))   # the rest can be an error text
        latest.append({**{k: _text(row.get(k), 2000) for k in RUN_FIELDS}, "Result": result[0] if result else ""})
    return {"submitted_today": _number(data.get("submitted_today")) or 0, "runs": latest}


def portal_apps(data: dict) -> dict:
    return {
        "apps": [{"id": _number(a.get("id")), "portal": _site(a.get("portal")), "company": _text(a.get("company")), "title": _text(a.get("title")),
                  "location": _text(a.get("location"), 80), "date": _text(a.get("date"), 30), "status": _text(a.get("status"), 60),
                  "url": posting_link(a.get("url")), "synced": _text(a.get("synced"), 16)} for a in data.get("apps", [])],
        "state": {k: {"result": v.get("result") if v.get("result") in SYNC_RESULTS else "other_page", "last_sync": _text(v.get("last_sync"), 16)}
                  for k, v in data.get("state", {}).items() if k in SITE_KEYS and isinstance(v, dict)},
        "portals": {k: _text(v, 40) for k, v in data.get("portals", {}).items() if k in SITE_KEYS},
    }


def alert_jobs(data: dict) -> dict:
    return {
        "on": data.get("on") is True, "mailbox": "", "error": "", "answers": [], "busy": False, "checked": "",
        "time": _text(data.get("time"), 5), "zone": _text(data.get("zone"), 40), "per_day": _number(data.get("per_day")),
        "sites": [{"key": _site(s.get("key")), "name": _text(s.get("name"), 40), "last": _text(s.get("last"), 16),
                   "recent": True, "setup": ""} for s in data.get("sites", []) if s.get("recent") is True],
        "items": [{"id": _text(i.get("id"), 40), "title": _text(i.get("title")), "company": _text(i.get("company")),
                   "location": _text(i.get("location"), 80), "pay": _text(i.get("pay"), 80), "url": posting_link(i.get("url")),
                   "site": _site(i.get("site")), "site_name": _text(i.get("site_name"), 40), "score": _number(i.get("score")),
                   "status": _code(i.get("status")), "found": _text(i.get("found"), 16), "applied": _text(i.get("applied"), 16),
                   "exact_link": True, "wanted": False, "short": False, "resume_pdf": "", "cover_pdf": "", "dice_url": "",
                   "reasoning": "", "note": "", "text": ""} for i in data.get("items", [])],
    }


def recruiter_mails(data: dict) -> dict:
    """Which roles were answered and how far each one is. Never who the recruiter is, the email or the posting."""
    def status(value):
        return "Draft ready" if value == "READY" else _code(value)   # another name, so the page lists it instead of opening the draft
    return {
        "auto": False, "details": {}, "detail_names": {}, "sender": "", "busy": False, "sent_last_day": 0, "daily_cap": 0, "retry_after": "",
        "items": [{"id": _text(i.get("id"), 40), "title": _text(i.get("title")) or "Job posting", "email": _text(i.get("company")),
                   "company": "", "location": "", "score": _number(i.get("score")), "status": status(i.get("status")),
                   "sent": _text(i.get("sent"), 16), "added": _text(i.get("added"), 16), "sent_by": "", "checks": [], "note": "",
                   "text": "", "subject": "", "body": "", "resume_pdf": ""} for i in data.get("items", [])],
    }


# Dashboard address -> what of its answer may be shown.
PUBLIC = {"/api/jobs": jobs, "/api/runs": runs, "/api/portal-apps": portal_apps, "/api/alerts": alert_jobs, "/api/recruiters": recruiter_mails}
# Dashboard addresses that are never read: the output of a run, and the files.
PRIVATE = {"/api/run", "/pdf/", "/"}

# Dashboard section -> the address it needs, and its description for a visitor.
SECTIONS = {
    "alerts": ("/api/alerts", "The best new jobs from LinkedIn, Indeed, Monster and ZipRecruiter alert emails."),
    "recruiters": ("/api/recruiters", "Job postings that are answered by email, and how far each one is."),
    "sites-card": ("/api/portal-apps", "Applications sent on LinkedIn, Indeed, Dice, Monster and ZipRecruiter."),
    "daily": ("/api/runs", "Unattended runs. Each one applies only to jobs no earlier run has seen."),
    "jobs": ("/api/jobs", "Every job the agent has found, with its match score and where it stands."),
}
HIDDEN = {"run"}   # sections that are only for you

# Hidden unless listed: every button and field that isn't a filter, and every part of the page that isn't known.
STYLE = """
main > :not(#overview, #stats, .section-title, .insights%(sections)s),
main :is(button, textarea, form):not(#themeSwitch button), .tools button:not(#refresh),
main input:not(#search, #minScore, #paSearch), main select:not(#statusFilter, #paPortal, #paStatus), main label:not(:has(#minScore)),
#alerts :is(#alTools, #alIntro, #alState, #alError, #alCopy, .do), .al-sites a,
#recruiters :is(details, #rcState, #rcDrafts, td.reason, th:nth-child(n+6), td:nth-child(n+6)),
#jobs :is(th[data-k=reason], th[data-k=reason] + th, td.reason, td.files) { display: none !important; }
main > .card { grid-column: 1 / -1 !important; }
a[href=""] { pointer-events: none; color: inherit !important; }
"""

# Runs before the dashboard's own script, which then works unchanged: its reads are answered from data.json, all else is refused.
SCRIPT = """
(() => {
  const real = window.fetch.bind(window);
  let data = null, page = "";
  const load = () => data = real("data.json", { cache: "no-store" }).then(r => { if (!r.ok) throw new Error(r.status); return r.json(); });
  const answer = (body, status) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
  window.fetch = async (url, options = {}) => {
    const path = new URL(url, location.href).pathname;
    if ((options.method || "GET") !== "GET") return answer({ error: "This page is view only." }, 403);
    if (path === "/api/run") return answer({ exists: false, running: false, output: "", offset: 0, prompt: null }, 200);
    const d = await (data || load());
    return path in d.api ? answer(d.api[path], 200) : answer({ error: "Not shown here." }, 404);
  };
  window.alert = () => {}; window.confirm = () => false;
  const refresh = async () => {
    try {
      const d = await load();
      if (page && d.page !== page) return location.reload();   // the dashboard itself changed
      page = d.page;
      const hero = document.getElementById("heroLine");
      if (hero) hero.textContent = "Finds jobs, scores how well each one fits, tailors the resume and cover letter, and applies. Updated "
        + new Date(d.updated * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) + ".";
      return true;
    } catch (e) { data = null; }
  };
  document.addEventListener("DOMContentLoaded", refresh);
  setInterval(async () => { if (!document.hidden && await refresh()) document.getElementById("refresh")?.click(); }, 60000);
  document.addEventListener("visibilitychange", async () => { if (!document.hidden && await refresh()) document.getElementById("refresh")?.click(); });
  document.addEventListener("click", e => { if (e.isTrusted && e.target.closest("#refresh")) data = null; }, true);
})();
"""

# Runs just before the dashboard's script: the menu and the texts for a visitor.
SCRIPT_BODY = """
(() => {
  const shown = %(texts)s;
  document.querySelectorAll("#nav a").forEach(a => { const id = a.getAttribute("href").slice(1); if (!(id in shown) && !["overview", "insights"].includes(id)) a.remove(); });
  for (const [id, text] of Object.entries(shown)) { const p = document.querySelector(`#${id} .card-head p`); if (p) p.textContent = text; }
  const box = document.querySelector(".safety");
  if (box) { const b = document.createElement("b"); b.textContent = "👁️ View only"; box.replaceChildren(b, "You can look at everything here. Nothing on this page can start, change or submit anything."); }
})();
"""


# --------------------------------------------------------------------------------------
# Making the page
# --------------------------------------------------------------------------------------
def read_api(client) -> dict:
    """The allowed part of every public address. One that fails is left out, and its section is hidden."""
    api = {}
    for path, pick in PUBLIC.items():
        try:
            answer = client.get(path)
            if answer.status_code == 200:
                api[path] = pick(answer.get_json())
        except Exception as exc:   # only the type: the message could quote a private file
            print(f"{path} left out ({type(exc).__name__})", file=sys.stderr)
    return api


def make_page(html: str, api: dict) -> str:
    """The dashboard's page, with only the known sections that have data, and with nothing that acts."""
    shown = {name: text for name, (path, text) in SECTIONS.items() if path in api}
    style = STYLE % {"sections": "".join(f", #{name}" for name in shown)}
    html = re.sub(r'^let TOKEN = .*$', 'let TOKEN = "";', html, flags=re.M)
    head = f'<meta name="robots" content="noindex, nofollow">\n<script>{SCRIPT}</script>\n'
    html, a = re.subn(r"<head>", lambda m: f"<head>\n{head}", html, count=1)
    html, b = re.subn(r"</head>", lambda m: f"<style>{style}</style>\n</head>", html, count=1)
    texts = json.dumps(shown, ensure_ascii=False).replace("<", "\\u003c")
    html, c = re.subn(r"</main>\s*</div>", lambda m: f"{m[0]}\n<script>{SCRIPT_BODY % {'texts': texts}}</script>", html, count=1)
    if not (a and b and c):
        raise SystemExit("The dashboard's page has a new structure, so the shared page was left as it is.")
    return html


def private_values(agent_dir: Path) -> list[str]:
    """Your contact details and the secrets in .env. A second check: the allow-list shouldn't let any of them through."""
    values = []
    try:
        personal = json.loads((agent_dir / "candidate_profile.json").read_text(encoding="utf-8")).get("personal", {})
        values += [personal.get(k) for k in ("full_name", "email", "phone", "linkedin_url", "github_url", "portfolio_url")]
    except (OSError, ValueError, AttributeError):
        pass
    try:
        lines = (agent_dir / ".env").read_text(encoding="utf-8").splitlines()
        values += [v.strip().strip("'\"") for k, _, v in (line.partition("=") for line in lines) if not k.strip().startswith("#") and not k.strip().endswith("_HOST")]
    except OSError:
        pass
    return sorted({v for v in values if isinstance(v, str) and len(v) >= 6}, key=len, reverse=True)


def scrub(text: str, values: list[str]) -> str:
    for value in values:
        text = re.sub(re.escape(json.dumps(value, ensure_ascii=False)[1:-1]), "•••", text, flags=re.I)
    return text


def write(target: Path, content: bytes) -> None:
    if target.exists() and target.read_bytes() == content:
        return
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_bytes(content)
    tmp.chmod(0o644)
    os.replace(tmp, target)


def export(agent_dir: Path, web: Path) -> dict:
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(agent_dir))
    import dashboard

    client = dashboard.app.test_client()
    api, answer, private = read_api(client), client.get("/"), private_values(agent_dir)
    if answer.status_code != 200 or "/api/jobs" not in api:
        raise SystemExit("The dashboard could not be read, so the shared page was left as it is.")
    html = scrub(make_page(answer.get_data(as_text=True), api), private)
    (web / "static").mkdir(mode=0o755, exist_ok=True)
    for name in set(re.findall(r"/static/([\w-][\w.-]*)", html)):
        if (agent_dir / "static" / name).is_file():
            write(web / "static" / name, (agent_dir / "static" / name).read_bytes())
    data = {"updated": int(time.time()), "page": hashlib.sha256(html.encode()).hexdigest()[:16], "api": api}
    write(web / "index.html", html.encode())
    write(web / "data.json", scrub(json.dumps(data, ensure_ascii=False), private).encode())
    return api


def newer_copy(agent_dir: Path) -> Path | None:
    """share/export.py in the job-agent folder, once a git pull has brought one that is at least as new as this."""
    path = agent_dir / "share" / "export.py"
    try:
        found = re.search(r"^VERSION = (\d+)", path.read_text(encoding="utf-8"), re.M)
    except OSError:
        return None
    return path if found and int(found[1]) >= VERSION and path.resolve() != Path(__file__).resolve() else None


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: export.py <job-agent folder> <web folder>")
    if copy := newer_copy(Path(sys.argv[1])):
        runpy.run_path(str(copy), run_name="__main__")
    else:
        made = export(Path(sys.argv[1]).resolve(), Path(sys.argv[2]))
        print(f"{len(made['/api/jobs'])} jobs, sections: {', '.join(n for n, (p, _) in SECTIONS.items() if p in made)}")
