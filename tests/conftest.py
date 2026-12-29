"""
Shared test setup.

Every test runs in a sandbox:
  * all files the agent reads or writes (logs, CSVs, output/, browser profile, schedule
    state...) point into a temporary folder, so tests never touch your real data;
  * outgoing network connections are refused, so no test can reach the Claude API, a job
    board or your mailbox, or send an application by accident;
  * ANTHROPIC_API_KEY is a dummy value, and Claude is replaced by FakeClaude where needed.
"""

from __future__ import annotations

import json
import shutil
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ai_costs  # noqa: E402
import alerts  # noqa: E402
import applier  # noqa: E402
import answers  # noqa: E402
import browser_profile  # noqa: E402
import dice_applied  # noqa: E402
import dashboard  # noqa: E402
import main  # noqa: E402
import portals  # noqa: E402
import recruiters  # noqa: E402
import scheduler  # noqa: E402
import sites  # noqa: E402
from scraper import Job  # noqa: E402


# --------------------------------------------------------------------------------------
# No network
# --------------------------------------------------------------------------------------
_real_connect = socket.socket.connect


def _guarded_connect(self, address):
    host = address[0] if isinstance(address, tuple) else address
    if isinstance(host, str) and (host in {"127.0.0.1", "::1", "localhost"} or self.family == socket.AF_UNIX):
        return _real_connect(self, address)
    raise RuntimeError(f"Tests must not use the network (tried to connect to {address!r})")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    for var in ("GEMINI_PAID_API_KEY", "EMAIL_IMAP_USER", "EMAIL_IMAP_PASSWORD", "EMAIL_IMAP_HOST",
                "EMAIL_SMTP_USER", "EMAIL_SMTP_PASSWORD", "RECRUITER_EMAIL_USER", "RECRUITER_EMAIL_PASSWORD",
                "ALERTS_IMAP_USER", "ALERTS_IMAP_PASSWORD", "ALERTS_IMAP_HOST"):
        monkeypatch.delenv(var, raising=False)


# --------------------------------------------------------------------------------------
# Every file in a temporary folder
# --------------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """A copy of the project's config and example files in tmp_path, with every module's paths pointed there."""
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    config["dice"]["minutes_between_applications"] = 0   # tests don't wait
    (tmp_path / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    shutil.copy(ROOT / "master_resume.example.txt", tmp_path / "master_resume.txt")
    shutil.copy(ROOT / "candidate_profile.example.json", tmp_path / "candidate_profile.json")

    for mod in (main, browser_profile, portals, scheduler, sites, dashboard, answers, recruiters, alerts):
        monkeypatch.setattr(mod, "BASE_DIR", tmp_path)
    monkeypatch.setattr(ai_costs, "USAGE_PATH", tmp_path / "ai_usage.csv")
    monkeypatch.setattr(ai_costs, "current_job", "")
    monkeypatch.setattr(applier, "STARTED_PATH", tmp_path / "submit_started.json")
    monkeypatch.setattr(main, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(main, "LOG_PATH", tmp_path / "applications_log.csv")
    monkeypatch.setattr(main, "PENDING_PATH", tmp_path / "pending_applications.json")
    monkeypatch.setattr(main, "QUEUE_PATH", tmp_path / "job_queue.json")
    monkeypatch.setattr(main, "RUNS_PATH", tmp_path / "runs_log.csv")
    monkeypatch.setattr(answers, "SAVED_PATH", tmp_path / "saved_answers.json")
    monkeypatch.setattr(answers, "ANSWERS_LOG", tmp_path / "answers_log.csv")
    monkeypatch.setattr(sites, "PORTAL_STATE_PATH", tmp_path / "portal_sync_state.json")
    monkeypatch.setattr(dice_applied, "LOG_PATH", tmp_path / "applications_log.csv")
    monkeypatch.setattr(dice_applied, "PAGE_LOG", tmp_path / "logs" / "dice_applied.log")
    monkeypatch.setattr(portals, "APPS_PATH", tmp_path / "portal_applications.csv")
    monkeypatch.setattr(portals, "STATE_PATH", tmp_path / "portal_sync_state.json")
    monkeypatch.setattr(dashboard, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(dashboard, "LOG_PATH", tmp_path / "applications_log.csv")
    monkeypatch.setattr(dashboard, "RUNS_PATH", tmp_path / "runs_log.csv")
    monkeypatch.setattr(dashboard, "PORTAL_APPS_PATH", tmp_path / "portal_applications.csv")
    monkeypatch.setattr(dashboard, "PORTAL_STATE_PATH", tmp_path / "portal_sync_state.json")
    monkeypatch.setattr(scheduler, "STATE_PATH", tmp_path / "schedule_state.json")
    monkeypatch.setattr(scheduler, "LOCK_PATH", tmp_path / "schedule.lock")
    monkeypatch.setattr(scheduler, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(scheduler, "PLIST_PATH", tmp_path / "LaunchAgents" / "com.jobhunter.daily.plist")
    # main.py keeps per-run counters in module globals.
    main.RUN_COUNTS.clear()
    main.LAST_DICE.clear()
    main.RUN_SUBMITTED.clear()
    main.RUN_TAILORED.clear()
    return tmp_path


def write_config(base: Path, **sections) -> dict:
    """Update config.json in the sandbox, e.g. write_config(tmp, browser={"profile_dir": "x"})."""
    path = base / "config.json"
    cfg = json.loads(path.read_text(encoding="utf-8"))
    for key, value in sections.items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


# --------------------------------------------------------------------------------------
# A stand-in for the Claude API
# --------------------------------------------------------------------------------------
class FakeClaude:
    """Replaces anthropic.Anthropic(). Queue replies with .reply(obj) / .reply_raw(stop_reason, obj);
    every request's keyword arguments are kept in .calls."""

    def __init__(self, *args, **kwargs):
        self.calls: list[dict] = []
        self.queue: list = []
        self.messages = SimpleNamespace(parse=self._parse)
        self.beta = SimpleNamespace(messages=SimpleNamespace(parse=self._parse))

    def reply(self, parsed):
        self.queue.append(SimpleNamespace(stop_reason="end_turn", parsed_output=parsed))
        return self

    def reply_raw(self, stop_reason, parsed=None):
        self.queue.append(SimpleNamespace(stop_reason=stop_reason, parsed_output=parsed))
        return self

    def fail(self, exc: Exception):
        self.queue.append(exc)
        return self

    def _parse(self, **kwargs):
        self.calls.append(kwargs)
        if not self.queue:
            raise AssertionError("FakeClaude got a request with no reply queued")
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def fake_claude(monkeypatch):
    """Every anthropic.Anthropic() created during the test returns this one FakeClaude."""
    import anthropic

    client = FakeClaude()
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: client)
    return client


def make_job(**overrides) -> Job:
    data = dict(
        title="DevOps Engineer", company="Acme Corp", location="Austin, TX",
        url="https://www.linkedin.com/jobs/view/123", apply_url="https://acme.com/jobs/123",
        description="We need Python, Docker, Terraform and AWS.", site="linkedin", date_posted="2026-12-19",
    )
    data.update(overrides)
    return Job(**data)


@pytest.fixture
def job() -> Job:
    return make_job()


@pytest.fixture
def profile(sandbox) -> dict:
    return json.loads((sandbox / "candidate_profile.json").read_text(encoding="utf-8"))


@pytest.fixture
def master_resume(sandbox) -> str:
    return (sandbox / "master_resume.txt").read_text(encoding="utf-8")
