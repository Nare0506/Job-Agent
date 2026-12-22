"""dice_form.py against made-up copies of Dice's form, in a real browser when one is installed."""

import asyncio
import os
from pathlib import Path

import pytest

import dice_form
from conftest import make_job

JOB = "b693c5c1-4035-44be-8ed2-a22b83686155"
URL = f"https://www.dice.com/job-applications/{JOB}/wizard"

RESUME = """<h1>Step 1 of 2</h1><p>Resume</p><p id=name>Old_Resume.pdf</p>
<button onclick="f.click()">Replace</button><input type=file id=f style="display:none"
 onchange="document.getElementById('name').textContent = this.files[0].name">
<button onclick="go(1)">Next</button>"""
QUESTIONS = """<h1>Step 2 of 3</h1>
<label>Years with Kubernetes?* <input id=years required></label>
<fieldset><legend>Authorized to work in the US?</legend>
 <label><input type=radio name=a value=1>Yes</label><label><input type=radio name=a value=0>No</label></fieldset>
<label>Work type <select><option value="">Choose</option><option value=w>W2</option><option value=c>C2C</option></select></label>
<label><input type=checkbox> Send me job alerts</label>
<button onclick="go(2)">Next</button>"""
REVIEW = """<h1>Review</h1><button onclick="sent.push([...document.querySelectorAll('p')].length); go(3)">Submit</button>"""
DONE = "<h1>Application submitted</h1><p>Good luck!</p>"


def site(*steps):
    import json
    return f"""<html><body><header><input placeholder="Search jobs"></header><main></main><script>
const steps = {json.dumps(steps)}; window.sent = []; window.kept = {{}};
function go(n) {{ for (const e of document.querySelectorAll('main input, main select'))
    if (e.type !== 'file') kept[(e.closest('label') || e).innerText.trim() + '|' + e.type] = e.type === 'radio' || e.type === 'checkbox' ? e.checked : e.value;
  document.querySelector('main').innerHTML = steps[n]; }}
setTimeout(() => go(0), 300);
</script></body></html>"""


@pytest.fixture
def walk(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(dice_form, "WAIT_MS", 2000)
    monkeypatch.setattr(dice_form, "CONFIRM_SECONDS", 4)
    monkeypatch.setattr(dice_form, "LOG_FILE", tmp_path / "logs" / "dice_form.log")
    resume, cover = tmp_path / "Jane_Doe_Resume.pdf", tmp_path / "Jane_Doe_Cover_Letter.pdf"
    resume.write_bytes(b"%PDF-1.4")
    cover.write_bytes(b"%PDF-1.4")
    asked = []
    replies = {"Years with Kubernetes?*": "6\n(confidence: high; resume)", "Authorized to work in the US?": "Yes",
               "Work type": "C2C"}

    def answer(question, options, kind):
        asked.append((question, options))
        return replies.get(question, "NO ANSWER (x)")

    def go(html, approve=True, url=URL):
        async def run():
            async with playwright.async_playwright() as p:
                try:
                    browser = await p.chromium.launch(executable_path=os.environ.get("TEST_CHROMIUM") or None)
                except Exception as exc:
                    pytest.skip(f"no browser: {str(exc).splitlines()[0]}")
                page = await browser.new_page()

                async def serve(route):
                    await route.fulfill(body=html, content_type="text/html")

                await page.route("**/*", serve)
                result = await dice_form.walk(page, url, resume, cover, answer, lambda s: approve)
                state = await page.evaluate("() => ({sent: (window.sent || []).length, kept: window.kept || {}})")
                await browser.close()
                return result, state
        return asyncio.run(run())

    go.asked = asked
    return go


def test_only_dice_jobs_have_a_form_address():
    page = f"https://www.dice.com/job-detail/{JOB}"
    assert dice_form.form_url(make_job(url=page, apply_url=page)) == URL
    assert dice_form.form_url(make_job(url="https://indeed.com/1", apply_url="https://acme.com")) == ""


def test_two_step_form_is_submitted_with_the_new_resume(walk):
    result, state = walk(site(RESUME, REVIEW, "", DONE))
    assert result[0] == "SUBMITTED" and state["sent"] == 1 and walk.asked == []


def test_questions_are_answered(walk):
    result, state = walk(site(RESUME, QUESTIONS, REVIEW, DONE))
    assert result[0] == "SUBMITTED"
    assert walk.asked == [("Years with Kubernetes?*", ""), ("Authorized to work in the US?", "Yes | No"), ("Work type", "W2 | C2C")]
    kept = state["kept"]
    assert kept["Years with Kubernetes?*|text"] == "6" and kept["Yes|radio"] is True and kept["Send me job alerts|checkbox"] is False


@pytest.mark.parametrize("steps", [
    (RESUME.replace("textContent = this.files[0].name", "x = 1"), REVIEW, "", DONE),     # the upload didn't take
    (RESUME, QUESTIONS.replace("Years with Kubernetes?", "Name of your dog?"), REVIEW, DONE),  # no answer
    (RESUME, "<div role=combobox aria-required=true aria-label=Visa tabindex=0>Pick</div><button onclick='go(2)'>Next</button>", REVIEW, DONE),
    (REVIEW, "", "", DONE),                                                               # no place for the resume
    (RESUME.replace("go(1)", ""), REVIEW, "", DONE),                                      # Next does nothing
])
def test_anything_unknown_is_left_to_the_browser_agent_before_submit(walk, steps):
    result, state = walk(site(*steps))
    assert result is None and state["sent"] == 0
    assert "buttons" in dice_form.LOG_FILE.read_text()


def test_not_approved_is_not_sent(walk):
    result, state = walk(site(RESUME, REVIEW, "", DONE), approve=False)
    assert result[0] == "NOT_SUBMITTED" and state["sent"] == 0


def test_submit_without_confirmation_is_never_handed_over(walk):
    html = site(RESUME, REVIEW, "", "<p>Hmm</p>")
    result, state = walk(html)
    assert result[0] == "APPROVED_UNCONFIRMED" and state["sent"] == 1


@pytest.mark.parametrize("text,status", [("You've already applied to this job", "ALREADY_APPLIED"),
                                         ("This job is no longer accepting applications", "JOB_CLOSED")])
def test_applied_and_closed_jobs(walk, text, status):
    assert walk(site(f"<p>{text}</p>"))[0][0] == status


def test_login_page(walk):
    assert walk("<main>Log in</main>", url="https://www.dice.com/dashboard/login")[0][0] == "LOGIN_REQUIRED"
