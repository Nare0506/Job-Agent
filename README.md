# Job Application Agent

Scrapes LinkedIn + Indeed, scores each job 1–10 against your master resume with Claude,
tailors a resume + cover letter (no fabrication) into PDFs for jobs scoring 7+, then fills
the application in a visible browser with `browser-use`, **pausing for your terminal
approval before Submit**. Every job is logged to `applications_log.csv`.

## Folder structure

```
job-agent/
├── main.py                  # Orchestrator: scrape -> score -> tailor -> apply -> log
├── scraper.py               # python-jobspy search + de-duplication
├── tailor.py                # Claude scoring/tailoring + reportlab PDF rendering
├── applier.py               # browser-use agent with the human approval gate
├── portals.py               # Log in to job sites once, then sync your submitted applications
├── browser_profile.py       # The saved browser profile shared by login, sync and applier
├── dashboard.py             # Local web dashboard (jobs, PDFs, runs with live output)
├── templates/dashboard.html # Dashboard page
├── config.json              # Search terms, locations, score threshold, models
├── candidate_profile.example.json  # Template -> copy to candidate_profile.json (git-ignored)
├── master_resume.example.txt       # Template -> copy to master_resume.txt (git-ignored)
├── requirements.txt
├── .env.example             # Copy to .env and add ANTHROPIC_API_KEY
├── .gitignore
├── output/                  # Generated PDFs (created automatically)
├── applications_log.csv     # Created on first run
├── browser_profile/         # Your job site logins (git-ignored, created by portals.py login)
└── portal_applications.csv  # Applications synced from the job sites (git-ignored)
```

## Install

```bash
cd job-agent
python3.11 -m venv .venv            # 3.11 or newer
source .venv/bin/activate           # Windows: .venv\Scripts\activate
pip install --upgrade pip
pip install -r requirements.txt

# Download a Chromium for browser-use (skipped if Google Chrome is installed)
python -m playwright install chromium
# Linux only, if Chromium complains about missing libraries:
# python -m playwright install --with-deps chromium

# Credentials: sign in with `ant auth login`, or put your key in .env
cp .env.example .env                # then edit ANTHROPIC_API_KEY
```

## Configure

Your personal files are git-ignored, so they never reach GitHub. Create them from the templates:

```bash
cp candidate_profile.example.json candidate_profile.json
cp master_resume.example.txt master_resume.txt
```

1. Replace the contents of `master_resume.txt` with your real resume (plain text). Everything Claude writes
   must come from here, so put in every true skill, metric and project.
2. Fill in `candidate_profile.json` with your real details.
3. Edit `config.json`: `search_terms`, `locations`, `country_indeed`, `hours_old`.

## Run

```bash
python main.py --dry-run      # first run: scrape, score, make PDFs, no browser. Review output/
python main.py                # full run; asks before opening a browser for each job
python main.py --max-apps 2   # cap applications per run
python main.py --yes          # skip the per-job prompt (the Submit approval gate stays on)
python main.py --hours-old 72 # search further back than config.json this run
```

When the form is ready, the terminal shows `READY TO SUBMIT` and waits. Check the browser
window, fix anything, solve any CAPTCHA, then type `y` to submit or anything else to abort.
If the agent hits a login wall (e.g. LinkedIn Easy Apply) or an unknown question, it shows
`THE BROWSER AGENT NEEDS YOU`: log in in the browser window or type the answer.

## Dashboard

```bash
python dashboard.py           # opens http://127.0.0.1:8765 in your browser
python dashboard.py --port 9000
```

To rename the agent, change `"agent_name"` at the top of `config.json` (default: Job Hunter).

The dashboard lists every job in `applications_log.csv` with its score, reason and status
(search, filter by status / min score, click a column to sort), and links to the tailored
resume and cover letter PDFs in `output/`. Start a run with the dry run, max apps and skip
per-job prompt options, and watch its output live.

The Submit approval gate still applies. When the agent is ready to submit, the run waits and
the dashboard shows a **Ready to submit** panel with the agent's summary. Review the browser
window, then click **Submit application** (or **Abort**). The per-job "apply?" question and
the agent's "needs you" questions show up the same way, with a text box for answers.

It listens on 127.0.0.1 only, and every action needs a per-launch token, so other machines
and other websites can't start runs or answer prompts. Quitting the dashboard (Ctrl+C) stops
any run it started.

## Your applications on LinkedIn, Indeed, Dice, Monster and ZipRecruiter

Job Hunter can show every application you've submitted on those five sites, in one table.

**1. Log in once.**

```bash
python portals.py login        # or click "Log in to job sites" in the dashboard
```

A Chrome window opens with a tab for each site's sign-in page. It's a separate Chrome
profile kept in `browser_profile/` (git-ignored), so your normal Chrome is untouched. Sign in
to each site yourself, including any 2-step codes, and tick "Keep me signed in". The agent
never sees or stores your passwords; the sites only leave their usual login cookies in that
profile. When you're done, click **Done** in the dashboard (or type `done` in the terminal):
that quits the login window. On a Mac, closing the window with the red dot leaves Chrome
running and still holding the profile.

**2. Sync.**

```bash
python portals.py sync                     # or click "Sync now" in the dashboard
python portals.py sync --portal linkedin   # one site only
python portals.py list                     # print what's been synced
```

A Chrome window opens on the same profile and visits each site's applied jobs page. Claude
reads the page text and returns company, title, location, date applied, status and link,
saved to `portal_applications.csv`. Each row must appear in the page text (made-up rows are
dropped). Running sync again updates statuses ("Viewed", "Not selected", ...) and adds new
applications.

**Read-only.** Sync never types, never submits a form, and never clicks Apply, Withdraw,
Message or anything like them: the only clicks it makes are on "My Jobs", "Applied",
"Next" and "Show more" style links, and every click is checked against a deny list. It reads
up to 3 pages per site with pauses in between, because these sites restrict automation. Run
it a few times a week, not in a loop.

**Per site status.** The dashboard shows a box per site: *Synced*, *Not logged in* (log in
again; sites expire sessions every few weeks), *Security check* (open the site in the login
window and pass it), or *Page not found* (the site moved its applied jobs page). For the last
one, override the steps in `config.json`, for example:

```json
"portals": {"sites": {"dice": {"steps": [{"goto": "https://www.dice.com/..."}, {"click": ["Applied Jobs"]}]}}}
```

Settings in `config.json` under `"portals"`: `enabled` (which sites), `model` (the Claude
model that reads pages, default `claude-haiku-5-5`), `max_pages_per_site` and `headless`.

**The applier uses the same profile,** so it's already logged in when it opens LinkedIn Easy
Apply or Dice. Only one window can use the profile at a time. If the login window is still
open when an application run starts, the run quits it for you (your logins are kept) before
it scores anything. Don't sync during an application run.

**Which site a job is from.** The Jobs table has a Site column: where the job was found
(Indeed, LinkedIn, ...) and where the application opens. "applies on Indeed, login needed"
means the agent applies inside Indeed, so you must be logged in to Indeed. "applies on
company.com" means it goes to the employer's own site and needs no job-site login (the
employer's site may still ask you to make an account; the agent will ask you in that case).

## Errors and retries

If the browser can't be opened for a job, nothing is sent and it's logged as
`RETRY_BROWSER`. The job and its PDFs are saved in `pending_applications.json`, and the next
real run (not a dry run) tries it first, without searching or tailoring again.

Jobs logged as `ERROR` are not treated as done: the next run scores them again if the
search returns them. Use `--hours-old` (or the dashboard's Hours old box) to search far
enough back to find them again. The dashboard shows only the latest row for each job.

If the Claude API can't be used at all (credit balance too low, bad API key), the run
stops at the first job with a `STOPPED:` message instead of failing every job, and the
remaining jobs are not logged, so they're tried again once you fix it.

## Log statuses

`SUBMITTED`, `NOT_SUBMITTED`, `APPROVED_UNCONFIRMED` (you approved but no confirmation page
was seen; check by hand), `LOGIN_REQUIRED`, `BLOCKED`, `SKIPPED_LOW_SCORE`,
`SKIPPED_BY_USER`, `TAILORED_DRY_RUN`, `ERROR`, `SUBMITTED_WITHOUT_APPROVAL` (should never
happen; means the model broke the rule).

## Notes

- `browser-use` 1.x drives Chromium over CDP rather than through Playwright's API.
  Playwright is only used here to download the browser.
- The approval gate relies on the browser agent calling the approval tool before Submit.
  The code checks the outcome against your actual answer and flags any mismatch, but it
  cannot physically block a click. Watch the window during your first few runs.
- LinkedIn rate-limits scraping. If LinkedIn returns nothing, lower `results_per_search`
  or run Indeed only.
- Many job sites' terms prohibit automated applications. Use it on sites where that's
  allowed, and keep the volume low.
