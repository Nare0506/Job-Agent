# Run Job Hunter for free, around the clock

This puts the agent on a free Oracle Cloud server so it runs at 4:00 and 10:00 AM Eastern
every day, whether or not your Mac is on. Each run searches for new jobs, scores them, makes a
tailored resume and cover letter for every job that scores 7 or more, and **emails them to you**.
It doesn't fill in applications (the server has no browser): you apply with the PDFs.

The AI is Google Gemini's free tier, so there's nothing to pay. It takes about 30 minutes, once.

## 1. Get a free Gemini API key (3 minutes)

1. Go to https://aistudio.google.com/apikey and sign in with your Google account.
2. Click **Create API key** (accept the terms if asked). If it asks for a project, pick
   **Create API key in new project**.
3. Copy the key (it starts with `AIza`). Keep it private.

Don't add billing to that Google project: without billing it stays on the free tier and can
never charge you. Note: on the free tier, Google may use what you send (your resume and the job
descriptions) to improve its products.

## 2. Get a Gmail app password, to receive the resumes by email (3 minutes)

1. Turn on 2-Step Verification at https://myaccount.google.com/security if it isn't on.
2. Go to https://myaccount.google.com/apppasswords, type a name such as `Job Hunter`, click
   **Create**, and copy the 16-letter password.

The agent only sends mail to you with it. (The same password also lets it read emailed
verification codes, if you ever apply with the agent on your Mac.)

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
   * Shape: **Change shape** > **Ampere** > **VM.Standard.A1.Flex**, 1 OCPU and 6 GB memory.
     If it says *Out of capacity*, pick **Specialty and previous generation** >
     **VM.Standard.E2.1.Micro** instead (also free; slower, but enough for this).
   Both show an **Always Free-eligible** label. Don't pick a shape without it.
4. **Add SSH keys**: keep **Generate a key pair for me** and click **Save private key**. It
   downloads a file like `ssh-key-2026-12-21.key`. Move it to your home folder.
5. Click **Create**. When the status is **Running**, copy the **Public IP address**.

## 5. Copy your files and run the setup (10 minutes)

On your Mac, open Terminal and run these, with your IP and key file name:

```bash
chmod 600 ~/ssh-key-2026-12-21.key
ssh -i ~/ssh-key-2026-12-21.key ubuntu@YOUR.SERVER.IP
```

Type `yes` the first time. You're now on the server. Run:

```bash
git clone https://github.com/nare0506/job-agent.git
cd job-agent
bash deploy/setup_server.sh
```

It installs everything, then asks for your Gemini key, your Gmail address and the app password
(paste them; the key and password don't show as you type). At the end it prints the next steps.

Your resume and profile aren't on GitHub, so copy them from your Mac. Open a **second** Terminal
window on your Mac, go to your job-agent folder (`cd` to where you run `python main.py`), and run:

```bash
scp -i ~/ssh-key-2026-12-21.key master_resume.txt candidate_profile.json ubuntu@YOUR.SERVER.IP:job-agent/
```

Back in the server window, try a run now:

```bash
.venv/bin/python main.py --tailor-only --email
```

You should get an email with the tailored resumes within a few minutes. After that, it runs by
itself at 4:00 and 10:00 AM Eastern. Type `exit` to leave the server; it keeps running.

If your Mac still has the old schedule, turn it off so the two don't both run. In your
job-agent folder on the Mac: `python scheduler.py uninstall`.

## Everyday use

You don't need to do anything: the resumes arrive by email after each run that found good jobs.
To check on it, log in with `ssh -i ~/ssh-key-2026-12-21.key ubuntu@YOUR.SERVER.IP`, then:

```bash
cd job-agent
.venv/bin/python scheduler.py status   # next runs and how the last ones went
ls logs/                                # one log per run
```

**The dashboard.** On your Mac, run
`ssh -i ~/ssh-key-2026-12-21.key -L 8765:127.0.0.1:8765 ubuntu@YOUR.SERVER.IP`, then open
http://127.0.0.1:8765 in your browser while that window stays open. It isn't reachable from the
internet any other way.

**Change search terms or times.** Edit `config.json` on the server (`nano config.json`, save with
Ctrl+O, Enter, Ctrl+X). The next run uses it.

**Update the agent.** On the server: `cd job-agent && git pull && bash deploy/setup_server.sh`.

## If something goes wrong

* **The email says the Gemini daily limit is used up.** The free tier allows a set number of
  requests per day per model; the run stopped and the remaining jobs are picked up by the next
  run. To do fewer AI calls, lower `results_per_search` in `config.json`, or raise
  `min_match_score`.
* **"No new jobs found" every run.** LinkedIn and Indeed sometimes block searches from cloud
  servers. Check `logs/`; if LinkedIn shows errors, set `"sites": ["indeed"]` in `config.json`.
* **No email arrives.** Check the run's log in `logs/` for "Could not email". Usually the app
  password was mistyped: run `bash deploy/setup_server.sh` again after removing the
  `EMAIL_IMAP_PASSWORD=` value in `.env` (`nano .env`).
* **Oracle emails you that the instance is idle and may be reclaimed.** Oracle can reclaim free
  servers that barely use their CPU. If that happens, upgrade the account to **Pay As You Go**
  (Billing > Upgrade). Always Free resources stay free on it; only things beyond the free limits
  are charged, and this setup uses none.

## Switching back to Claude

Set `"ai": {"provider": "claude"}` in `config.json` and put `ANTHROPIC_API_KEY=...` in `.env`.
Applying to jobs with the browser agent (on your Mac, `python main.py`) always uses Claude.
