"""
dashboard.py - A small local web dashboard for the job agent.

    python dashboard.py            # then open http://127.0.0.1:8765
    python dashboard.py --port 9000

What it does
------------
* Lists every job in applications_log.csv with its score, reason and status, with filters and sorting.
* Opens the tailored resume / cover letter PDFs from output/.
* Starts `main.py` runs (dry run, max apps, skip per-job prompt) and streams the live output.
* Shows the applications you've submitted on LinkedIn, Indeed, Dice, Monster and ZipRecruiter
  (portal_applications.csv), with buttons to log in to those sites and to sync (portals.py).
* Relays the agent's prompts to you. The Submit approval gate is NOT bypassed: when the agent
  is ready to submit, the run stops and waits, and the dashboard shows a "Ready to submit"
  panel. Nothing is submitted until you click "Submit" (which types `y` for you, exactly
  like answering in the terminal). Every other answer aborts.

Security
--------
* Binds to 127.0.0.1 only, so nothing outside your Mac can reach it.
* Every action that changes something needs a random per-launch token that only the dashboard
  page knows, and the Host header must be localhost, so other websites open in your browser
  cannot start runs or answer prompts.
"""

from __future__ import annotations

import argparse
import atexit
import csv
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import alerts
import recruiters
import sites
from flask import Flask, abort, jsonify, render_template, request, send_from_directory

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
LOG_PATH = BASE_DIR / "applications_log.csv"
HOST = "127.0.0.1"

TOKEN = secrets.token_urlsafe(32)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# Markers printed by main.py / applier.py when they block on input().
PROMPT_MARKERS = [
    ("submit", "READY TO SUBMIT"),
    ("ask", "THE BROWSER AGENT NEEDS YOU"),
    ("apply", "Open browser and apply?"),
    ("login", "LOG IN TO YOUR JOB SITES"),
]
PORTAL_APPS_PATH = BASE_DIR / "portal_applications.csv"
PORTAL_STATE_PATH = BASE_DIR / "portal_sync_state.json"
PORTAL_NAMES = {"linkedin": "LinkedIn", "indeed": "Indeed", "dice": "Dice", "monster": "Monster", "ziprecruiter": "ZipRecruiter"}

app = Flask(__name__, template_folder=str(BASE_DIR / "templates"))


# --------------------------------------------------------------------------------------
# Request guards
# --------------------------------------------------------------------------------------
@app.before_request
def check_host() -> None:
    """Refuse requests whose Host isn't localhost (blocks DNS-rebinding attacks)."""
    host = (request.host or "").rsplit(":", 1)[0].strip("[]")
    if host not in {"127.0.0.1", "localhost"}:
        abort(403)


def require_token() -> None:
    if not secrets.compare_digest(request.headers.get("X-Dashboard-Token", ""), TOKEN):
        abort(403)


# --------------------------------------------------------------------------------------
# Jobs (applications_log.csv)
# --------------------------------------------------------------------------------------
def _safe_filename(*parts: str) -> str:
    # Same rule as tailor.safe_filename (kept here so the dashboard needs no API libraries).
    return re.sub(r"[^A-Za-z0-9]+", "_", "_".join(parts)).strip("_")[:80]


def _last_name() -> str:
    try:
        profile = json.loads((BASE_DIR / "candidate_profile.json").read_text(encoding="utf-8"))
        return profile.get("personal", {}).get("last_name", "")
    except Exception:
        return ""


def _existing_pdf(name: str) -> str:
    return name if name and (OUTPUT_DIR / name).is_file() else ""


def _cover_for(resume: str) -> str:
    """Older rows: X_Resume.pdf -> X_CoverLetter.pdf. Newer rows: the other PDF in the job's folder."""
    if "/" in resume:
        folder = (OUTPUT_DIR / resume).parent
        if folder.is_dir():
            others = sorted(p for p in folder.glob("*.pdf") if p.name != Path(resume).name)
            if others:
                return others[0].relative_to(OUTPUT_DIR).as_posix()
        return ""
    return resume[: -len("_Resume.pdf")] + "_CoverLetter.pdf" if resume.endswith("_Resume.pdf") else ""


def load_jobs() -> list[dict]:
    if not LOG_PATH.exists():
        return []
    last_name = _last_name()
    jobs = []
    with LOG_PATH.open(newline="", encoding="utf-8") as f:
        for i, row in enumerate(csv.DictReader(f)):
            status = (row.get("Status") or "").strip()
            notes = row.get("Notes") or ""
            pdf, reason, rest = sites.split_notes(notes)
            if status == "SKIPPED_LOW_SCORE" and not reason:
                reason, rest = rest, ""  # low-score rows store only the reasoning

            resume = pdf
            if not resume and last_name:
                resume = f"{_safe_filename(last_name, row.get('Company', ''), row.get('Title', ''))}_Resume.pdf"
            cover = _cover_for(resume)

            score_raw = (row.get("Match Score") or "").strip()
            try:
                score = int(float(score_raw))
            except ValueError:
                score = None

            url = (row.get("URL") or "").strip()
            where = sites.describe(url, (row.get("Apply URL") or "").strip() or None, row.get("Site") or "")
            jobs.append({
                "id": i,
                "date": row.get("Date", ""),
                "company": row.get("Company", ""),
                "title": row.get("Title", ""),
                "url": url if url.startswith(("http://", "https://")) else "",
                "score": score,
                "status": status,
                "reason": reason,
                "notes": rest,
                "resume_pdf": _existing_pdf(resume),
                "cover_pdf": _existing_pdf(cover),
                "site": where["site"],
                "site_name": where["site_name"],
                "apply_where": where["apply_where"],
                "needs_login": where["needs_login"],
                "site_hint": where["hint"],
            })
    # A job can be logged more than once (an ERROR row, then a retry). Show only its latest row.
    latest: dict[str, dict] = {}
    for job in jobs:
        key = job["url"].lower() or f"row-{job['id']}"
        latest.pop(key, None)
        latest[key] = job
    return list(latest.values())


# --------------------------------------------------------------------------------------
# Applications on job sites (portal_applications.csv, written by portals.py sync)
# --------------------------------------------------------------------------------------
def load_portal_apps() -> list[dict]:
    """What the sync read on the sites, plus what the agent itself submitted there and the sync has not seen."""
    apps = _synced_apps()
    for a in apps:
        if a["portal"] == "dice" and a["status"] == "Applied":
            a["status"] = "Confirmed on Dice"
    key = lambda portal, company, title: (portal, job_identity(company, title))
    known = {key(a["portal"], a["company"], a["title"]) for a in apps} | {a["url"].lower() for a in apps if a["url"]}
    for job in load_jobs():
        if job["status"] != "SUBMITTED" or job["site"] not in PORTAL_NAMES or job["apply_where"] != job["site_name"]:
            continue   # sent on the employer's own site, so it isn't in your account on the job site
        if key(job["site"], job["company"], job["title"]) in known or (job["url"] and job["url"].lower() in known):
            continue
        apps.append({"id": len(apps), "portal": job["site"], "company": job["company"], "title": job["title"], "location": "",
                     "date": job["date"][:10],
                     "status": "Applied by you" if job["notes"].startswith("You applied yourself") else "Sent, not seen on Dice yet" if job["site"] == "dice" else "Sent by JobAstra", "url": job["url"], "synced": ""})
    return apps


def job_identity(company: str, title: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", f"{company}|{title}".lower()).split())


def _synced_apps() -> list[dict]:
    if not PORTAL_APPS_PATH.exists():
        return []
    apps = []
    with PORTAL_APPS_PATH.open(newline="", encoding="utf-8") as f:
        for i, row in enumerate(csv.DictReader(f)):
            url = (row.get("URL") or "").strip()
            apps.append({
                "id": i,
                "portal": row.get("Portal", ""),
                "company": row.get("Company", ""),
                "title": row.get("Title", ""),
                "location": row.get("Location", ""),
                "date": row.get("Date Applied", ""),
                "status": row.get("Status", ""),
                "url": url if url.startswith(("http://", "https://")) else "",
                "synced": row.get("Last Synced", ""),
            })
    return apps


def load_portal_state() -> dict:
    try:
        return json.loads(PORTAL_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


# --------------------------------------------------------------------------------------
# Runs (main.py / portals.py as a subprocess)
# --------------------------------------------------------------------------------------
class Run:
    def __init__(self, cmd: list[str]):
        self.cmd = cmd
        self.output = ""
        self.input_offset = 0  # output length when we last sent an answer
        self.started = time.time()
        self.lock = threading.Lock()
        env = dict(os.environ, PYTHONUNBUFFERED="1", NO_COLOR="1", FORCE_COLOR="0")
        self.proc = subprocess.Popen(
            cmd, cwd=BASE_DIR, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        fd = self.proc.stdout.fileno()
        while True:
            # Read raw chunks, not lines: input() prompts don't end with a newline.
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            text = ANSI_RE.sub("", chunk.decode("utf-8", errors="replace")).replace("\r\n", "\n")
            with self.lock:
                self.output += text
        self.proc.wait()

    @property
    def running(self) -> bool:
        return self.proc.poll() is None

    def pending_prompt(self) -> str | None:
        """Which prompt (if any) the agent printed since our last answer."""
        if not self.running:
            return None
        with self.lock:
            tail = self.output[self.input_offset:]
        best, best_pos = None, -1
        for kind, marker in PROMPT_MARKERS:
            pos = tail.rfind(marker)
            if pos > best_pos:
                best, best_pos = kind, pos
        return best

    def send(self, text: str) -> None:
        if not self.running:
            raise RuntimeError("The run has finished.")
        line = text.replace("\r", " ").replace("\n", " ")
        self.proc.stdin.write((line + "\n").encode("utf-8"))
        self.proc.stdin.flush()
        with self.lock:
            self.output += f"{line}\n"  # echo, like a terminal would
            self.input_offset = len(self.output)

    def stop(self) -> None:
        if not self.running:
            return
        if getattr(self, "_interrupted", False):
            self.proc.kill()
        else:
            self._interrupted = True
            self.proc.send_signal(signal.SIGINT)


current_run: Run | None = None
run_lock = threading.Lock()


@atexit.register
def _cleanup() -> None:
    if current_run and current_run.running:
        current_run.proc.terminate()


# --------------------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------------------
def agent_name() -> str:
    """The name shown in the dashboard. Change "agent_name" in config.json to rename it."""
    try:
        name = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8")).get("agent_name", "")
    except Exception:
        name = ""
    return str(name).strip() or "JobAstra"


def min_match_score() -> int:
    """The score a job needs before the agent applies (config.json "tailoring.min_match_score")."""
    try:
        config = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
        return int(config.get("tailoring", {}).get("min_match_score", 7))
    except Exception:
        return 7


@app.get("/")
def index():
    return render_template("dashboard.html", token=TOKEN, name=agent_name(), min_score=min_match_score())


@app.get("/api/jobs")
def api_jobs():
    return jsonify(load_jobs())


RUNS_PATH = BASE_DIR / "runs_log.csv"


@app.get("/api/runs")
def api_runs():
    """Submitted-today count (from applications_log.csv) and the latest runs (runs_log.csv)."""
    today = time.strftime("%Y-%m-%d")
    submitted_today = 0
    if LOG_PATH.exists():
        with LOG_PATH.open(newline="", encoding="utf-8") as f:
            submitted_today = sum(1 for r in csv.DictReader(f)
                                  if (r.get("Date") or "").startswith(today)
                                  and (r.get("Status") or "").upper() in {"SUBMITTED", "APPROVED_UNCONFIRMED"})
    runs = []
    if RUNS_PATH.exists():
        with RUNS_PATH.open(newline="", encoding="utf-8") as f:
            runs = list(csv.DictReader(f))[-15:][::-1]
    return jsonify({"submitted_today": submitted_today, "runs": runs})


@app.get("/api/portal-apps")
def api_portal_apps():
    return jsonify({"apps": load_portal_apps(), "state": load_portal_state(), "portals": PORTAL_NAMES})


def _start_run(cmd: list[str]):
    global current_run
    with run_lock:
        if current_run and current_run.running:
            return jsonify({"error": "A run is already in progress. Wait for it to finish or stop it."}), 409
        current_run = Run(cmd)
    return jsonify({"ok": True})


@app.post("/api/portals/<action>")
def api_portals(action: str):
    """Start `portals.py login` or `portals.py sync` (optionally for one site)."""
    require_token()
    if action not in {"login", "sync"}:
        abort(404)
    cmd = [sys.executable, "-u", str(BASE_DIR / "portals.py"), action]
    portal = str((request.get_json(silent=True) or {}).get("portal") or "")
    if portal:
        if portal not in PORTAL_NAMES:
            return jsonify({"error": "Unknown job site."}), 400
        cmd += ["--portal", portal]
    return _start_run(cmd)


@app.get("/pdf/<path:name>")
def pdf(name: str):
    if not name.lower().endswith(".pdf"):
        abort(404)
    return send_from_directory(OUTPUT_DIR, name, mimetype="application/pdf")


@app.get("/api/run")
def api_run_status():
    since = request.args.get("since", default=0, type=int)
    run = current_run
    if run is None:
        return jsonify({"exists": False, "running": False, "output": "", "offset": 0, "prompt": None})
    with run.lock:
        out = run.output
    since = since if 0 <= since <= len(out) else 0
    return jsonify({
        "exists": True,
        "running": run.running,
        "exit_code": run.proc.returncode,
        "command": " ".join(Path(c).name if i == 0 else c for i, c in enumerate(run.cmd)),
        "output": out[since:],
        "offset": len(out),
        "reset": since == 0,
        "prompt": run.pending_prompt(),
    })


@app.post("/api/run")
def api_run_start():
    require_token()
    body = request.get_json(silent=True) or {}
    cmd = [sys.executable, "-u", str(BASE_DIR / "main.py")]
    if body.get("finish"):   # the jobs that needed you, with you at the browser window
        return _start_run(cmd + ["--finish"])
    if body.get("dry_run"):
        cmd.append("--dry-run")
    try:
        max_apps = int(body.get("max_apps") or 0)
        hours_old = int(body.get("hours_old") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Max apps and Hours old must be whole numbers."}), 400
    if max_apps > 0:
        cmd += ["--max-apps", str(max_apps)]
    if hours_old > 0:
        cmd += ["--hours-old", str(hours_old)]
    if body.get("auto") and not body.get("dry_run"):
        cmd += ["--auto", "--label", "dashboard"]
    if body.get("yes"):
        cmd.append("--yes")  # skips only the per-job prompt; the Submit gate always stays on
    if body.get("verbose"):
        cmd.append("--verbose")
    return _start_run(cmd)


@app.post("/api/run/input")
def api_run_input():
    require_token()
    if current_run is None:
        return jsonify({"error": "No run in progress."}), 409
    text = str((request.get_json(silent=True) or {}).get("text", ""))
    try:
        current_run.send(text)
    except (RuntimeError, BrokenPipeError) as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True})


@app.post("/api/run/stop")
def api_run_stop():
    require_token()
    if current_run:
        current_run.stop()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------------------
# Email recruiters (recruiters.py)
# --------------------------------------------------------------------------------------
workers: dict[str, subprocess.Popen] = {}


def _start_work(name: str, *flags: str) -> None:
    """Read, score and write in a process of its own: the AI can take minutes. It exits at once if one is already busy,
    and that one also picks up what was just pasted."""
    logs = BASE_DIR / "logs"
    logs.mkdir(exist_ok=True)
    with (logs / f"{name}.log").open("a", encoding="utf-8") as log:
        proc = subprocess.Popen([sys.executable, "-u", str(BASE_DIR / f"{name}.py"), "work", *flags], cwd=BASE_DIR,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    if not _busy(name):   # else this one exits at once, and the first is the one to watch
        workers[name] = proc


def _busy(name: str) -> bool:
    return name in workers and workers[name].poll() is None


@app.get("/api/recruiters")
def api_recruiters():
    try:
        data = recruiters.load()
    except (OSError, ValueError):
        return jsonify({"error": "recruiters.json could not be read, so nothing is sent."}), 500
    account = recruiters.smtp()
    for item in data["items"]:
        item["resume_pdf"] = _existing_pdf(item.get("resume_pdf", ""))
    return jsonify({**data, "sender": account["user"] if account else "", "detail_names": recruiters.DETAILS,
                    "sent_last_day": recruiters.sent_last_day(data), "daily_cap": int(recruiters.settings()["daily_cap"]),
                    "busy": _busy("recruiters")})


@app.post("/api/recruiters/<action>")
def api_recruiters_action(action: str):
    require_token()
    body = request.get_json(silent=True) or {}
    text = lambda key: str(body.get(key) or "")
    try:
        if action == "paste":
            recruiters.add_paste(text("text"))
        elif action == "send":
            recruiters.edit(text("id"), text("subject"), text("body"))
            recruiters.send(text("id"))
        elif action == "dismiss":
            recruiters.dismiss(text("id"))
        elif action == "prepare":
            recruiters.prepare_anyway(text("id"))
        elif action == "details":
            recruiters.save_details(body)
        elif action == "auto":
            recruiters.set_auto(body.get("on") is True)
        elif action != "retry":
            abort(404)
    except (OSError, ValueError) as exc:
        if isinstance(exc, recruiters.StaleDraft):
            _start_work("recruiters")
        return jsonify({"error": str(exc)}), 409
    if action in {"paste", "prepare", "retry"} or (action == "auto" and body.get("on") is True):
        _start_work("recruiters")
    return jsonify({"ok": True})


# --------------------------------------------------------------------------------------
# Today's job list, from job alert emails (alerts.py)
# --------------------------------------------------------------------------------------
@app.get("/api/alerts")
def api_alerts():
    try:
        data = alerts.view()
    except (OSError, ValueError):
        return jsonify({"error": "alerts.json could not be read, so there is no job list."}), 500
    for item in data["items"]:
        for key in ("resume_pdf", "cover_pdf"):
            item[key] = _existing_pdf(item.get(key) or "")
    return jsonify({**data, "busy": _busy("alerts")})


@app.post("/api/alerts/<action>")
def api_alerts_action(action: str):
    require_token()
    body = request.get_json(silent=True) or {}
    item_id = str(body.get("id") or "")
    try:
        if action == "on":
            alerts.set_on(body.get("on") is True)
        elif action == "resume":
            alerts.want_resume(item_id, str(body.get("text") or ""))
        elif action == "applied":
            alerts.mark_applied(item_id)
        elif action == "dismiss":
            alerts.dismiss(item_id)
        elif action == "undo":
            alerts.undo(item_id)
        elif action != "check":
            abort(404)
    except (OSError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 409
    if action == "check" or (action == "on" and body.get("on") is True):
        _start_work("alerts", "--now")
    elif action == "resume":
        _start_work("alerts")
    return jsonify({"ok": True})


@app.post("/api/open-output")
def api_open_output():
    require_token()
    OUTPUT_DIR.mkdir(exist_ok=True)
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(OUTPUT_DIR)])
    elif sys.platform.startswith("win"):
        os.startfile(OUTPUT_DIR)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(OUTPUT_DIR)])
    return jsonify({"ok": True})


def main() -> None:
    parser = argparse.ArgumentParser(description="Local dashboard for the job agent")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="Don't open the dashboard in your browser")
    args = parser.parse_args()

    url = f"http://{HOST}:{args.port}"
    print(f"{agent_name()} dashboard: {url}  (Ctrl+C to quit)")
    if not args.no_browser:
        import webbrowser
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    # threaded=True so the live output keeps polling while a request waits.
    app.run(host=HOST, port=args.port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
