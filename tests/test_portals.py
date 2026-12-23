import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import portals
from conftest import write_config
from portals import PageReading, PortalApplication


def test_load_settings_defaults_and_overrides(sandbox):
    write_config(sandbox, portals={"enabled": ["dice", "bogus"], "max_pages_per_site": 1,
                                   "sites": {"dice": {"steps": [{"goto": "https://www.dice.com/applied"}]}}})
    s = portals.load_settings()
    assert s["enabled"] == ["dice"]
    assert s["max_pages"] == 1
    assert s["sites"]["dice"]["steps"] == [{"goto": "https://www.dice.com/applied"}]
    assert portals.PORTALS["dice"]["steps"][0] == {"goto": portals.DICE_JOBS_URL}  # defaults untouched


def test_every_built_in_click_is_navigation_not_an_action():
    names = list(portals.NEXT_PAGE_NAMES)
    for site in portals.PORTALS.values():
        for step in site["steps"]:
            names += step.get("click", [])
    assert [n for n in names if portals.DENY_RE.search(n)] == []


@pytest.mark.parametrize("name", ["Apply", "Easy Apply", "Withdraw application", "Send message", "Submit",
                                  "Delete", "Save job", "Sign out", "Log out", "Not interested"])
def test_deny_list_blocks_actions(name):
    assert portals.DENY_RE.search(name)


class FakeLocator:
    def __init__(self, page, role, name):
        self.page, self.role, self.name = page, role, name

    def count(self):
        return 1 if (self.role, self.name) in self.page.present else 0

    def nth(self, i):
        return self

    def is_visible(self):
        return True

    def click(self, timeout=0):
        self.page.clicked.append(self.name)


class FakePage:
    def __init__(self, present):
        self.present = present
        self.clicked = []

    def get_by_role(self, role, name, exact):
        return FakeLocator(self, role, name)


def test_safe_click_refuses_denied_names_even_from_config():
    page = FakePage({("button", "Apply now"), ("link", "Applied Jobs")})
    assert portals._safe_click(page, ["Apply now", "Applied Jobs"]) == "Applied Jobs"
    assert page.clicked == ["Applied Jobs"]
    assert portals._safe_click(FakePage(set()), ["Next"]) is None


def test_merge_apps_adds_and_updates(sandbox):
    a = PortalApplication(company="Acme", title="SRE", location="", date_applied="2026-12-01", status="Applied", url="")
    assert portals.merge_apps("linkedin", [a]) == (1, 0)
    b = a.model_copy(update={"status": "Viewed", "title": "SRE ", "company": "ACME"})
    c = PortalApplication(company="Beta", title="DevOps", location="NYC", date_applied="", status="Applied", url="")
    assert portals.merge_apps("linkedin", [b, c]) == (1, 1)
    rows = portals.load_apps()
    assert [(r["Company"], r["Status"]) for r in rows] == [("Acme", "Viewed"), ("Beta", "Applied")]
    assert portals.merge_apps("indeed", [a]) == (1, 0)  # same job on another site is its own row


def test_reader_drops_invented_rows_and_links(fake_claude):
    page_text = "My jobs\nApplied\nSenior SRE\nAcme Corp\nApplied 3 days ago\nDevOps Lead\nBeta LLC\nViewed"
    links = [("Senior SRE", "https://www.linkedin.com/jobs/view/1")]
    fake_claude.reply(PageReading(page_state="applied_jobs", note="2 jobs", applications=[
        PortalApplication(company="Acme Corp", title="Senior SRE", location="", date_applied="2026-12-17",
                          status="Applied", url="https://www.linkedin.com/jobs/view/1"),
        PortalApplication(company="Beta LLC", title="DevOps Lead", location="", date_applied="", status="Viewed",
                          url="https://evil.example.com/made-up"),
        PortalApplication(company="Ghost Inc", title="Senior SRE", location="", date_applied="", status="Applied", url=""),
        PortalApplication(company="Acme Corp", title="Data Scientist", location="", date_applied="", status="Applied", url=""),
    ]))
    reading = portals.Reader("m").read("LinkedIn", "https://www.linkedin.com/my-items", page_text, links)
    assert [(a.company, a.title, a.url) for a in reading.applications] == [
        ("Acme Corp", "Senior SRE", "https://www.linkedin.com/jobs/view/1"),
        ("Beta LLC", "DevOps Lead", ""),
    ]
    assert "<page_text>" in fake_claude.calls[0]["messages"][0]["content"]


def test_reader_refusal(fake_claude):
    fake_claude.reply_raw("refusal")
    with pytest.raises(RuntimeError, match="declined"):
        portals.Reader("m").read("LinkedIn", "u", "text", [])


def test_save_state_and_sites_login_state(sandbox):
    import sites
    portals.save_state("indeed", "login_required", 0, "Sign in page")
    assert json.loads((sandbox / "portal_sync_state.json").read_text())["indeed"]["result"] == "login_required"
    assert sites.describe("https://www.indeed.com/x", "", "indeed")["logged_in"] == "no"


def test_sync_refuses_while_profile_is_open(monkeypatch, capsys):
    monkeypatch.setattr(portals, "profile_in_use", lambda: True)
    assert portals.run_sync([]) == 2
    assert portals.run_sync(["myspace"]) == 2


def _login(sandbox, monkeypatch, script, stdin=subprocess.PIPE):
    """Run the real login command with a stand-in browser."""
    exe = sandbox / "browser.sh"
    exe.write_text("#!/bin/sh\n" + script, encoding="utf-8")
    exe.chmod(0o755)
    code = ("import sys, portals, pathlib\n"
            f"portals.browser_executable = lambda: {str(exe)!r}\n"
            f"portals.profile_dir = lambda: pathlib.Path({str(sandbox)!r})\n"
            "portals.profile_in_use = lambda: False\n"
            "portals.close_profile_browser = lambda: True\n"
            "portals.STARTUP_SECONDS = 0.5\n"
            "sys.argv = ['portals.py', 'login']\n"
            "portals.main()\n")
    return subprocess.Popen([sys.executable, "-c", code], cwd=Path(portals.__file__).parent, text=True, stdin=stdin,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env={**os.environ, "DISPLAY": ":99"})


def test_login_says_when_the_browser_is_blocked(sandbox, monkeypatch):
    proc = _login(sandbox, monkeypatch, "echo 'FATAL: No usable sandbox!' >&2; exit 134")
    out = proc.communicate(timeout=30)[0]
    assert proc.returncode == 2 and "setup_server.sh" in out and "Logins saved" not in out


def test_login_window_closed_by_hand_exits_cleanly(sandbox, monkeypatch):
    proc = _login(sandbox, monkeypatch, "sleep 1.5")
    proc.wait(timeout=30)   # stdin stays open, as it does under the dashboard
    out = proc.stdout.read()
    assert proc.returncode == 0 and "Logins saved" in out and "Fatal Python error" not in out


def test_login_done_closes_the_window(sandbox, monkeypatch):
    proc = _login(sandbox, monkeypatch, "exec sleep 60")
    out = proc.communicate("done\n", timeout=30)[0]
    assert proc.returncode == 0 and "Closing the login window" in out


def test_only_dice_is_ever_opened(monkeypatch, capsys):
    assert portals.default_sites(portals.load_settings()) == ["dice"]
    monkeypatch.setattr(portals, "profile_in_use", lambda: pytest.fail("went on"))
    for site in ("linkedin", "indeed", "monster", "ziprecruiter"):
        assert portals.run_sync([site]) == portals.run_login([site]) == 2
    assert "Not opened: LinkedIn" in capsys.readouterr().out


@pytest.mark.parametrize("url,code,says", [("https://www.dice.com/dashboard/login?redirectUrl=%2Fmy-jobs", 1, "SIGNED OUT"),
                                           ("https://www.dice.com/my-jobs", 0, "signed in"), ("https://www.dice.com/", 2, "can't tell")])
def test_check_tells_whether_dice_is_signed_in(monkeypatch, capsys, url, code, says):
    import playwright.sync_api
    from types import SimpleNamespace as NS
    from contextlib import nullcontext
    page = NS(url=url, goto=lambda *a, **kw: None)
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: nullcontext(None))
    monkeypatch.setattr(portals, "_open_browser", lambda p, headless: NS(new_page=lambda: page, close=lambda: None))
    monkeypatch.setattr(portals, "_pause", lambda *a: None)
    monkeypatch.setattr(portals, "profile_in_use", lambda: False)
    assert portals.run_check() == code and says in capsys.readouterr().out
