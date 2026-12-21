# Run Job Hunter for free, around the clock

This puts the whole agent on a free Oracle Cloud server, so your Mac can sleep. At 4:00 and
10:00 AM Eastern every day it searches for jobs, scores them, makes a tailored resume and cover
letter for every job that scores 7 or more, applies by itself, and **emails you a summary**:
what it submitted, and the jobs that need you (with their PDFs attached so you can apply by hand).
The dashboard and portal sync run there too.

Everything runs on Google Gemini's free tier, so there's nothing to pay. Setup takes about
40 minutes, once.

## What's different from running on your Mac

* **The free AI has a daily limit.** Filling in one application takes the AI 20 to 60 steps, and
  each step counts. Expect a handful of applications a day, not dozens. When the limit is
  reached, the run stops and the next run carries on where it left off. Tailoring uses far
  fewer requests than applying, so you still get the resumes.
* **Gemini is less reliable than Claude at filling in forms.** Some applications will end as
  "needs you"; the email lists them with links and the PDFs.
* **You log in to job sites once on the server** (your Mac's logins can't be copied over). You do
  it in a window you open from your Mac (step 6). Sites expire logins every few weeks; the
  dashboard tells you when.
* **Job sites are stricter with cloud servers.** LinkedIn and Indeed may show more security
  checks or block searches from a data center. Those applications end as "needs you".
* **Free tier privacy.** On the free tier, Google may use what you send (your resume, profile and
  the job pages) to improve its products.

If you only want resumes, not automatic applying, see [Tailor only](#tailor-only) at the end:
that also fits the smallest free server.

## 1. Get a free Gemini API key (3 minutes)

1. Go to https://aistudio.google.com/apikey and sign in with your Google account.
2. Click **Create API key** (accept the terms if asked). If it asks for a project, pick
   **Create API key in new project**.
3. Copy the key (it starts with `AIza`). Keep it private.

Don't add billing to that Google project: without billing it stays on the free tier and can
never charge you.

## 2. Get a Gmail app password (3 minutes)

This lets the agent email you the results, and read the verification codes that some sites
(Greenhouse, for example) email you while it applies.

1. Turn on 2-Step Verification at https://myaccount.google.com/security if it isn't on.
2. Go to https://myaccount.google.com/apppasswords, type a name such as `Job Hunter`, click
   **Create**, and copy the 16-letter password.

## 3. Create an Oracle Cloud account (10 minutes)

1. Go to https://www.oracle.com/cloud/free/ and click **Start for free**.
2. Fill in your details. **Home region: pick a US region, such as US East (Ashburn).** You can't
   change it later, and free servers can only be made there.
3. Oracle asks for a card to check you're a real person. Always Free resources never charge it.

## 4. Create the free server (5 minutes)

1. In the Oracle Cloud console, open the menu (top left) > **Compute** > **Instances** >
   **Create instance**.
2. Name: `job-hunter`.
3. **Image and shape** > **Edit**:
   * Image: **Change image** > **Ubuntu** > **Canonical Ubuntu 24.04**.
   * Shape: **Change shape** > **Ampere** > **VM.Standard.A1.Flex**, **2 OCPUs and 12 GB
     memory** (the whole free allowance). It must show **Always Free-eligible**.
   * If it says *Out of capacity*, try again later or pick another availability domain; free
     Ampere servers are in demand. (The smaller AMD server has too little memory for the
     browser; it only fits [Tailor only](#tailor-only).)
4. **Add SSH keys**: keep **Generate a key pair for me** and click **Save private key**. It
   downloads a file like `ssh-key-2026-12-21.key`. Move it to your home folder.
5. Click **Create**. When the status is **Running**, copy the **Public IP address**.

## 5. Install the agent on the server (15 minutes)

On your Mac, open Terminal and run these, with your IP and key file name:

```bash
chmod 600 ~/ssh-key-2026-12-21.key
ssh -i ~/ssh-key-2026-12-21.key ubuntu@YOUR.SERVER.IP
```

Type `yes` the first time. You're now on the server. Run:

```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/nare0506/job-agent.git
cd job-agent
bash deploy/setup_server.sh
```

It installs everything (including the browser), then asks for your Gemini key, your Gmail
address and the app password (paste them; the key and password don't show as you type). At the
end it prints your **VNC password**; you need it in step 6.

Your resume and profile aren't on GitHub, so copy them from your Mac. Open a **second** Terminal
window on your Mac, go to your job-agent folder (`cd` to where you run `python main.py`), and run:

```bash
scp -i ~/ssh-key-2026-12-21.key master_resume.txt candidate_profile.json ubuntu@YOUR.SERVER.IP:job-agent/
```

If you have a `saved_answers.json` (answers the agent reused on your Mac), copy it the same way.

## 6. Log in to the job sites on the server (10 minutes)

1. Close the first Terminal window and connect again with two tunnels (this window has to stay
   open while you use the dashboard or the server screen):

   ```bash
   ssh -i ~/ssh-key-2026-12-21.key -L 8765:127.0.0.1:8765 -L 5901:127.0.0.1:5900 ubuntu@YOUR.SERVER.IP
   ```

2. Open the dashboard on your Mac: http://127.0.0.1:8765
3. See the server's screen: in Finder, **Go** > **Connect to Server**, type `vnc://127.0.0.1:5901`,
   click **Connect**, and enter the VNC password from step 5. (Forgot it? On the server:
   `cat ~/.vnc/password.txt`.)
4. In the dashboard, click **Log in to job sites**. A browser with a tab per site appears in the
   screen-sharing window. Sign in to each site there, tick "Keep me signed in", then click
   **Done** in the dashboard.

## 7. Try it

In the server window:

```bash
cd ~/job-agent
DISPLAY=:99 .venv/bin/python main.py --auto --max-apps 1 --email
```

You can watch the browser in the screen-sharing window. Within a few minutes you get an email
with the result. From now on it runs by itself at 4:00 and 10:00 AM Eastern. Type `exit` to
leave the server; it keeps running.

Turn off the old schedule on your Mac so the two don't both apply. In your job-agent folder on
the Mac: `python scheduler.py uninstall`.

## Everyday use

You don't need to do anything: the email after each run says what was submitted and what needs
you. To check on it, connect as in step 6 and open the dashboard, or on the server:

```bash
cd ~/job-agent
.venv/bin/python scheduler.py status   # next runs and how the last ones went
.venv/bin/python main.py --report      # submitted today and per day, and what needs you
ls logs/                                # one log per run
```

**Change search terms, times or the number of applications per run.** Edit `config.json` on the
server (`nano config.json`, save with Ctrl+O, Enter, Ctrl+X). `schedule.max_applications_per_run`
sets how many applications each run tries.

**Update the agent.** On the server (this keeps your `config.json` changes):
`cd ~/job-agent && git stash && git pull && git stash pop && bash deploy/setup_server.sh`.

## If something goes wrong

* **The email says the Gemini limit was reached.** The free tier allows a set number of requests
  per minute and per day; the run stopped, and the next run continues. To spread it out, lower
  `schedule.max_applications_per_run` or `search.results_per_search` in `config.json`.
  Limits reset at midnight Pacific time.
* **Many jobs end as "Login required".** A site's login expired. Log in again as in step 6.
* **"No new jobs found" every run.** LinkedIn and Indeed sometimes block searches from cloud
  servers. Check `logs/`; if LinkedIn shows errors, set `"sites": ["indeed"]` in `config.json`.
* **No email arrives.** Check the run's log in `logs/` for "Could not email". Usually the app
  password was mistyped: run `nano .env`, fix `EMAIL_IMAP_PASSWORD=`, save.
* **The screen-sharing window is black.** That's normal when no browser is open. Click
  **Log in to job sites** in the dashboard.
* **Oracle emails you that the instance is idle and may be reclaimed.** Oracle can reclaim free
  servers that barely use their CPU. If that happens, upgrade the account to **Pay As You Go**
  (Billing > Upgrade). Always Free resources stay free on it; only things beyond the free limits
  are charged, and this setup uses none.

## Tailor only

To get only the tailored resumes by email and apply yourself: after `git clone` in step 5, run
`nano config.json`, set `"mode": "tailor_only"` under `"schedule"`, save, then run
`bash deploy/setup_server.sh`. Skip step 6. This needs no browser, and it also fits the small
**VM.Standard.E2.1.Micro** server (under **Specialty and previous generation** in step 4).
Try it with `.venv/bin/python main.py --tailor-only --email`.

## Switching back to Claude

Set `"ai": {"provider": "claude"}` in `config.json` and put `ANTHROPIC_API_KEY=...` in `.env`.
That's paid, but more reliable at filling in applications.
