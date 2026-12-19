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


def profile_in_use() -> bool:
    """True if a browser seems to have the profile open right now (Chrome's lock file)."""
    lock = profile_dir() / "SingletonLock"
    # On Mac/Linux it's a symlink to "host-pid"; a dangling one from a crash is harmless to Chrome.
    if lock.is_symlink():
        target = os.readlink(lock)
        try:
            pid = int(target.rsplit("-", 1)[-1])
            os.kill(pid, 0)
            return True
        except (ValueError, ProcessLookupError):
            return False
        except PermissionError:
            return True
    return lock.exists()
