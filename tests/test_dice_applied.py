"""dice_applied.py against made-up copies of Dice's My Jobs page, in a real browser when one is installed."""

import csv
import json
import os
import subprocess
import types
from datetime import datetime, timedelta

import pytest

import dice_applied
import main
import portals

ids = [f"b693c5c1-4035-44be-8ed2-a22b8368615{n}" for n in range(6)]
card = lambda i, extra="": f'<li><a href="/job-detail/{ids[i]}"><img alt=x></a><a href="/job-detail/{ids[i]}?x=1">Job {i}</a><p>{extra}</p></li>'


def html(applied, saved=card(5), tab="Applied Jobs (3)"):
    return f"""<html><body><button role=tab>Saved Jobs</button><button role=tab onclick="show()">{tab}</button><main><ul>{saved}</ul></main>
<script>function show() {{ document.querySelector('main').innerHTML = {json.dumps('<ul>' + applied + '</ul>')}; }}</script></body></html>"""


def log(sandbox, statuses):
    with (sandbox / "applications_log.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=main.LOG_FIELDS)
        w.writeheader()
        for i, status in statuses.items():
            w.writerow({"Date": datetime.now().strftime("%Y-%m-%d %H:%M"), "Company": f"Co{i}", "Title": f"Job {i}", "Status": status,
                        "URL": f"https://www.dice.com/job-detail/{ids[i]}", "Site": "dice", "Notes": "n"})


@pytest.fixture
def sync(monkeypatch):
    api = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr(dice_applied, "WAIT_SECONDS", 1)
    monkeypatch.setattr(dice_applied.time, "sleep", lambda s: None)

    def go(body, redirect=""):
        with api.sync_playwright() as p:
            try:
                browser = p.chromium.launch(executable_path=os.environ.get("TEST_CHROMIUM") or None)
            except Exception as exc:
                pytest.skip(f"no browser: {str(exc).splitlines()[0]}")
            context = browser.new_context()
            context.route("**/*", lambda r: r.fulfill(body=f"<script>location='{redirect}'</script>" if redirect and "login" not in r.request.url
                                                      else body, content_type="text/html"))
            try:
                return portals.sync_dice(context)
            finally:
                browser.close()
    return go


def test_applied_list_is_read_and_confirms_the_unconfirmed(sandbox, sync):
    log(sandbox, {0: "SUBMITTED", 1: "SUBMITTED", 2: "APPROVED_UNCONFIRMED", 3: "APPROVED_UNCONFIRMED"})
    result, apps, _ = sync(html(card(0) + card(1) + card(2)))
    assert result == "applied_jobs" and [(a.company, a.title) for a in apps] == [("Co0", "Job 0"), ("Co1", "Job 1"), ("Co2", "Job 2")]
    assert [r["Status"] for r in main.latest_rows()] == ["SUBMITTED"] * 3 + ["APPROVED_UNCONFIRMED"]


def test_saved_or_recommended_jobs_are_never_taken_for_applied_ones(sandbox, sync):
    log(sandbox, {2: "APPROVED_UNCONFIRMED"})
    assert sync(html(card(2) + card(3)))[0] == "other_page"                        # nothing says that these were applied to
    assert main.latest_rows()[0]["Status"] == "APPROVED_UNCONFIRMED"
    result, apps, _ = sync(html(card(2, "Applied on Dec 23") + card(3) + card(4)))   # only one card says so
    assert result == "applied_jobs" and [a.title for a in apps] == ["Job 2"]


@pytest.mark.parametrize("control", ["<button aria-label='Go to next page' onclick='go()'>&gt;</button>", "<button onclick='go()'>2</button>"])
def test_all_pages_are_read(sandbox, sync, control):
    log(sandbox, {0: "SUBMITTED", 1: "SUBMITTED", 2: "SUBMITTED"})
    second = json.dumps(card(1, "Applied on Dec 22"))
    page = html(card(0, "Applied today") + control).replace("<script>", f"<script>function go() {{ document.querySelector('ul').innerHTML = {second}; }}", 1)
    result, apps, note = sync(page)
    assert result == "applied_jobs" and [a.title for a in apps] == ["Job 0", "Job 1"]
    assert "2 of 3 applied jobs read from 2 page(s)" in note


def test_a_list_of_known_applications_is_kept_whole(sandbox, sync):
    """Dice writes "Applied" on only a few cards of the applied list."""
    log(sandbox, {i: "SUBMITTED" for i in range(4)})
    apps = sync(html(card(0, "Applied Dec 23") + card(1) + card(2) + card(3)))[1]
    assert len(apps) == 4


@pytest.mark.parametrize("header, shows", [("<p>Applied on Dec 23</p>", "applied"), ("<button>Easy apply</button>", "open, shows Apply"),
                                           ("<h1>Job Not Found</h1>", "closed"), ("<p>hi</p>", "can't tell")])
def test_unseen_says_what_dice_shows(sandbox, sync, monkeypatch, capsys, header, shows):
    log(sandbox, {0: "SUBMITTED", 1: "SUBMITTED", 2: "BLOCKED"})
    portals.merge_apps("dice", [portals.PortalApplication(company="Co1", title="Job 1", location="", date_applied="", status="Applied",
                                                          url=f"https://www.dice.com/job-detail/{ids[1]}")])
    assert [i for i, _ in portals.unseen_on_dice()] == [ids[0]]
    body = f"<body>{header}<h2>Job Details</h2><p>Applied\nJob has been filled, you have applied</p></body>"
    monkeypatch.setattr(portals, "sync_dice", lambda context: dice_applied.job_page(context.new_page(), ids[0]))
    assert sync(body) == shows


def test_other_pages(sandbox, sync):
    assert sync("<p>hi</p>")[0] == "other_page"
    assert "no Applied tab" in (sandbox / "logs" / "dice_applied.log").read_text()
    assert sync("<p>Log in</p>", redirect="/dashboard/login")[0] == "login_required"
    assert sync(html("<p>Nothing yet</p>"))[0] == "no_applications"


# ---- after a run -------------------------------------------------------------------------
@pytest.fixture
def after(sandbox, monkeypatch):
    def go(result="applied_jobs", code=0, confirm=(), fail=None, started=None):
        def fake(cmd, **kw):
            assert cmd[-3:] == ["sync", "--portal", "dice"] and kw["timeout"] == main.SYNC_SECONDS
            if fail:
                raise fail
            dice_applied.confirm_unconfirmed({ids[i] for i in confirm})
            portals.merge_apps("dice", [portals.PortalApplication(company=f"Co{i}", title=f"Job {i}", location="", date_applied="", status="Applied",
                                                                  url=f"https://www.dice.com/job-detail/{ids[i]}") for i in confirm])
            portals.save_state("dice", result, 7, "")
            return types.SimpleNamespace(returncode=code, stdout="out")
        monkeypatch.setattr(main.subprocess, "run", fake)
        monkeypatch.setattr(main, "close_profile_browser", lambda: True)
        return main.sync_dice_after_run(started or datetime.now() - timedelta(minutes=5))
    return go


def test_sync_after_a_run_updates_its_result(sandbox, after):
    log(sandbox, {1: "APPROVED_UNCONFIRMED", 2: "APPROVED_UNCONFIRMED"})
    main.RUN_COUNTS["APPROVED_UNCONFIRMED"] = 2
    lines = after(confirm=[1])
    assert lines[0].startswith("1 applications confirmed") and lines[1].startswith("1 unconfirmed") and "1 unconfirmed" in lines[2]
    assert main.RUN_COUNTS["SUBMITTED"] == main.RUN_COUNTS["APPROVED_UNCONFIRMED"] == 1


def test_a_sync_that_fails_costs_nothing(sandbox, after):
    assert after() == []   # nothing was sent on Dice: no sync
    main.LAST_DICE.append(1.0)
    for fail in (subprocess.TimeoutExpired("x", 1), OSError("x"), KeyboardInterrupt()):
        assert "could not be read" in after(fail=fail)[0]
    assert "could not be read" in after(code=2)[0] and "could not be read" in after("other_page")[0]
    assert "SIGNED YOU OUT" in after("login_required")[0]
    assert "took too long" in after(started=datetime.now() - timedelta(hours=5.5))[0]


def test_unattended_run_syncs_before_the_report_and_keeps_its_exit_code(sandbox, monkeypatch):
    order = []
    async def run(args):
        return 2
    monkeypatch.setattr(main, "run", run)
    monkeypatch.setattr(main, "sync_dice_after_run", lambda started: order.append("sync") or ["Dice lists 7 applied jobs."])
    monkeypatch.setattr("mailer.email_results", lambda *a: order.append(a[-1]))
    monkeypatch.setattr("sys.argv", ["main.py", "--auto", "--email"])
    with pytest.raises(SystemExit) as stop:
        main.main()
    assert stop.value.code == 2 and order == ["sync", ["Dice lists 7 applied jobs."]]
