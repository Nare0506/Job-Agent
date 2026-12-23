"""
dice_form.py - Fills in Dice's own application form without AI requests.

Dice's form is short: resume and cover letter, sometimes a page of questions, then Submit. When the Dice
account already has everything, the form opens on its last page, "Review your application", with the account's
resume; the script then goes back to the resume step first. It takes a minute or two, where the browser agent needs dozens of Gemini requests. Questions go to answers.py,
which reuses the answers it has saved.

The script only goes on while it recognises everything on the page. If it doesn't, it stops BEFORE Submit,
writes the form's labels and buttons to logs/dice_form.log (never your answers) and returns None, and the
browser agent takes over. Once Submit was clicked it never hands over, so nothing is sent twice.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from scraper import Job

logger = logging.getLogger(__name__)

LOG_FILE = Path(__file__).resolve().parent / "logs" / "dice_form.log"
FORM_URL = "https://www.dice.com/job-applications/{}/wizard"
_JOB_ID = re.compile(r"dice\.com/job-detail/([0-9a-f-]{36})", re.I)

DONE = re.compile(r"application (?:has been |was |is )?(?:successfully )?(?:submitted|sent|received)|"
                  r"thank(?:s| you) for (?:applying|your application)|successfully applied", re.I)
SENT_URL = re.compile(r"/job-applications/[^?#]*/(?:success|submitted|confirmation|complete)\b", re.I)
ALREADY = re.compile(r"you(?:'ve|’ve| have)? already applied|already applied (?:to|for) this|you applied (?:on|to)\b", re.I)
BREAK = re.compile(r"take a (?:short )?break from applying", re.I)   # Dice's own limit on the pace
CLOSED = re.compile(r"no longer (?:accepting|available|active)|job (?:has )?(?:expired|been closed|is closed)|position (?:has been )?filled", re.I)
SUBMIT = re.compile(r"^\s*submit(?: (?:my |your )?application)?\s*$", re.I)
NEXT = re.compile(r"^\s*(?:next|continue|save (?:and|&) continue|review)\s*$", re.I)
SAVE = re.compile(r"^\s*(?:save|save changes|done|update)\s*$", re.I)
REPLACE = re.compile(r"^\s*(?:replace|change|upload|(?:replace|change|upload|add|attach) (?:an? |your |the )?(?:new |different |another )?(?:resume|file))\s*$", re.I)
FILE_MENU = re.compile(r"^\s*(?:more|options|(?:more|file|resume|document) (?:options|actions|menu))\s*$", re.I)
RESUME_STEP = re.compile(r"\bstep (?:to )?resume\s*$|^\s*edit resume\s*$", re.I)
COVER_STEP = re.compile(r"\bstep (?:to )?cover letter\s*$|^\s*edit cover letter\s*$", re.I)
FILE_NAME = re.compile(r"\.(?:pdf|docx?|rtf)\b", re.I)
UPLOAD_COVER = re.compile(r"(?:upload|add|attach|replace).{0,12}cover letter", re.I)

MAX_PAGES = 14
WAIT_MS = 60_000        # the free server is slow, so waits are long
READ_SECONDS = 90
CLOSE_SECONDS = 60
OPEN_MS = 300_000        # a small server that is out of memory or CPU credits can need minutes to open Chrome
CONFIRM_SECONDS = 90

# Every question on the page with its label. Each field gets a data-ja number so it can be found again.
_FIELDS_JS = r"""() => {
  const root = document.querySelector('main') || document.body, out = [], groups = {};
  const text = e => (e ? e.innerText || e.textContent || '' : '').replace(/\s+/g, ' ').trim();
  const shown = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
                       return r.width > 0 && r.height > 0 && s.visibility !== 'hidden'; };
  const own = l => { const c = l.cloneNode(true); c.querySelectorAll('select, input, textarea, button').forEach(x => x.remove()); return text(c); };
  const label = e => [...(e.labels || [])].map(own).join(' ')
      || (e.getAttribute('aria-labelledby') || '').split(/\s+/).map(i => i && text(document.getElementById(i))).filter(Boolean).join(' ')
      || e.getAttribute('aria-label') || e.placeholder || '';
  let n = 0;
  for (const e of root.querySelectorAll('input, select, textarea, [role=combobox], [contenteditable=true]')) {
    if (e.closest('header, nav, footer') || ['hidden', 'file', 'search', 'submit', 'button'].includes(e.type)) continue;
    const choice = e.type === 'radio' || e.type === 'checkbox';
    if (!shown(e) && !(choice && shown(e.closest('label') || e.parentElement))) continue;
    e.dataset.ja = String(n++);
    if (e.type === 'radio') {
      const box = e.closest('fieldset, [role=radiogroup]'), key = e.name || (box && text(box)) || e.dataset.ja;
      const q = box ? (text(box.querySelector('legend')) || label(box)) : '';
      const g = groups[key] ||= (out.push({kind: 'radio', label: q, required: false, filled: false, options: []}), out[out.length - 1]);
      g.options.push([label(e), e.dataset.ja]); g.filled ||= e.checked;
      continue;
    }
    const native = ['INPUT', 'SELECT', 'TEXTAREA'].includes(e.tagName) && e.getAttribute('role') !== 'combobox';
    out.push({kind: !native ? 'unknown' : e.type === 'checkbox' ? 'checkbox' : e.tagName === 'SELECT' ? 'select' : 'text',
              id: e.dataset.ja, label: label(e), required: e.required || e.getAttribute('aria-required') === 'true',
              filled: e.type === 'checkbox' ? e.checked : native && !!e.value,
              options: e.tagName === 'SELECT' ? [...e.options].filter(o => o.value).map(o => [text(o), o.value]) : []});
  }
  return out;
}"""


class NotRecognised(Exception):
    """Something on the form this script doesn't know. The browser agent takes over."""


BREAK_NOTE = 'DICE_BREAK: Dice says "Take a short break from applying", so this application was not sent'


class BrowserNotOpened(Exception):
    """Chrome didn't start, so nothing was filled in or sent."""


def form_url(job: Job) -> str:
    match = _JOB_ID.search(job.apply_url) or _JOB_ID.search(job.url)
    return FORM_URL.format(match.group(1)) if match else ""


def _plain(answer: str) -> str:
    """AnswerDesk adds a line "(confidence: ...)" for the browser agent."""
    lines = answer.strip().splitlines()
    if lines and lines[-1].startswith("(confidence:"):
        lines.pop()
    return "\n".join(lines).strip()


async def _read(page, script: str):
    """page.evaluate has no time limit of its own, and a page that is stuck would hold up the whole run."""
    return await asyncio.wait_for(page.evaluate(script), READ_SECONDS)


async def _text(page) -> str:
    return re.sub(r"\s+", " ", await _read(page, "() => (document.querySelector('main') || document.body).innerText || ''"))


async def _on_break(page) -> bool:
    return bool(BREAK.search(await _read(page, "() => document.body.innerText || ''")))


async def _button(page, pattern: re.Pattern):
    for role in ("button", "link", "menuitem"):
        for item in await page.get_by_role(role, name=pattern).all():
            if await item.is_visible() and await item.is_enabled():
                return item
    return None


async def _upload(page, pattern: re.Pattern, pdf: Path) -> bool:
    """Give the file to the control that `pattern` names. False if there is no such control."""
    button = await _button(page, pattern)
    if button is None:
        return False
    try:
        async with page.expect_file_chooser(timeout=min(WAIT_MS, 15_000)) as chooser:
            await button.click()
        await (await chooser.value).set_files(str(pdf))
        return True
    except Exception:
        pass   # the button opened a panel with a file box instead
    boxes = page.locator("input[type=file]")
    if await boxes.count() == 1:
        await boxes.first.set_input_files(str(pdf))
        return True
    raise NotRecognised(f"no single file box behind the button {pattern.pattern[:30]!r}")


async def _add_resume(page, pdf: Path) -> bool:
    """Upload the tailored resume, replacing the one Dice preselects. False if this page has no resume part."""
    text = await _text(page)
    boxes = page.locator("input[type=file]")
    done = await _upload(page, REPLACE, pdf)
    if not done and await _button(page, SUBMIT) is None and (menu := await _button(page, FILE_MENU)):
        await menu.click()   # "Replace" can be in the file's menu
        await page.wait_for_timeout(500)
        done = await _upload(page, REPLACE, pdf)
    if not done and await boxes.count() == 1 and "resume" in text.lower():
        await boxes.first.set_input_files(str(pdf))
        done = True
    if done:
        try:
            await page.get_by_text(pdf.name).first.wait_for(timeout=WAIT_MS)
        except Exception:
            raise NotRecognised("the uploaded resume's name did not show up") from None
        await page.wait_for_timeout(1500)
    return done


async def _add_cover(page, pdf: Path, same_page: bool) -> bool:
    """Upload the cover letter. False if this page has no place for it."""
    done = await _upload(page, UPLOAD_COVER, pdf)
    if not done and not same_page:   # on the resume's own page a lone file box is the resume's
        titles = " ".join(await page.locator("h1, h2, h3, legend").all_inner_texts())
        if re.search(r"cover letter", titles, re.I) and await _button(page, SUBMIT) is None:
            boxes = page.locator("input[type=file]")
            done = await _upload(page, REPLACE, pdf)
            if not done and await boxes.count() == 1:
                await boxes.first.set_input_files(str(pdf))
                done = True
    if done:
        await page.get_by_text(pdf.name).first.wait_for(timeout=WAIT_MS)
        await page.wait_for_timeout(1500)
    return done


async def _wait_for(page, ms: int, *patterns: re.Pattern):
    """The first of these buttons to show up, or None."""
    for _ in range(max(1, ms // 500)):
        for pattern in patterns:
            if (button := await _button(page, pattern)):
                return button
        if REPLACE in patterns and await page.locator("input[type=file]").count():
            return None
        await page.wait_for_timeout(500)
    return None


async def _open_step(page, pattern: re.Pattern) -> bool:
    """From the review page, go back to one step. False if there is no button for it."""
    button = await _wait_for(page, WAIT_MS // 4, pattern)
    if button is None:
        return False
    before = await _text(page)
    await button.click()
    if not await _changed(page, before):
        raise NotRecognised("the button for a step did not open it")
    return True


async def _fill(page, field: dict, answer: Callable[[str, str, str], str]) -> None:
    kind, label = field["kind"], field["label"].strip()
    if field["filled"]:
        return
    if kind == "unknown" or not label or (kind == "radio" and any(not o for o, _ in field["options"])):
        if field["required"] or kind == "radio":
            raise NotRecognised(f"a {kind} field: {label or 'no label'}")
        return
    if kind == "checkbox" and not field["required"]:
        return
    names = [o for o, _ in field["options"]] or (["Yes", "No"] if kind == "checkbox" else [])
    value = _plain(answer(label, " | ".join(names), kind))
    if not value or value.startswith("NO ANSWER"):
        if field["required"]:
            raise NotRecognised(f"no answer for: {label}")
        return
    if kind == "text":
        await page.locator(f"[data-ja='{field['id']}']").fill(value)
        return
    match = next((v for o, v in field["options"] if o.casefold() == value.casefold()), None)
    if kind == "checkbox":
        if value.casefold() != "yes":
            raise NotRecognised(f"a required box we don't agree to: {label}")
        await page.locator(f"[data-ja='{field['id']}']").check(force=True)
    elif match is None:
        raise NotRecognised(f"the answer isn't one of the options for: {label}")
    elif kind == "select":
        await page.locator(f"[data-ja='{field['id']}']").select_option(match)
    else:
        await page.locator(f"[data-ja='{match}']").check(force=True)


async def _snapshot(page) -> str:
    """The page's headings, labels and buttons, never what is filled in."""
    fields = [{k: f[k] for k in ("kind", "label", "required")} | {"options": [o for o, _ in f["options"]][:12]}
              for f in await _read(page, _FIELDS_JS)]
    parts = await _read(page, """() => { const r = document.querySelector('main') || document.body;
        const t = s => [...r.querySelectorAll(s)].map(e => ((e.innerText || '').trim() || e.getAttribute('aria-label') || e.title
            || '<' + e.tagName.toLowerCase() + ' ' + (e.id || e.dataset.testid || e.className || 'no name') + '>').slice(0, 80));
        const said = [...document.querySelectorAll('[role=alert], [role=status], [role=alertdialog], [role=dialog], [aria-invalid=true], [class*=error i], [class*=toast i]')]
            .map(e => (e.innerText || e.getAttribute('aria-label') || '').trim().slice(0, 200)).filter(Boolean).slice(0, 8);
        return {messages: said, headings: t('h1,h2,h3,h4,legend'), buttons: t('button,a,[role=button],[role=menuitem]').slice(0, 40),
                files: [...document.querySelectorAll('input[type=file]')].map(e => e.id + '|' + e.name + '|' + e.accept)}; }""")
    return f"  page: {page.url.split('?')[0]}\n  {parts}\n  fields: {fields}\n"


async def _describe(page, reason: str, passed: list[str] = ()) -> None:
    """Note a form this script doesn't know, so that it can learn it."""
    try:
        now = await _snapshot(page)
        LOG_FILE.parent.mkdir(exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M} {reason}\n" + "".join(p for p in passed if p != now) + now)
    except Exception as exc:
        logger.debug("Could not describe the form: %s", exc)


async def walk(page, url: str, resume_pdf: Path, cover_pdf: Path | None, answer: Callable[[str, str, str], str],
               approve: Callable[[str], bool]) -> tuple[str, str] | None:
    """Fill in and submit one form. Returns (status, notes), or None when the browser agent should do it."""
    clicked = False
    passed: list[str] = []   # pages without a place for the resume
    page.set_default_timeout(WAIT_MS)
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=120_000)
        resume_added = resume_opened = cover_added = cover_opened = False
        cover_failed = cover_pdf is None   # no cover letter to add
        for _ in range(MAX_PAGES):
            await _settle(page)
            text = await _text(page)
            if re.search(r"/login|/signin|/register", page.url):
                return "LOGIN_REQUIRED", "Dice asks you to log in. Log in to Dice again (dashboard: Log in to job sites)."
            if await _on_break(page):
                return "DICE_BREAK", BREAK_NOTE
            if ALREADY.search(text):
                return "ALREADY_APPLIED", "ALREADY_APPLIED: Dice says you applied to this job before"
            if CLOSED.search(text):
                return "JOB_CLOSED", "Dice says the job is closed"
            if "/job-applications/" not in page.url:
                raise NotRecognised("the application opens on another page")
            same_page = not resume_added
            if not resume_added:
                resume_added = await _add_resume(page, resume_pdf)
                if not resume_added:
                    passed.append(await _snapshot(page))   # noted only if the form is handed over
                    if await _button(page, SUBMIT) and not resume_opened:
                        resume_opened = True
                        if await _open_step(page, RESUME_STEP):
                            await _wait_for(page, WAIT_MS // 2, REPLACE, FILE_MENU)
                            continue
            if resume_added and not cover_added and not cover_failed:
                try:
                    cover_added = await _add_cover(page, cover_pdf, same_page)
                except Exception as exc:   # the cover letter is optional, so go on without it
                    cover_failed = True
                    await _describe(page, f"cover letter not added: {type(exc).__name__}")
                if cover_opened and not cover_added and not cover_failed and await _button(page, SUBMIT) is None:
                    cover_failed = True
                    await _describe(page, "cover letter not added: no place for it on its step")
            for field in await _read(page, _FIELDS_JS):
                await _fill(page, field, answer)
            submit = await _button(page, SUBMIT)
            if submit is None:
                button = await _button(page, NEXT) or await _button(page, SAVE)
                if button is None:
                    raise NotRecognised("no Next or Submit button")
                before = await _text(page)
                await button.click()
                if not await _changed(page, before):
                    raise NotRecognised("Next did not open the next page")
                continue
            if not resume_added:
                raise NotRecognised("Submit came before a place for the resume")
            if not cover_added and not cover_failed and not cover_opened:
                cover_opened = True
                if await _open_step(page, COVER_STEP):
                    await _wait_for(page, WAIT_MS // 2, UPLOAD_COVER, REPLACE)
                    continue
            text = await _text(page)
            if FILE_NAME.search(text) and resume_pdf.name not in text:
                raise NotRecognised("the review page shows another resume")
            if not cover_added and re.search(r"cover letter\s*\*", text, re.I):
                raise NotRecognised("the cover letter is required and could not be added")
            note = "cover letter added" if cover_added else "without a cover letter"
            approved = approve(f"Dice form filled in with {resume_pdf.name}" + f" ({note})")
            if DONE.search(await _text(page)):   # Submit was clicked in the window during the question
                return "SUBMITTED", f"You clicked Submit yourself, and Dice confirmed the application ({note})"
            if not approved:
                return "NOT_SUBMITTED", "You did not approve it"
            clicked = True
            await submit.click()
            end = time.monotonic() + CONFIRM_SECONDS
            while time.monotonic() < end:
                await page.wait_for_timeout(1000)
                try:
                    if DONE.search(await _text(page)) or SENT_URL.search(page.url):
                        return "SUBMITTED", f"Dice confirmed the application ({note})"
                    if await _on_break(page):   # shown instead of sending it: the form is still there
                        await _describe(page, "Dice asks for a break from applying")
                        return "DICE_BREAK", BREAK_NOTE
                except Exception:   # the page is changing
                    continue
            await _describe(page, "no confirmation after Submit")
            await page.goto(url, wait_until="domcontentloaded", timeout=120_000)   # only looks: Submit isn't clicked again
            await _settle(page)
            if ALREADY.search(await _text(page)):
                return "SUBMITTED", f"Dice lists the job as applied to ({note})"
            await _describe(page, "the same form, opened again after Submit")
            return "APPROVED_UNCONFIRMED", "Submit was clicked on Dice, but no confirmation showed up: check it by hand."
        raise NotRecognised(f"more than {MAX_PAGES} pages")
    except Exception as exc:
        if clicked:
            return "APPROVED_UNCONFIRMED", f"Submit was clicked on Dice, then: {type(exc).__name__}. Check it by hand."
        reason = str(exc) if isinstance(exc, NotRecognised) else f"{type(exc).__name__}: {str(exc).splitlines()[0][:150] if str(exc) else ''}"
        print(f"   Dice's form needs the browser agent ({reason})", flush=True)
        await _describe(page, reason, passed)
        return None


async def _settle(page) -> None:
    """Wait until the form has drawn its buttons (the page loads empty and fills itself in)."""
    try:
        await page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass
    for _ in range(WAIT_MS // 500):
        if await _button(page, SUBMIT) or await _button(page, NEXT) or await _button(page, SAVE) or "/job-applications/" not in page.url:
            return
        text = await _text(page)
        if ALREADY.search(text) or CLOSED.search(text):
            return
        await page.wait_for_timeout(500)


async def _changed(page, before: str) -> bool:
    end = time.monotonic() + WAIT_MS / 1000
    while time.monotonic() < end:
        await page.wait_for_timeout(500)
        try:
            if await _text(page) != before:
                await page.wait_for_timeout(1000)
                return True
        except Exception:
            continue
    return False


async def apply_on_dice(job: Job, resume_pdf: Path, cover_pdf: Path | None, answer, approve, profile: Path, executable: str,
                        headless: bool, light: bool = False) -> tuple[str, str] | None:
    """Open the saved browser profile and walk through the job's Dice form. light: don't load pictures, for runs
    that nobody watches (a small server needs much less memory and time then)."""
    url = form_url(job)
    if not url:
        return None
    from playwright.async_api import async_playwright

    print("   Filling in Dice's form (no AI requests except for new questions)", flush=True)
    result = None
    async with async_playwright() as p:
        try:
            context = await p.chromium.launch_persistent_context(
                str(profile), executable_path=executable, headless=headless, no_viewport=True, timeout=OPEN_MS,
                args=["--no-first-run", "--no-default-browser-check",
                      *(["--blink-settings=imagesEnabled=false"] if light else []),
                      *(["--disable-dev-shm-usage", "--disable-gpu"] if sys.platform.startswith("linux") else [])])
        except Exception as exc:
            raise BrowserNotOpened(str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__) from exc
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            result = await walk(page, url, resume_pdf, cover_pdf, answer, approve)
        finally:
            await _close(context)
        return result


async def _close(context) -> None:
    """Trouble while closing must never hide the result: the job would be applied to a second time."""
    try:
        await asyncio.wait_for(context.close(), CLOSE_SECONDS)
    except Exception as exc:
        logger.warning("Dice form: the browser did not close by itself (%s)", type(exc).__name__)
