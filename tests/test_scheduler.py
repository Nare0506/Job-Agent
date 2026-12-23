import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import scheduler
from conftest import write_config

ET = ZoneInfo("America/New_York")
CFG = {"timezone": "America/New_York", "times": ["04:00", "10:00"], "catch_up_hours": 4, "mode": "apply"}


def at(h, m=0, day=21, month=12):
    return datetime(2026, month, day, h, m, tzinfo=ET)


@pytest.mark.parametrize("now,state,expected", [
    (at(3, 59), {}, None),                          # before the first run
    (at(4, 0), {}, at(4)),
    (at(6, 30), {}, at(4)),                         # Mac woke late: catch up
    (at(8, 1), {}, None),                           # more than 4 hours late: skip
    (at(6, 30), {"2026-12-21 04:00": {}}, None),    # already ran
    (at(10, 5), {"2026-12-21 04:00": {}}, at(10)),
    (at(23, 0), {}, None),
    (at(10, 30), {"2026-12-21 10:00": {"status": "running"}}, at(10)),        # cut off: once more
    (at(10, 30), {"2026-12-21 10:00": {"status": "exit -9"}}, at(10)),
    (at(10, 30), {"2026-12-21 10:00": {"status": "running", "attempts": 2}}, None),
    (at(10, 30), {"2026-12-21 10:00": {"status": "exit 2"}}, None),
])
def test_due_slot(now, state, expected):
    assert scheduler.due_slot(now, CFG, state) == expected


def test_slots_follow_eastern_daylight_saving():
    winter = scheduler._slots_on(at(12, day=21, month=12), CFG)[0]
    summer = scheduler._slots_on(at(12, day=21, month=6), CFG)[0]
    assert winter.utcoffset().total_seconds() == -5 * 3600
    assert summer.utcoffset().total_seconds() == -4 * 3600


def test_schedule_config_from_file_and_defaults(sandbox):
    write_config(sandbox, schedule={"times": ["10:00", "04:30"], "catch_up_hours": 2})
    cfg = scheduler.schedule_config()
    assert cfg["times"] == ["04:30", "10:00"] and cfg["catch_up_hours"] == 2.0
    (sandbox / "config.json").write_text("{broken")
    assert scheduler.schedule_config() == CFG


def test_run_slot_runs_main_auto_once(sandbox, monkeypatch):
    write_config(sandbox, schedule={"mode": "apply"})
    calls = []

    def fake_run(args, log_file):
        calls.append(args)
        log_file.touch()
        return 0, "ok"

    monkeypatch.setattr(scheduler, "_run_main", fake_run)
    assert scheduler.run_slot("04:00", "2026-12-21 04:00") == 0
    assert scheduler.run_slot("04:00", "2026-12-21 04:00") == 0  # same slot: not run again
    assert len(calls) == 1
    assert calls[0][-4:] == ["--auto", "--email", "--label", "04:00"]
    state = json.loads((sandbox / "schedule_state.json").read_text())
    assert state["2026-12-21 04:00"]["status"] == "ok"
    assert (sandbox / "logs" / state["2026-12-21 04:00"]["log"]).exists()


def test_tailor_only_mode_runs_tailor_only_and_emails(sandbox, monkeypatch):
    write_config(sandbox, schedule={"mode": "tailor-only"})
    calls = []
    monkeypatch.setattr(scheduler, "_run_main", lambda args, log: calls.append(args) or (0, "ok"))
    assert scheduler.run_slot("10:00", "2026-12-21 10:00") == 0
    assert calls[0][-4:] == ["--tailor-only", "--email", "--label", "10:00"]
    assert "--auto" not in calls[0]


def test_run_slot_records_failure(sandbox, monkeypatch):
    (sandbox / "main.py").write_text("raise SystemExit(2)")
    assert scheduler.run_slot("10:00", "k") == 2
    assert json.loads((sandbox / "schedule_state.json").read_text())["k"]["status"] == "exit 2"


def test_run_slot_skips_when_another_run_holds_the_lock(sandbox, monkeypatch):
    import fcntl

    monkeypatch.setattr(scheduler, "_run_main", lambda *a: pytest.fail("must not start a second run"))
    with (sandbox / "schedule.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert scheduler.run_slot("04:00", "k") == 0


def test_state_keeps_last_60_slots(sandbox):
    scheduler._save_state({f"2026-01-{i:03d}": {} for i in range(100)})
    assert len(json.loads((sandbox / "schedule_state.json").read_text())) == 60


def test_report_says_when_a_scheduled_run_was_cut_off_or_never_started(sandbox):
    now = datetime.now(ET)
    write_config(sandbox, schedule={"times": ["00:00"], "timezone": "America/New_York"})
    key = f"{now:%Y-%m-%d} 00:00"
    (sandbox / "schedule_state.json").write_text(json.dumps({key: {"status": "running", "started": "x"}}))
    assert "was cut off" in scheduler.unfinished_slots()[0]
    with (sandbox / "schedule.lock").open("w") as lock:
        scheduler.fcntl.flock(lock, scheduler.fcntl.LOCK_EX)
        assert "still going" in scheduler.unfinished_slots()[0]
    (sandbox / "schedule_state.json").write_text(json.dumps({"2026-01-01 00:00": {"status": "ok"}}))
    assert "did not start" in scheduler.unfinished_slots()[0]


def test_hung_run_is_ended_and_may_run_once_more(sandbox, monkeypatch):
    # A blocked call: the first Ctrl+C is ignored, like asyncio does while a request blocks its thread.
    (sandbox / "main.py").write_text(
        "import signal, time\nseen = []\n"
        "def stop(*a):\n    seen.append(1)\n    if len(seen) > 1: raise KeyboardInterrupt\n"
        "signal.signal(signal.SIGINT, stop)\nprint('scoring')\n"
        "try:\n    while True: time.sleep(1)\nexcept KeyboardInterrupt:\n    print('logged')\n    raise SystemExit(1)\n")
    real_wait = scheduler.subprocess.Popen.wait
    monkeypatch.setattr(scheduler.subprocess.Popen, "wait", lambda self, timeout=None: real_wait(self, min(timeout or 1, 1)))
    monkeypatch.setattr(scheduler, "SILENT_MINUTES", 2 / 60)
    assert scheduler.run_slot("10:00", "k") == 1
    entry = json.loads((sandbox / "schedule_state.json").read_text())["k"]
    assert entry["status"] == "hung" and scheduler._may_run(entry)
    log = (sandbox / "logs" / entry["log"]).read_text()
    assert "logged" in log and "ended this run" in log


def test_run_that_takes_too_long_is_ended_and_not_repeated(sandbox, monkeypatch):
    (sandbox / "main.py").write_text("import time\nwhile True: print('step', flush=True); time.sleep(0.2)")
    monkeypatch.setattr(scheduler, "CHECK_SECONDS", 0.5)
    monkeypatch.setattr(scheduler, "MAX_RUN_HOURS", 1 / 3600)
    scheduler.run_slot("10:00", "k")
    entry = json.loads((sandbox / "schedule_state.json").read_text())["k"]
    assert entry["status"] == "too long" and not scheduler._may_run(entry)


def test_one_time_run_starts_at_once_when_the_time_has_passed(monkeypatch):
    seen = {}
    monkeypatch.setattr(scheduler, "run_slot", lambda label, key=None, args=None: seen.update(label=label, key=key, args=args) or 0)
    monkeypatch.setattr(scheduler.time, "sleep", lambda s: seen.setdefault("slept", s))
    assert scheduler.run_once_at("00:00") == 0
    assert seen == {"label": "one-time 00:00", "key": None, "args": ["--same-resume", "--label", "one-time 00:00"]}
