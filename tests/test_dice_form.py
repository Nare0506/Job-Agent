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

    def go(html, approve=True, url=URL, cover=cover):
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
                result = await dice_form.walk(page, url, resume, cover, answer, approve if callable(approve) else lambda s: approve)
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


# As on the real form on Dec 22: it opens on the review page, filled in from the Dice account.
STEP = "<button aria-label='Set application wizard to step {}' onclick='go({})'></button>"
PREFILLED = ("<h1>Review your application</h1><h3>Resume *</h3>" + STEP.format("resume", 1) + "<p id=name>Old_Resume.pdf</p>"
             "<h3>Cover Letter</h3>" + STEP.format("cover letter", 2) + "<h3>Work Authorization *</h3><p>US</p>"
             "<button>Back</button><button onclick='sent.push(1); go(4)'>Submit</button>")
FILE_STEP = """<h1>{0}</h1><p id=file></p><input type=file id=f style="display:none"
 onchange="window.{1} = this.files[0].name; document.getElementById('file').textContent = {1}">{2}<button onclick="go({3})">Next</button>"""
BUTTON = "<button onclick='f.click()'>Replace</button>"
MENU = """<button aria-label="File options" onclick="m.style.display='block'"></button>
<div role=menu id=m style="display:none"><div role=menuitem onclick="f.click()">Replace</div></div>"""
AFTER = PREFILLED.replace("Old_Resume.pdf", "Jane_Doe_Resume.pdf")


@pytest.mark.parametrize("control", [BUTTON, MENU, ""])
@pytest.mark.parametrize("after_resume", [2, 3])   # Next goes to the cover letter, or straight back to the review
def test_form_that_opens_on_the_review_page_gets_the_new_resume(walk, control, after_resume):
    steps = (PREFILLED, FILE_STEP.format("Resume", "resume", control, after_resume),
             FILE_STEP.format("Cover Letter", "cover", control, 3), AFTER, DONE)
    result, state = walk(site(*steps))
    assert result == ("SUBMITTED", "Dice confirmed the application (cover letter added)") and state["sent"] == 1


def test_cover_letter_that_cannot_be_added_does_not_stop_the_application(walk):
    steps = (PREFILLED, FILE_STEP.format("Resume", "resume", BUTTON, 3), "<h1>Cover Letter</h1><button onclick='go(3)'>Next</button>",
             AFTER, DONE)
    result, state = walk(site(*steps))
    assert result[0] == "SUBMITTED" and "without a cover letter" in result[1] and state["sent"] == 1


def test_page_that_is_stuck_does_not_hold_up_the_run(walk, monkeypatch):
    monkeypatch.setattr(dice_form, "READ_SECONDS", 1)
    stuck = "<h1>Step</h1><button onclick='setTimeout(() => { while (Date.now() < start + 6000); }, 50); start = Date.now()'>Next</button>"
    result, _ = walk(site(RESUME, stuck, "", DONE).replace("<main>", "<script>let start = 0</script><main>"))
    assert result is None


def test_slow_resume_step_is_waited_for(walk):
    late = FILE_STEP.format("Resume", "resume", "<span id=s></span>", 3).replace("<input type=file", "<input hidden type=text")
    html = site(PREFILLED, late, FILE_STEP.format("Cover Letter", "cover", BUTTON, 3), AFTER, DONE).replace("setTimeout(() => go(0), 300);", """setTimeout(() => go(0), 300);
const step = go; go = n => { step(n); if (n === 1) setTimeout(() => { const f = document.getElementById('f'); f.type = 'file'; }, 700); };""")
    result, state = walk(html)
    assert result[0] == "SUBMITTED" and state["sent"] == 1


def test_without_a_cover_letter_its_step_is_not_opened(walk):
    steps = (PREFILLED, FILE_STEP.format("Resume", "resume", BUTTON, 3), "", AFTER, DONE)
    result, state = walk(site(*steps), cover=None)
    assert result[0] == "SUBMITTED" and "without a cover letter" in result[1] and state["sent"] == 1


def test_old_resume_on_the_review_page_is_never_sent(walk):
    steps = (PREFILLED, FILE_STEP.format("Resume", "resume", BUTTON, 3), "", PREFILLED, DONE)
    result, state = walk(site(*steps))
    assert result is None and state["sent"] == 0


def test_submit_clicked_by_hand_during_the_question(walk):
    html = site(RESUME, REVIEW, "", DONE).replace("setTimeout(() => go(0), 300);",
        "setTimeout(() => go(0), 300); const step = go; go = n => { step(n); if (n === 1) setTimeout(() => { sent.push(1); go(3); }, 3000); };")
    import time
    result, state = walk(html, approve=lambda s: time.sleep(4) or True)
    assert result[0] == "SUBMITTED" and "yourself" in result[1] and state["sent"] == 1


def test_trouble_while_closing_does_not_hide_the_result(monkeypatch):
    class Context:
        async def close(self):
            raise RuntimeError("Target closed")

    asyncio.run(dice_form._close(Context()))


def test_application_that_dice_lists_afterwards_counts_as_submitted(walk):
    html = site(RESUME, REVIEW, "", "<p>Hmm</p>").replace("setTimeout(() => go(0), 300);", """
if (localStorage.sent) document.querySelector('main').innerHTML = "<p>You've already applied to this job</p>"; else setTimeout(() => go(0), 300);
const step = go; go = n => { step(n); if (n === 3) localStorage.sent = 1; };""")
    result, _ = walk(html)
    assert result[0] == "SUBMITTED" and "lists" in result[1]


def test_dice_asking_for_a_break_is_not_a_submission(walk):
    review = REVIEW.replace("go(3)", "document.body.insertAdjacentHTML('beforeend', '<div role=dialog><h2>Take a short break from applying</h2></div>')")
    result, state = walk(site(RESUME, review, "", DONE))
    assert result[0] == "DICE_BREAK" and state["sent"] == 1   # Submit was clicked once and not again
    assert "short break" in dice_form.LOG_FILE.read_text()


def test_what_dice_says_after_submit_is_noted(walk):
    result, _ = walk(site(RESUME, REVIEW, "", "<div role=alert>Daily limit reached</div><button>Submit</button>"))
    assert result[0] == "APPROVED_UNCONFIRMED" and "Daily limit reached" in dice_form.LOG_FILE.read_text()


def test_not_approved_is_not_sent(walk):
    result, state = walk(site(RESUME, REVIEW, "", DONE), approve=False)
    assert result[0] == "NOT_SUBMITTED" and state["sent"] == 0


def test_submit_without_confirmation_is_never_handed_over(walk):
    html = site(RESUME, REVIEW, "", "<p>Hmm</p>")
    result, state = walk(html)
    assert result[0] == "APPROVED_UNCONFIRMED" and state["sent"] == 0   # the form was opened again, only to look at it


@pytest.mark.parametrize("text,status", [("You've already applied to this job", "ALREADY_APPLIED"),
                                         ("This job is no longer accepting applications", "JOB_CLOSED")])
def test_applied_and_closed_jobs(walk, text, status):
    assert walk(site(f"<p>{text}</p>"))[0][0] == status


def test_login_page(walk):
    assert walk("<main>Log in</main>", url="https://www.dice.com/dashboard/login")[0][0] == "LOGIN_REQUIRED"
