import os
import socket

import pytest

import browser_profile as bp
from conftest import write_config


def test_profile_dir_relative_to_project_and_created(sandbox):
    write_config(sandbox, browser={"profile_dir": "my_profile"})
    assert bp.profile_dir() == sandbox / "my_profile"
    assert (sandbox / "my_profile").is_dir()


def test_configured_executable_must_exist(sandbox):
    exe = sandbox / "chrome"
    exe.write_text("")
    write_config(sandbox, browser={"executable_path": str(exe)})
    assert bp.browser_executable() == str(exe)
    write_config(sandbox, browser={"executable_path": str(sandbox / "missing")})
    with pytest.raises(FileNotFoundError, match="is not a file"):
        bp.browser_executable()


def test_playwright_cache_finds_newest_chromium(sandbox, monkeypatch):
    cache = sandbox / "ms-playwright"
    for rev in ("1100", "1200"):
        exe = cache / f"chromium-{rev}" / "chrome-linux64" / "chrome"
        exe.parent.mkdir(parents=True)
        exe.write_text("")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(cache))
    import playwright.sync_api
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: (_ for _ in ()).throw(RuntimeError("no")))
    assert bp._playwright_chromium().endswith("chromium-1200/chrome-linux64/chrome")


def test_free_profile_when_nothing_is_open(sandbox):
    assert bp.profile_in_use() is False
    assert bp.free_profile(say=lambda *a: None) is None


@pytest.mark.skipif(os.name != "posix", reason="Chrome's lock is a symlink on Mac/Linux")
def test_stale_lock_from_a_dead_browser_is_removed(sandbox, monkeypatch):
    monkeypatch.setattr(bp, "profile_processes", lambda: [])
    lock = bp.profile_dir() / "SingletonLock"
    os.symlink(f"{socket.gethostname()}-999999999", lock)
    assert bp.profile_in_use() is False
    assert not lock.is_symlink()


@pytest.mark.skipif(os.name != "posix", reason="Chrome's lock is a symlink on Mac/Linux")
def test_lock_from_another_computer_is_left_alone(sandbox, monkeypatch):
    monkeypatch.setattr(bp, "profile_processes", lambda: [])
    lock = bp.profile_dir() / "SingletonLock"
    os.symlink(f"some-other-mac-{os.getpid()}", lock)
    assert bp.profile_in_use() is True
    assert lock.is_symlink()


def test_free_profile_closes_the_login_window(monkeypatch):
    state = {"open": True}
    monkeypatch.setattr(bp, "profile_in_use", lambda: state["open"])
    monkeypatch.setattr(bp, "close_profile_browser", lambda: state.update(open=False) or True)
    assert bp.free_profile(say=lambda *a: None) is None


def test_free_profile_reports_when_it_cannot_close(monkeypatch):
    monkeypatch.setattr(bp, "profile_in_use", lambda: True)
    monkeypatch.setattr(bp, "close_profile_browser", lambda: False)
    assert bp.free_profile(say=lambda *a: None) == bp.PROFILE_BUSY_HELP


def test_profile_processes_ignores_other_chrome_profiles(sandbox, monkeypatch):
    import psutil

    target = str(bp.profile_dir())

    class P:
        def __init__(self, pid, cmdline):
            self.pid, self.info = pid, {"pid": pid, "cmdline": cmdline}

    procs = [P(1, ["chrome", f"--user-data-dir={target}"]), P(2, ["chrome", "--user-data-dir", target]),
             P(3, ["chrome", "--user-data-dir=/Users/me/Library/Chrome"]), P(4, ["python"])]
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: iter(procs))
    assert [p.pid for p in bp.profile_processes()] == [1, 2]
