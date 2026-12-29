<picture>
  <source media="(prefers-color-scheme: dark)" srcset="static/jobastra-logo-dark.svg">
  <img src="static/jobastra-logo-light.svg" alt="JobAstra" width="360">
</picture>

# JobAstra: job application agent

Scrapes LinkedIn + Indeed + Dice, scores each job 1–10 against your master resume with AI (Google
Gemini's free tier by default, or Claude),
tailors a resume + cover letter (no fabrication) into PDFs for jobs scoring 5+, then fills
the application in a visible browser with `browser-use`. Run it by hand and it **pauses for
your approval before Submit**, or let it run by itself every day at 4:00 and 10:00 AM Eastern
(see [Daily unattended runs](#daily-unattended-runs)). Every job is logged to `applications_log.csv`.

**Run it for free, always on:** [deploy/ORACLE_CLOUD.md](deploy/ORACLE_CLOUD.md) puts the whole
agent (tailoring, applying, dashboard, portal sync) on a free Oracle Cloud server that runs at
4:00 and 10:00 AM Eastern and emails you what it did, with no Mac and no paid API needed.
Or use Google Cloud's free e2-micro server: [deploy/GOOGLE_CLOUD.md](deploy/GOOGLE_CLOUD.md)
(the server is free; its public IP costs about $3.65 a month after the 90-day trial).

## Folder structure

```
job-agent/
├── main.py                  # Orchestrator: scrape -> score -> tailor -> apply -> log
├── scraper.py               # python-jobspy search + de-duplication
├── dice.py                  # Dice search, through Dice's free public job search service
├── dice_form.py             # Fills in Dice's own application form without AI requests
├── terminal.py              # Terminal questions that ignore keys pressed too early
├── tailor.py                # AI scoring/tailoring + reportlab PDF rendering
├── llm.py                   # The AI behind tailoring: Gemini (free tier, default) or Claude
├── mailer.py                # Emails each run's tailored resumes to you (--email)
├── deploy/                  # setup_server.sh + ORACLE_CLOUD.md / GOOGLE_CLOUD.md: run it on a cloud server
├── applier.py               # browser-use agent (approval gate, or fully automatic with --auto)
├── ai_costs.py              # What each Gemini request used and cost, and the monthly limit
├── gemini_browser.py        # Gemini for the browser agent: waits when it's overloaded, then switches model
├── answers.py               # Decides answers to application questions; reads emailed codes
├── scheduler.py             # Daily unattended runs (launchd on macOS)
├── dice_applied.py          # Read your applied jobs on Dice, without AI
├── portals.py               # Log in to job sites once, then sync your submitted applications
├── browser_profile.py       # The saved browser profile shared by login, sync and applier
├── dashboard.py             # Local web dashboard (jobs, PDFs, runs with live output)
├── recruiters.py            # Pasted postings: tailored resume + email to the recruiter
├── alerts.py                # One daily job list from the job alerts in your mailbox
├── templates/dashboard.html # Dashboard page
├── static/                  # JobAstra logo and app icon
├── config.json              # Search terms, locations, score threshold, models
├── candidate_profile.example.json  # Template -> copy to candidate_profile.json (git-ignored)
├── master_resume.example.txt       # Template -> copy to master_resume.txt (git-ignored)
├── requirements.txt
├── requirements-server.txt  # Tailor-only server install (no browser)
├── requirements-dev.txt     # + pytest, for the tests
├── tests/                   # Automated tests (python -m pytest)
├── .env.example             # Copy to .env and add GEMINI_API_KEY
├── .gitignore
├── output/                  # One folder per job with Your_Name_Resume.pdf + Your_Name_Cover_Letter.pdf
├── applications_log.csv     # Every job, created on first run
├── runs_log.csv             # One row per run: how many were submitted, need you, ... (git-ignored)
├── answers_log.csv          # Every question the agent answered, per application (git-ignored)
├── saved_answers.json       # Answers reused across applications; to correct one, edit it and add "keep": true (git-ignored)
├── logs/                    # Output of the scheduled runs (git-ignored)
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

# Credentials: a free Gemini key from https://aistudio.google.com/apikey goes in .env
cp .env.example .env                # then edit GEMINI_API_KEY (ANTHROPIC_API_KEY to apply with the browser agent)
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

## Dice

Dice is searched when `"dice"` is in `search.sites`. It uses Dice's free public job search service
(https://www.dice.com/about/mcp): no key, no login. Its settings are under `"dice"` in `config.json`:

| Setting | Values |
|---|---|
| `search_terms`, `locations` | Lists. Empty = use the ones under `"search"` |
| `employment_types` | `FULLTIME`, `CONTRACTS`, `THIRD_PARTY` (corp-to-corp), `PARTTIME`. Empty = all |
| `workplace_types` | `Remote`, `Hybrid`, `On-Site`. Empty = all |
| `employer_types` | `Direct Hire`, `Recruiter`, `Other`. Empty = all |
| `c2c_only` | `true` = only jobs tagged Third Party or whose text offers C2C; "W2 only" and "No C2C" jobs are skipped |
| `c2c_include_unstated` | With `c2c_only`: `true` = also keep contract jobs that don't say whether they take C2C ("W2 only" and "No C2C" are still skipped) |
| `extra_search_terms` | broader searches, run after the others. Their jobs need `extra_min_match_score` (default: `tailoring.min_match_score`) and Dice's own form, and at most `extra_max_per_run` (40) are scored per run, after all other jobs. `extra_exclude_title_words` leaves out titles for these searches only. `"extra_searches": false` switches them off |
| `min_match_score` | the lowest match score that still gets an application on Dice; `0` = apply to every job that passes the title rules. Without it, `tailoring.min_match_score` counts. Entry-level jobs and jobs that pay at most $80,000 a year or $40 an hour are always left out |
| `minutes_between_applications` | pause between two applications on Dice in unattended runs. If Dice says "Take a short break from applying", its other jobs wait for the next run |
| `skip_security_clearance`, `skip_local_only` | `true` = skip jobs whose text asks for a clearance, or for local candidates only |
| `easy_apply_only` | `true` = only jobs you apply to on Dice itself |
| `willing_to_sponsor_only` | `true` = only jobs marked as sponsoring visas (few employers tick it) |
| `title_must_contain` | Keep a job only if its title contains one of these, so off-topic results don't use up the free AI limit. Empty = keep all |
| `exclude_companies`, `exclude_title_words` | Skip a job when its company or title contains one of these |
| `results_per_search` | Up to 100 per search term |

`title_must_contain`, `exclude_title_words` and `exclude_companies` also apply to LinkedIn and Indeed.
`python dice.py` prints what these settings find right now, without scoring or applying. Applying
on Dice needs your Dice login saved in the browser profile (`python portals.py login`).

## LinkedIn, Indeed and Monster

Indeed's terms prohibit automating Indeed Apply (https://www.indeed.com/legal), LinkedIn's prohibit bots, and Monster's
prohibit robots and data mining (https://www.monster.com/inside/terms-of-use), so the agent never applies inside them.

- **Indeed** is searched without your account. When a job links to the employer's own site, the agent applies there.
- **Monster** is not searched.
- **Dice:** its [terms](https://www.dice.com/about/terms-and-conditions) (8.2) don't allow robots that Dice hasn't approved, and it can
  close an account at any time. With `"dice_submit": "hand_over"` under `applier` in `config.json`, the agent never opens Dice's site: it finds
  jobs through Dice's official search service, makes the resume, and emails you the link to send it yourself. The default is `"auto"`.
- **Jobs that can only be sent inside one of these sites** follow `applier.site_only_jobs` in `config.json`:
  - `"skip"` (default): left out before any AI request and logged as `SKIPPED_SITE`. LinkedIn isn't searched, because
    the search gives no employer link for its jobs.
  - `"hand_over"`: LinkedIn is searched too. The agent makes the resume and cover letter, marks the job `APPLY_YOURSELF`
    and emails you the link and PDFs. After you send one, run `python main.py --applied "Company name"`. These jobs come
    last in a run and count toward its maximum.

## Which AI

Scoring and tailoring use Google Gemini's free tier unless you choose Claude, in `config.json`:

```json
"ai": {"provider": "gemini", "gemini_model": "gemini-3.8-flash",
       "gemini_fallback_models": ["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
       "gemini_scoring_models": ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"],
       "gemini_browser_model": "gemini-3.6-flash",
       "gemini_browser_fallback_models": ["gemini-3.5-flash-lite"],
       "claude_model": "claude-opus-5-5", "seconds_between_calls": 6}
```

* `"provider": "gemini"` needs `GEMINI_API_KEY` in `.env` (free at https://aistudio.google.com/apikey).
  `python llm.py` checks the key; `python llm.py --set-key` replaces it.
  Requests are spaced `seconds_between_calls` apart to stay under the free per-minute cap. A
  per-minute limit is waited out; when a model's daily cap is used up, the next model in
  `gemini_fallback_models` takes over; when all are used up, the run stops and the remaining
  jobs are picked up by the next run.
* `"provider": "claude"` needs `ANTHROPIC_API_KEY` (paid).
* The provider is used for everything: tailoring, answering application questions, the browser
  agent that fills in applications, and portal sync.
* Gemini's free daily limits are per model: about 20 requests for a Flash model and 500 for a
  Flash-Lite one (yours: https://aistudio.google.com/rate-limit). One application takes 20 to 60
  requests, so each kind of work has its own models: `gemini_scoring_models` rates jobs,
  `gemini_model` writes resumes and answers questions, and `gemini_browser_model` followed by
  `gemini_browser_fallback_models` fills in applications. If all run out mid-application, the run
  stops and that job is tried again first on the next run. Claude is more reliable at filling in forms.

### Paying a little when the free limits run out

Optional. The agent uses the free limits first, then a second, paid key, and stops using that one
when the month's requests have cost `ai.monthly_budget_usd` (10 dollars).

1. At https://aistudio.google.com/apikey create a key in a **new** project. Leave billing off on the
   project of your first key, or it loses its free limits.
2. Set up billing for the new project and buy prepaid credit with auto-reload **off**. When the credit
   is gone, the key stops, so this is the hard limit.
3. Run `python llm.py --set-paid-key` and paste the new key.

`python main.py --report` shows what this month cost and what an average application uses. Every
request is in `ai_usage.csv`. Prices are in `ai_costs.py`; the paid model is `ai.gemini_paid_model`.

## Run

```bash
python main.py --dry-run      # first run: scrape, score, make PDFs, no browser. Review output/
python main.py                # full run; asks before opening a browser for each job
python main.py --max-apps 2   # cap applications per run
python main.py --yes          # skip the per-job prompt (the Submit approval gate stays on)
python main.py --hours-old 72 # search further back than config.json this run
python main.py --auto         # unattended: answers questions and submits by itself
python main.py --tailor-only  # find jobs and tailor resumes only; never opens a browser
python main.py --tailor-only --email   # ...and email the new resumes + cover letters to you
python main.py --report       # how many applications were submitted
```

When the form is ready, the terminal shows `READY TO SUBMIT` and waits. Check the browser
window, fix anything, solve any CAPTCHA, then type `y` to submit or anything else to abort.
If the agent hits a login wall or a CAPTCHA, it shows
`THE BROWSER AGENT NEEDS YOU`: act in the browser window, then type `done`. Questions on the
form are answered by the agent itself (see below).

## What the tailored resume changes

Only three things change per job: the **professional summary**, the **technical skills**
(tech stack, grouped by category with the job's stack first) and the **bullet points under
each role's projects**. The roles themselves never change: every role from your master
resume is kept, in order, with its company, title, dates and project headings exactly as
written (the code puts them back even if the model changes them). Nothing is invented: skills
not in your master resume are dropped.

The files have the same plain names for every job, e.g. `Narendhar_Reddy_Dandala_Resume.pdf`
and `Narendhar_Reddy_Dandala_Cover_Letter.pdf`, inside a folder per job
(`output/2026-12-19_Acme_DevOps_Engineer/`), so employers never see a company name in the file
name. To pick other names, set `"output": {"resume_file_name": "...", "cover_letter_file_name": "..."}`
in `config.json`.

## How the agent answers application questions

Fields your `candidate_profile.json` covers (name, contact, work authorization, sponsorship,
salary, demographics, `standard_answers`) are filled from it. For every other question
(years with a skill, yes/no screening questions, dropdowns, "Why do you want to work here?")
the agent calls `answers.py`, which decides with Claude from your profile, your master resume
and the job, under strict rules: truthful only, legal and eligibility answers come only from
the profile, "Do you have experience with X?" is Yes only if your resume shows X, and years
with a skill are counted from the dates of the roles that mention it.

* Every question and answer is written to `answers_log.csv` (company, job, question, answer,
  confidence, why). Check it after the first few runs.
* Answers that fit any company are saved in `saved_answers.json` and reused, so every
  application answers the same way. To correct one for all later runs, edit it there and add `"keep": true`.
* Add facts to `candidate_profile.json` (e.g. `preferences.salary_number`,
  `preferences.willing_to_travel`, `standard_answers`) to steer answers.

**Emailed verification codes.** Greenhouse and some other sites email a security code before
the application goes through. Add these to `.env` and the agent reads the code from your inbox
(read-only, only emails that arrived during the application):

```
EMAIL_IMAP_HOST=imap.gmail.com
EMAIL_IMAP_USER=you@gmail.com
EMAIL_IMAP_PASSWORD=your-16-character-app-password
```

For Gmail, turn on 2-Step Verification and create an app password at
https://myaccount.google.com/apppasswords. Without these, interactive runs ask you for the
code and unattended runs log the job as `BLOCKED`.

## Daily unattended runs

```bash
python scheduler.py install    # once; prints the pmset command below
python scheduler.py status     # next run times and how the last runs went
python main.py --report        # how many applications were submitted, today and per day
python scheduler.py run-now    # an unattended run right now
python scheduler.py uninstall  # stop
```

With `"mode": "apply"`, the schedule runs `python main.py --auto` at **04:00 and 10:00 US Eastern time**
(`America/New_York`, so it follows Eastern daylight saving time). In `--auto` mode nobody
needs to be at the keyboard: there is no per-job prompt, the agent answers every question
itself, and it submits without waiting for approval. Anything only a person can do (a login
wall, a CAPTCHA, a site that makes you create an account) ends that application as `BLOCKED`
or `LOGIN_REQUIRED`, and the run moves on to the next job. `python main.py --report` lists
those under "Need you today" with their links and the reason. To finish them, run
`python main.py --finish` (or press "Finish … that need you" on the dashboard): the agent fills in
each form again with the same PDFs and waits while you log in or solve the CAPTCHA in the browser
window. An application that crashed or ran out of steps before Submit is tried once more by the next run
(`applier.max_steps` and `applier.max_minutes` in `config.json` set its limits). A scheduled run
that was cut off is started once more, and `--report` says so. A scheduled run that writes nothing to
its log for 30 minutes is ended and started once more; one that takes 5¾ hours is ended.
If a run is cut off after Submit was approved, that job is marked `APPROVED_UNCONFIRMED` and is not sent again.
`python scheduler.py same-resume --at 22:30` does one extra run at that time (this computer's clock) for Dice only: it
sends your master resume, not tailored, to every matching job, and asks the AI nothing but questions on forms.
If you checked that an unconfirmed application did not go through, `python main.py --not-sent "Company name"` queues it again.
If you submit a waiting job by hand, tell the agent with `python main.py --applied "Company name"`.

**Nothing is lost between runs.** An unattended run scores every new job first, then applies to the best
matches first. Dice needs a few minutes between two applications, and the run uses them for company sites. If the AI
requests for the browser agent run out, Dice goes on without it. Company sites that usually want an account or show a
CAPTCHA (Workday, iCIMS, Taleo, SuccessFactors, Lever) come after the others. The email lists what was submitted, and how
many jobs were left out and why. Jobs it doesn't reach (`schedule.max_applications_per_run`, `schedule.max_run_hours`, or the
AI limits) stay in `job_queue.json` for 7 days and are applied to by the next runs.

**Resume length.** A tailored resume keeps every role, project and bullet of the master resume. The AI writes the
summary, puts the bullets and skills the job asks for first, and rewords the key bullets. A reworded bullet that
lost a fact, or has a number or tool it shouldn't, is replaced by the original.

**AI requests.** An unattended run first sends every Dice job its form script can do. The browser agent, which can use
up a day of free requests, comes last, and doesn't use `gemini-3.1-flash-lite`, so that scoring and resumes can.

**Resume score.** Each tailored resume is scored against its job. Below `tailoring.target_resume_score` (8) it is
revised up to `max_revisions` times, only with facts from the master resume. If the job asks for things you don't
have, it can stay lower: the best version is sent, and the log says what is missing.

**Changing your resume or profile.** Nothing made from the old version is used again: waiting jobs are scored
again, saved applications get new PDFs, and saved answers are decided again (add `"keep": true` to an answer in
`saved_answers.json` to keep it).

**Dice's own form** is filled in by `dice_form.py`, not by the AI. When it meets something it doesn't know, it
stops before Submit, notes the form's labels in `logs/dice_form.log`, and the browser agent takes over
(`applier.use_dice_form: false` turns it off).

**No duplicates.** Each run skips every job an earlier run already handled, matched by the
listing link *and* by company + job title (the same job on LinkedIn and Indeed has two links),
plus anything in `portal_applications.csv`. So the 10:00 run applies only to jobs that weren't
there at 04:00. If a site says you already applied, the job is logged as `ALREADY_APPLIED`.

**Counting submissions.** After every run a row goes into `runs_log.csv` (submitted, need
you, new jobs, already seen, errors, which jobs were submitted), the Mac shows a notification
like "3 submitted, 1 need you", and the dashboard's **Daily runs** box shows "Submitted today"
and the latest runs.

**Keep the Mac ready.** It must be on, plugged in and logged in to your user account at those
times (a locked screen is fine; the browser window still opens). To wake it from sleep 5
minutes before the first run, run the `sudo pmset repeat wakeorpoweron ...` command that
`install` prints. If the Mac was asleep, a missed run starts when it wakes, up to
`catch_up_hours` (4) late. Log in to the job sites with `python portals.py login` beforehand
and log in again when the dashboard says a site's login expired.

Settings in `config.json` under `"schedule"`: `timezone`, `times`, `catch_up_hours`,
`max_applications_per_run` (10; the cap for each unattended run), and `mode`: `"apply"` (each
run runs `main.py --auto --email`: it applies, then emails you what it submitted and what needs
you) or `"tailor_only"` (each run runs `main.py --tailor-only --email`: you get the resumes by
email and apply yourself).

On a Linux server, `bash deploy/setup_server.sh` installs the schedule as a systemd timer instead
of launchd; see [deploy/ORACLE_CLOUD.md](deploy/ORACLE_CLOUD.md).

## Dashboard

```bash
python dashboard.py           # opens http://127.0.0.1:8765 in your browser
python dashboard.py --port 9000
```

To rename the agent, change `"agent_name"` at the top of `config.json` (default: JobAstra).

The dashboard lists every job in `applications_log.csv` with its score, reason and status
(search, filter by status / min score, click a column to sort), and links to the tailored
resume and cover letter PDFs in `output/`. Start a run with the dry run, max apps and skip
per-job prompt options, and watch its output live.

The top of the page sums up the search: headline numbers, then four **Insights** charts
(the application pipeline from found to submitted, match scores against your
`min_match_score`, jobs per job site, and where every job stands). Hover a bar for its numbers.

Switch between **Light**, **Dark** and **Auto** (follows your Mac's appearance) with the
buttons at the top right. The dashboard remembers your choice.

The Submit approval gate still applies. When the agent is ready to submit, the run waits and
the dashboard shows a **Ready to submit** panel with the agent's summary. Review the browser
window, then click **Submit application** (or **Abort**). The per-job "apply?" question and
the agent's "needs you" questions show up the same way, with a text box for answers.

It listens on 127.0.0.1 only, and every action needs a per-launch token, so other machines
and other websites can't start runs or answer prompts. Quitting the dashboard (Ctrl+C) stops
any run it started.

## Email recruiters

For postings that ask for a resume by email. Paste one or more into **Email recruiters** on the dashboard. The agent splits them, scores
each one, and for a good fit makes a tailored resume and a short email. Read the draft, change it if you like, and press **Send**.

- It only writes to addresses in the posting you pasted, never twice for the same role, and at most 15 times in 24 hours.
- A warning on a draft means that you should look first: the posting limits who can apply (visa, local candidates, interview in person), asks
  for a detail that you haven't filled in, or names an employer from your resume.
- **Your details** (location, work authorization, rate, availability) go into an email only when the posting asks for them, as you typed them.
- **Send automatically** can be switched on after you have sent one email yourself. Drafts with a warning still wait for you.
- When the free AI limit is used up, pasted postings wait, and the schedule tries them again.
- When your resume or profile changes, waiting drafts are brought up to date, and an outdated one is never sent.
- Emails go out through the mailbox in `.env` that sends the reports. To use another one, set `RECRUITER_EMAIL_USER` and
  `RECRUITER_EMAIL_PASSWORD` (a Gmail App Password). Replies go to the email address on your profile.
- Optional in `config.json`: `"recruiters": {"min_match_score": 7, "daily_cap": 15, "seconds_between_emails": 60}`.

Everything is kept in `recruiters.json`, which stays out of Git. `main.py --report` and the emailed report list what was sent.

## Today's job list, from your job alerts

LinkedIn, Indeed, Monster and ZipRecruiter don't allow bots, so the agent never opens them. They do email you job alerts, and
`alerts.py` turns those into one list a day.

1. Create a daily job alert on each site, sent to the mailbox in `.env` (the dashboard links to a search on each one).
2. In the dashboard, press **Turn on and read my job alerts**. Until then, no alert is read.

Every day at 7:00 AM Phoenix time the agent reads the new alerts, leaves out repeats, jobs you applied to and jobs that wait for a Dice
run, scores the rest, makes a tailored resume for the 10 best and emails you the list. In the dashboard, **Open job + download resume**
does both, and **Applied** logs it in `applications_log.csv`, so that no run applies to that job again.

- It reads the mailbox without changing it, looks at the sender and subject of mail from the four sites, and opens only job alerts.
- Alerts often hold only a title, a company and a place. The resume is then fitted to those, unless the same job is on Dice, whose
  official search service gives the description. Paste the description into the job to get a closer resume and a cover letter.
- It uses free Flash-Lite models only, at most 60 requests in 24 hours, and never the paid key.
- When an alert asks for resumes by email, a draft appears under **Email recruiters**. It always waits for you.
- `python alerts.py check` counts the alert emails per site, without AI. If the alerts go to another Gmail address than your reports, run
  `python alerts.py mailbox` in the terminal.
- Optional in `config.json`: `"alerts": {"time": "07:00", "timezone": "America/Phoenix", "resumes_per_day": 10, "min_match_score": 6, "max_ai_requests": 60}`.

Everything is kept in `alerts.json`, which stays out of Git.

## Your applications on LinkedIn, Indeed, Dice, Monster and ZipRecruiter

JobAstra can show every application you've submitted on those five sites, in one table.

**1. Log in once.**

```bash
python portals.py login        # or click "Log in to Dice" in the dashboard
```

A Chrome window opens with Dice's sign-in page. It's a separate Chrome
profile kept in `browser_profile/` (git-ignored), so your normal Chrome is untouched. Sign in
to each site yourself, including any 2-step codes, and tick "Keep me signed in". The agent
never sees or stores your passwords; the sites only leave their usual login cookies in that
profile. When you're done, click **Done** in the dashboard (or type `done` in the terminal):
that quits the login window. On a Mac, closing the window with the red dot leaves Chrome
running and still holding the profile.

**2. Sync.**

```bash
python portals.py sync                     # or click "Sync now" in the dashboard
python portals.py check                    # is Dice still signed in? (no AI request)
python portals.py list                     # print what's been synced
```

After every unattended run that sent something on Dice, the agent also reads your applied jobs there by itself, without
AI requests (`dice_applied.py`). Applications marked `APPROVED_UNCONFIRMED` that Dice lists become `SUBMITTED`, and the
email says what was found. If the check fails, the run and its email are not affected.

Login and sync open **Dice only**: the other sites can lock an account that a program or a server signs in to. If Dice
signs the agent out, a run keeps its Dice jobs for the next run and the email says so. A Chrome window opens on the same profile and visits
the applied jobs page. Claude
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

**The applier uses the same profile,** so it's already logged in when it opens Dice. Only one window can use the profile at a time. If the login window is still
open when an application run starts, the run quits it for you (your logins are kept) before
it scores anything. Don't sync during an application run.

**Which site a job is from.** The Jobs table has a Site column: where the job was found
(Indeed, LinkedIn, ...) and where the application opens. "applies on Indeed, login needed"
means you send it yourself on Indeed. "applies on
company.com" means it goes to the employer's own site and needs no job-site login (the
employer's site may still ask you to make an account; the agent will ask you in that case).

## Errors and retries

If the browser can't be opened for a job, nothing is sent and it's logged as
`RETRY_BROWSER`. The job and its PDFs are saved in `pending_applications.json`, and the next
real run (not a dry run) tries it first, without searching or tailoring again.

Jobs logged as `ERROR` are not treated as done: the next run scores them again if the
search returns them. Use `--hours-old` (or the dashboard's Hours old box) to search far
enough back to find them again. A good match whose application broke off once is tried
before the other jobs. The dashboard shows only the latest row for each job.

If the AI can't be used at all (Claude credit balance too low, bad API key, Gemini's free daily
limit used up on every model), the run
stops at the first job with a `STOPPED:` message instead of failing every job, and the
remaining jobs are not logged, so they're tried again once you fix it.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

The tests cover every module: de-duplication in the scraper, the no-fabrication and fixed-roles
guards in tailoring, PDF rendering, answer reuse and emailed codes, the Submit approval gate,
the whole pipeline (dry run, full run, retries, API errors), the schedule, the portal sync's
read-only rules, the browser profile lock and the dashboard's security checks. They never call
the Claude API, a job site or your mailbox (network connections are blocked during tests), never
open a browser, and never touch your real logs or profile: each test runs in a temporary folder.
GitHub runs them on every push and pull request.

## Log statuses

`SUBMITTED`, `APPLY_YOURSELF` (resume ready, you send it on the job site), `SKIPPED_SITE`, `NOT_SUBMITTED`, `JOB_CLOSED`, `APPROVED_UNCONFIRMED` (approved but no confirmation page
was seen; check by hand), `ALREADY_APPLIED`, `LOGIN_REQUIRED`, `BLOCKED`, `SKIPPED_LOW_SCORE`,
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
