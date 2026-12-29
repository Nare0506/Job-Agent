"""
scheduler.py - Run the agent by itself every day (default 04:00 and 10:00 US Eastern time).

    python scheduler.py install     # set it up on this Mac (a launchd agent, no sudo)
    python scheduler.py status      # is it installed, when are the next runs, how did the last ones go
    python scheduler.py run-now     # start an unattended run right now (same as a scheduled one)
    python scheduler.py uninstall   # stop the daily runs

How it works
------------
launchd wakes `scheduler.py tick` every 15 minutes. tick looks at the clock in the schedule's
time zone (config.json "schedule"), and starts `main.py --auto` once for each time slot of the
day. If the Mac was asleep at 04:00 and wakes at 06:30, the 04:00 run starts then (up to
"catch_up_hours" late); a slot never runs twice. Each run only handles jobs that no earlier run
handled (see scraper.py), so the 10:00 run applies only to jobs that weren't there at 04:00.

The Mac must be on, logged in to your user account and awake (or able to wake) at those times.
`python scheduler.py install` prints a `pmset` command that wakes the Mac a few minutes before
the first run.

config.json:
    "schedule": {"timezone": "America/New_York", "times": ["04:00", "10:00"],
                 "catch_up_hours": 4, "max_applications_per_run": 10}
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import plistlib
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent
STATE_PATH = BASE_DIR / "schedule_state.json"
LOCK_PATH = BASE_DIR / "schedule.lock"
LOG_DIR = BASE_DIR / "logs"
LABEL = "com.jobhunter.daily"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def schedule_config() -> dict:
    try:
        cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8")).get("schedule", {}) or {}
    except Exception:
        cfg = {}
    return {
        "timezone": cfg.get("timezone") or "America/New_York",
        "times": sorted(cfg.get("times") or ["04:00", "10:00"]),
        "catch_up_hours": float(cfg.get("catch_up_hours", 4)),
        # "apply": find, tailor and apply (main.py --auto --email). "tailor_only": find jobs and
        # tailor resumes, then email them to you, never applying (main.py --tailor-only --email).
        "mode": "tailor_only" if str(cfg.get("mode", "")).lower().replace("-", "_") == "tailor_only" else "apply",
    }


def main_args(label: str) -> list[str]:
    mode = schedule_config()["mode"]
    flags = ["--tailor-only", "--email"] if mode == "tailor_only" else ["--auto", "--email"]
    return [*flags, "--label", label]


def _load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    # Keep the last 60 slots only.
    keep = dict(sorted(state.items())[-60:])
    STATE_PATH.write_text(json.dumps(keep, indent=2), encoding="utf-8")


def _slots_on(day: datetime, cfg: dict) -> list[datetime]:
    tz = ZoneInfo(cfg["timezone"])
    out = []
    for t in cfg["times"]:
        h, m = (int(x) for x in t.split(":"))
        out.append(datetime(day.year, day.month, day.day, h, m, tzinfo=tz))
    return out


def due_slot(now: datetime, cfg: dict, state: dict) -> datetime | None:
    """The latest slot that has started, isn't too old, and hasn't run yet."""
    for slot in reversed(_slots_on(now, cfg)):
        if slot <= now:
            if now - slot > timedelta(hours=cfg["catch_up_hours"]):
                return None
            return slot if _may_run(state.get(_key(slot))) else None
    return None


MAX_ATTEMPTS = 2
SILENT_MINUTES = 30     # a run that writes nothing to its log for this long hangs
MAX_RUN_HOURS = 5.75    # the next run is 6 hours later
CHECK_SECONDS = 15


def _may_run(entry: dict | None) -> bool:
    """A slot runs once. If its run was cut off (out of memory, a server restart), it may run once more;
    run_slot's lock makes sure it isn't simply still going."""
    if entry is None:
        return True
    status = str(entry.get("status", ""))   # "exit -9": main.py was killed
    return (status in {"running", "hung"} or status.startswith("exit -")) and entry.get("attempts", 1) < MAX_ATTEMPTS


def unfinished_slots() -> list[str]:
    """For the report: scheduled runs of the last day that are going now, were cut off or never started."""
    cfg, state = schedule_config(), _load_state()
    now = datetime.now(ZoneInfo(cfg["timezone"]))
    if not state:   # nothing is scheduled on this computer
        return []
    with LOCK_PATH.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            going = False
        except BlockingIOError:
            going = True
    lines = []
    slots = [s for d in (1, 0) for s in _slots_on(now - timedelta(days=d), cfg) if timedelta(0) <= now - s < timedelta(days=1)]
    for slot in slots:
        entry = state.get(_key(slot))
        if entry is None:
            if _key(slot) > min(state):
                lines.append(f"The {slot:%H:%M} run on {slot:%b %d} did not start.")
        elif entry.get("status") == "running":
            lines.append(f"The {slot:%H:%M} run on {slot:%b %d} is still going (started {entry.get('started', '')})." if going
                         else f"The {slot:%H:%M} run on {slot:%b %d} was cut off (started {entry.get('started', '')}).")
        elif entry.get("status") == "hung":
            lines.append(f"The {slot:%H:%M} run on {slot:%b %d} stopped responding and was ended.")
        elif str(entry.get("status", "")).startswith("exit -"):
            lines.append(f"The {slot:%H:%M} run on {slot:%b %d} was killed ({entry['status']}). Out of memory is the usual cause.")
    return lines


def _key(slot: datetime) -> str:
    return slot.strftime("%Y-%m-%d %H:%M")


def _stop(proc) -> None:
    """Ctrl+C twice (the first lets main.py finish its log, the second interrupts a blocked call), then kill."""
    for sig in (signal.SIGINT, signal.SIGINT, signal.SIGKILL):
        proc.send_signal(sig)
        try:
            proc.wait(timeout=30)
            return
        except subprocess.TimeoutExpired:
            continue
    proc.wait()


def _run_main(args: list[str], log_file: Path) -> tuple[int, str]:
    """Run main.py until it ends, hangs or takes too long. Returns (exit code, status for schedule_state.json)."""
    with log_file.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen([sys.executable, "-u", str(BASE_DIR / "main.py"), *args],
                                cwd=BASE_DIR, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        started = time.time()
        while True:
            try:
                code = proc.wait(timeout=CHECK_SECONDS)
                return code, "ok" if code == 0 else f"exit {code}"
            except subprocess.TimeoutExpired:
                pass
            if time.time() - log_file.stat().st_mtime > SILENT_MINUTES * 60:
                status, why = "hung", f"nothing in the log for {SILENT_MINUTES} minutes"
            elif time.time() - started > MAX_RUN_HOURS * 3600:
                status, why = "too long", f"running for {MAX_RUN_HOURS} hours"
            else:
                continue
            _stop(proc)
            with log_file.open("a", encoding="utf-8") as f:
                f.write(f"\nscheduler.py ended this run: {why}.\n")
            return proc.returncode, status


def run_slot(label: str, key: str | None = None, args: list[str] | None = None) -> int:
    """Run main.py (--auto, or --tailor-only --email) once, holding a lock so two runs never overlap."""
    LOG_DIR.mkdir(exist_ok=True)
    with LOCK_PATH.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another run is still going; skipping this one.")
            return 0
        state = _load_state()
        if key:
            if not _may_run(state.get(key)):
                return 0
            state[key] = {"started": datetime.now().isoformat(timespec="seconds"), "status": "running",
                          "attempts": (state.get(key) or {}).get("attempts", 0) + 1}
            _save_state(state)
        log_file = LOG_DIR / f"run_{datetime.now().strftime('%Y-%m-%d_%H%M')}.log"
        print(f"Starting the {label} run. Output: {log_file}")
        code, status = _run_main(args or main_args(label), log_file)
        if key:
            state = _load_state()
            state[key] = {**state.get(key, {}), "finished": datetime.now().isoformat(timespec="seconds"),
                          "status": status,
                          "log": log_file.name}
            _save_state(state)
        return code


def run_once_at(when: str) -> int:
    """Wait until HH:MM on this computer's clock (or start at once if that has passed today), then run
    `main.py --same-resume` one time. It holds the same lock as the scheduled runs."""
    start = datetime.combine(datetime.now().date(), datetime.strptime(when, "%H:%M").time())
    print(f"Waiting until {start:%Y-%m-%d %H:%M}.", flush=True)
    while (left := (start - datetime.now()).total_seconds()) > 0:
        time.sleep(min(left, 30))
    return run_slot(f"one-time {when}", args=["--same-resume", "--label", f"one-time {when}"])


def _side_work(name: str, minutes: int) -> int:
    """Run recruiters.py or alerts.py if it has something to do. A failure there never stops a scheduled run."""
    try:
        if not __import__(name).work_waiting():
            return 0
    except Exception as exc:
        print(f"{name}: {type(exc).__name__}: {exc}")
        return 0
    LOG_DIR.mkdir(exist_ok=True)
    with (LOG_DIR / f"{name}.log").open("a", encoding="utf-8") as log:
        try:
            subprocess.run([sys.executable, "-u", str(BASE_DIR / f"{name}.py"), "work", "--scheduled"], cwd=BASE_DIR,
                           stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, timeout=minutes * 60)
        except subprocess.TimeoutExpired:
            log.write(f"Stopped after {minutes} minutes.\n")
    return 0


def recruiter_work() -> int:
    """Between runs: postings that waited for the AI's free limit, and drafts that go out automatically (recruiters.py)."""
    return _side_work("recruiters", 30)


def alert_work() -> int:
    """The daily job list (alerts.py). Also just before a run that is due: the next chance could be hours later."""
    return _side_work("alerts", 20)


def tick() -> int:
    cfg = schedule_config()
    now = datetime.now(ZoneInfo(cfg["timezone"]))
    slot = due_slot(now, cfg, _load_state())
    alert_work()
    if slot is None:
        return recruiter_work()
    return run_slot(slot.strftime("%H:%M"), _key(slot))


# --------------------------------------------------------------------------------------
# launchd (macOS)
# --------------------------------------------------------------------------------------
def _local_times(cfg: dict) -> list[str]:
    today = datetime.now(ZoneInfo(cfg["timezone"]))
    return [s.astimezone().strftime("%H:%M") for s in _slots_on(today, cfg)]


def install() -> None:
    if sys.platform != "darwin":
        print("install sets up launchd, which is macOS only. On a Linux server, run deploy/setup_server.sh "
              "(a systemd timer), or add this line with `crontab -e`:\n"
              f"*/15 * * * * cd {BASE_DIR} && {sys.executable} scheduler.py tick >> logs/scheduler.log 2>&1")
        return
    LOG_DIR.mkdir(exist_ok=True)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(BASE_DIR / "scheduler.py"), "tick"],
        "WorkingDirectory": str(BASE_DIR),
        # Every 15 minutes. launchd runs a missed one when the Mac wakes up.
        "StartCalendarInterval": [{"Minute": m} for m in (0, 15, 30, 45)],
        "StandardOutPath": str(LOG_DIR / "scheduler.log"),
        "StandardErrorPath": str(LOG_DIR / "scheduler.log"),
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONUNBUFFERED": "1",
        },
        "ProcessType": "Interactive",
    }
    if PLIST_PATH.exists():
        subprocess.run(["launchctl", "unload", str(PLIST_PATH)], check=False, capture_output=True)
    with PLIST_PATH.open("wb") as f:
        plistlib.dump(plist, f)
    res = subprocess.run(["launchctl", "load", "-w", str(PLIST_PATH)], capture_output=True, text=True)
    if res.returncode != 0:
        print(f"launchctl load failed: {res.stderr.strip()}")
        return
    cfg = schedule_config()
    local = _local_times(cfg)
    print(f"Installed. Unattended runs at {', '.join(cfg['times'])} {cfg['timezone']} "
          f"(on this Mac's clock today: {', '.join(local)}).")
    first = datetime.strptime(local[0], "%H:%M") - timedelta(minutes=5)
    print("\nThe Mac has to be awake then. To wake it 5 minutes before the first run every day, run once:\n"
          f"   sudo pmset repeat wakeorpoweron MTWRFSU {first.strftime('%H:%M')}:00\n"
          "and keep it plugged in. Stay logged in to your user account (locking the screen is fine).")


def uninstall() -> None:
    if PLIST_PATH.exists():
        subprocess.run(["launchctl", "unload", "-w", str(PLIST_PATH)], check=False, capture_output=True)
        PLIST_PATH.unlink()
        print("Removed. No more scheduled runs.")
    else:
        print("Not installed.")


def status() -> None:
    cfg = schedule_config()
    installed = PLIST_PATH.exists() if sys.platform == "darwin" else None
    print(f"Schedule: {', '.join(cfg['times'])} {cfg['timezone']}  "
          f"(this computer's clock: {', '.join(_local_times(cfg))})")
    if installed is not None:
        print(f"Installed: {'yes' if installed else 'no (run: python scheduler.py install)'}")
    now = datetime.now(ZoneInfo(cfg["timezone"]))
    upcoming = [s for d in (0, 1) for s in _slots_on(now + timedelta(days=d), cfg) if s > now][:2]
    print("Next runs: " + ", ".join(s.astimezone().strftime("%a %H:%M") for s in upcoming))
    state = _load_state()
    if state:
        print("\nLast runs (Eastern slot -> result):")
        for k, v in list(state.items())[-8:]:
            print(f"   {k}  {v.get('status', '')}  {v.get('log', '')}")
    print("\nSee how many applications were submitted: python main.py --report")


def main() -> None:
    parser = argparse.ArgumentParser(description="Daily unattended runs of the job agent")
    parser.add_argument("action", choices=["install", "uninstall", "status", "tick", "run-now", "same-resume"])
    parser.add_argument("--at", default="", metavar="HH:MM",
                        help="same-resume: wait until this time on this computer's clock")
    args = parser.parse_args()
    os.chdir(BASE_DIR)
    if args.action == "install":
        install()
    elif args.action == "uninstall":
        uninstall()
    elif args.action == "status":
        status()
    elif args.action == "tick":
        raise SystemExit(tick())
    elif args.action == "same-resume":
        raise SystemExit(run_once_at(args.at or datetime.now().strftime("%H:%M")))
    else:
        raise SystemExit(run_slot("manual"))


if __name__ == "__main__":
    main()
