"""
browser_profile.py - One saved browser profile shared by the login step, the portal sync
and the applier, so you log in to each job site once and stay logged in.

* The profile lives in ./browser_profile/ (git-ignored). It holds the sites' cookies, never
  your passwords: you type those yourself, in a normal browser window, and the agent never
  sees them.
* Every step uses the SAME browser program, because a profile's cookies are encrypted with a
  key that belongs to one browser (on a Mac, Chrome's cookies can't be read by Chromium).
* Only one browser can use a profile at a time. Close the login window before you sync or
  apply, and don't run a sync and an application run together.

Settings (config.json, all optional):
    "browser": {"profile_dir": "browser_profile", "executable_path": ""}
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _browser_config() -> dict:
    try:
        return json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8")).get("browser", {}) or {}
    except Exception:
        return {}


def profile_dir() -> Path:
    """The saved profile folder (created on first use)."""
    raw = str(_browser_config().get("profile_dir") or "browser_profile")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = BASE_DIR / path
    path.mkdir(parents=True, exist_ok=True)
    return path


def _playwright_cache_dirs() -> list[Path]:
    """Where Playwright downloads browsers (PLAYWRIGHT_BROWSERS_PATH, else the OS default)."""
    dirs = []
    custom = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if custom and custom != "0":
        dirs.append(Path(custom).expanduser())
    if sys.platform == "darwin":
        dirs.append(Path.home() / "Library/Caches/ms-playwright")
    elif sys.platform.startswith("win"):
        dirs.append(Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "ms-playwright")
    else:
        dirs.append(Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "ms-playwright")
    return dirs


# Inside a chromium-<revision> folder. Newer Playwright ships Chrome for Testing, older ships Chromium.
_PLAYWRIGHT_LAYOUTS = [
    "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
    "chrome-mac-x64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
    "chrome-mac/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
    "chrome-mac-arm64/Chromium.app/Contents/MacOS/Chromium",
    "chrome-mac-x64/Chromium.app/Contents/MacOS/Chromium",
    "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
    "chrome-linux64/chrome",
    "chrome-linux/chrome",
    "chrome-win64/chrome.exe",
    "chrome-win/chrome.exe",
]


def _revision(folder: Path) -> int:
    try:
        return int(folder.name.split("-", 1)[1])
    except (IndexError, ValueError):
        return -1


def _playwright_chromium() -> str | None:
    """Playwright's Chromium: the one this Playwright version expects, else the newest
    chromium-* folder in its cache (it may have been downloaded by another Playwright version)."""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            path = p.chromium.executable_path
        if path and Path(path).is_file():
            return path
    except Exception:
        pass
    for cache in _playwright_cache_dirs():
        if not cache.is_dir():
            continue
        for folder in sorted(cache.glob("chromium-*"), key=_revision, reverse=True):
            for rel in _PLAYWRIGHT_LAYOUTS:
                exe = folder / rel
                if exe.is_file():
                    return str(exe)
    return None


def browser_executable() -> str:
    """config.json browser.executable_path, else Google Chrome, else Playwright's Chromium."""
    configured = str(_browser_config().get("executable_path") or "").strip()
    if configured:
        path = Path(configured).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f'config.json browser.executable_path "{configured}" is not a file')
        return str(path)

    candidates: list[str] = []
    if sys.platform == "darwin":
        for root in (Path("/Applications"), Path.home() / "Applications"):
            candidates.append(str(root / "Google Chrome.app/Contents/MacOS/Google Chrome"))
    elif sys.platform.startswith("win"):
        for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            if os.environ.get(key):
                candidates.append(str(Path(os.environ[key]) / "Google/Chrome/Application/chrome.exe"))
    else:
        candidates += [p for n in ("google-chrome-stable", "google-chrome") if (p := shutil.which(n))]
    for path in candidates:
        if Path(path).is_file():
            return path

    chromium = _playwright_chromium()
    if chromium:
        return chromium
    raise FileNotFoundError(
        "No browser found. Install Google Chrome, or run `python -m playwright install chromium`, "
        'or set "browser": {"executable_path": "..."} in config.json.'
    )


# Chrome's lock files in a profile folder. On Mac/Linux SingletonLock is a symlink to "host-pid".
_LOCK_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")


def _same_dir(raw: str, target: Path) -> bool:
    try:
        return Path(raw.strip().strip('"')).expanduser().resolve() == target
    except Exception:
        return False


def profile_processes() -> list:
    """Browser processes started with --user-data-dir=<our profile>. Never your normal Chrome,
    which uses its own profile folder. Empty if psutil isn't installed."""
    try:
        import psutil
    except ImportError:
        return []
    target = profile_dir().resolve()
    found = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            args = proc.info.get("cmdline") or []
        except Exception:
            continue
        for i, arg in enumerate(args):
            value = None
            if arg.startswith("--user-data-dir="):
                value = arg.split("=", 1)[1]
            elif arg == "--user-data-dir" and i + 1 < len(args):
                value = args[i + 1]
            if value is not None:
                if _same_dir(value, target):
                    found.append(proc)
                break
    return found


def _lock_pid() -> tuple[str, int] | None:
    lock = profile_dir() / "SingletonLock"
    if not lock.is_symlink():
        return None
    try:
        host, pid = os.readlink(lock).rsplit("-", 1)
        return host, int(pid)
    except (OSError, ValueError):
        return None


def _remove_stale_locks() -> None:
    for name in _LOCK_FILES:
        try:
            (profile_dir() / name).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def profile_in_use() -> bool:
    """True if a browser has the profile open right now.

    A lock left behind by a browser that crashed or was force-quit is cleaned up here, even if
    its old process number now belongs to some other program."""
    if profile_processes():
        return True
    lock = profile_dir() / "SingletonLock"
    if lock.is_symlink():
        info = _lock_pid()
        if info is None:
            return True
        host, pid = info
        try:
            import socket

            if host and host != socket.gethostname():
                return True  # another computer (shared folder): leave it alone
        except Exception:
            pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            _remove_stale_locks()
            return False
        except (PermissionError, OSError):
            return True
        try:
            import psutil  # noqa: F401
        except ImportError:
            return True  # can't tell what that process is: assume it's the browser
        # The process number is alive but it isn't a browser on our profile: a stale lock.
        _remove_stale_locks()
        return False
    # Windows has no symlink: the lock file is held open while the browser runs.
    if lock.exists() and sys.platform.startswith("win"):
        try:
            lock.unlink()  # fails while a browser holds it
            return False
        except OSError:
            return True
    return False


def close_profile_browser(timeout: float = 20.0) -> bool:
    """Quit the browser window(s) using the saved profile, the way Cmd+Q / closing does, so the
    sites' login cookies are saved. Returns True if the profile is free afterwards."""
    try:
        import psutil
    except ImportError:
        return not profile_in_use()
    procs = profile_processes()
    if procs:
        pids = {p.pid for p in procs}
        roots = []
        for p in procs:
            try:
                if p.ppid() not in pids:
                    roots.append(p)
            except psutil.Error:
                pass
        for p in roots or procs:
            try:
                p.terminate()  # SIGTERM: Chrome shuts down cleanly and writes its cookies
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(procs, timeout=timeout)
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
        psutil.wait_procs(alive, timeout=5)
    time.sleep(0.5)
    return not profile_in_use()


PROFILE_BUSY_HELP = (
    "The saved browser profile is still open in another window, usually the \"Log in to job sites\" "
    "window. Quit that Chrome window (on a Mac: click it, then press Cmd+Q; closing the window with "
    "the red dot leaves Chrome running), then run again."
)


def free_profile(say=print) -> str | None:
    """Make sure the saved profile isn't open in another window before we use it.

    If the login window (or a browser left over from an earlier run) still has it open, it is
    quit for you; your logins are kept. Returns None when the profile is free, else a message
    saying what you need to do."""
    if not profile_in_use():
        return None
    say("The saved browser profile is still open (probably the \"Log in to job sites\" window). "
        "Closing that window now so the agent can use your logins...")
    if close_profile_browser():
        say("Closed. Your logins are saved.")
        return None
    return PROFILE_BUSY_HELP
