# Run Job Hunter on Google Cloud's free tier

This puts the whole agent on a Google Cloud **e2-micro** server, so your Mac can sleep. At 4:00
and 10:00 AM Eastern every day it finds jobs, tailors your resume and cover letter, applies, and
emails you what it submitted and which jobs need you. The dashboard and portal sync run there too.
It takes about 40 minutes, once.

## Before you start: what it costs, and how fast it is

* **The server is free, but its internet address isn't.** Google charges about **$3.65 a month**
  for the public IPv4 address the server needs to reach job sites. For your first 90 days the
  $300 free trial credit covers it, so you pay nothing. After that it's about $3.65 a month,
  unless you move to Oracle Cloud's free server once it has capacity again
  ([ORACLE_CLOUD.md](ORACLE_CLOUD.md)).
* **Before the 90 days end, upgrade to a paid account** (step 8). If you don't, Google stops the
  server and deletes it 30 days later. Upgrading doesn't charge anything by itself; the e2-micro
  server and its disk stay free.
* **1 GB of memory is tight for a browser.** The setup adds 4 GB of swap, so it works, but each
  application takes several minutes. If it's too slow, see [Faster for 90 days](#faster-for-90-days).
* The Gemini free tier limits apply as on any server: a handful of applications a day.
  See "What's different from running on your Mac" in [ORACLE_CLOUD.md](ORACLE_CLOUD.md).

## 1. Gemini key and Gmail app password (5 minutes)

If you don't have them yet:

1. Gemini: go to https://aistudio.google.com/apikey, click **Create API key**, and copy it
   (starts with `AIza`). Don't add billing to that Gemini project.
2. Gmail: turn on 2-Step Verification at https://myaccount.google.com/security, then create an
   app password at https://myaccount.google.com/apppasswords (name it `Job Hunter`) and copy the
   16 letters.

## 2. Make an SSH key on your Mac (1 minute)

Open Terminal on your Mac and run:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/jobhunter -C jobhunter -N ""
cat ~/.ssh/jobhunter.pub
```

Copy the whole line it prints (it starts with `ssh-ed25519` and ends with `jobhunter`).

## 3. Create a Google Cloud account (5 minutes)

1. Go to https://console.cloud.google.com and sign in with your Google account.
2. Click **Start free** (or **Activate**) at the top, and enter your details and card. You get
   $300 of credit for 90 days; nothing is charged.
3. Google creates a project called **My First Project**. That's fine.

## 4. Create the free server (5 minutes)

1. Go to https://console.cloud.google.com/compute/instances. If asked, click **Enable** for the
   Compute Engine API and wait a minute.
2. Click **Create instance** and set:
   * **Name:** `job-hunter`
   * **Region:** `us-central1 (Iowa)` (or `us-east1` or `us-west1`; other regions aren't free).
     Zone: any.
   * **Machine configuration:** **E2**, machine type **e2-micro** (2 vCPU, 1 GB memory).
   * **OS and storage** > **Change**: Operating system **Ubuntu**, version **Ubuntu 24.04 LTS**
     (x86/64, not "Pro" and not "Minimal"), boot disk type **Standard persistent disk**, size
     **30** GB. Click **Select**. (The default "Balanced" disk isn't free.)
   * **Networking** > **Network interfaces** > click the `default` interface > **Network
     Service Tier**: **Standard** (more free traffic than Premium). Click **Done**.
   * **Security** > **Manage access** > **Add manually generated SSH keys** > **Add item**,
     and paste the line you copied in step 2.
3. Click **Create**. When it shows a green check, copy the **External IP**.

## 5. Install the agent (15 minutes)

In Terminal on your Mac (use your External IP):

```bash
ssh -i ~/.ssh/jobhunter jobhunter@YOUR.SERVER.IP
```

Type `yes` the first time. You're on the server now. Run:

```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/nare0506/job-agent.git
cd job-agent
bash deploy/setup_server.sh
```

On this small server the install takes 10 to 15 minutes. It asks for your Gemini key, Gmail
address and app password (the key and password don't show as you type), and at the end prints
your **VNC password**. Note it down.

Then copy your resume and profile. Open a **second** Terminal window on your Mac, `cd` to your
job-agent folder (where you run `python main.py`), and run:

```bash
scp -i ~/.ssh/jobhunter master_resume.txt candidate_profile.json jobhunter@YOUR.SERVER.IP:job-agent/
```

If you have `saved_answers.json`, copy it the same way.

## 6. Log in to the job sites on the server (10 minutes)

1. In the first Terminal window, type `exit`, then connect again with two tunnels. Keep this
   window open while you use the dashboard or the server screen:

   ```bash
   ssh -i ~/.ssh/jobhunter -L 8765:127.0.0.1:8765 -L 5901:127.0.0.1:5900 jobhunter@YOUR.SERVER.IP
   ```

2. Open the dashboard on your Mac: http://127.0.0.1:8765
3. In Finder, choose **Go** > **Connect to Server**, type `vnc://127.0.0.1:5901`, click
   **Connect**, and enter the VNC password. (Forgot it? On the server: `cat ~/.vnc/password.txt`.)
4. In the dashboard, click **Log in to job sites**. A browser appears in the screen-sharing
   window (give it a minute on this small server). Sign in to each site, tick "Keep me signed
   in", then click **Done** in the dashboard.

## 7. Try it

In the server window:

```bash
cd ~/job-agent
DISPLAY=:99 .venv/bin/python main.py --auto --max-apps 1 --email
```

You'll get an email with the result (allow 10 minutes or more on this server). From now on it
runs by itself at 4:00 and 10:00 AM Eastern; type `exit` to leave the server. On your Mac, turn
off the old schedule so both don't apply: `python scheduler.py uninstall` in your job-agent folder.

## 8. Before day 90: keep the server

Google emails you before the trial ends. Before then, open https://console.cloud.google.com/billing,
pick your billing account, and click **Upgrade** (or **Activate full account**). The e2-micro
server and its 30 GB standard disk stay free; you're billed only for the IP address (about
$3.65 a month). Optionally set a budget alert at **Billing** > **Budgets & alerts** (for example,
$5 a month) so you hear about anything unexpected.

## Everyday use

The email after each run tells you what was submitted and what needs you. To look around,
connect as in step 6 and open the dashboard, or on the server:

```bash
cd ~/job-agent
.venv/bin/python scheduler.py status   # next runs and how the last ones went
.venv/bin/python main.py --report      # submitted per day, and what needs you
ls logs/                                # one log per run
```

Change settings with `nano config.json` on the server. Update the agent with
`cd ~/job-agent && git stash && git pull && git stash pop && bash deploy/setup_server.sh`.

If something goes wrong, the tips in [ORACLE_CLOUD.md](ORACLE_CLOUD.md#if-something-goes-wrong)
apply here too. On this server, also check memory: if a log in `logs/` says "Killed" or "out of
memory", set `"max_applications_per_run": 3` under `"schedule"` in `config.json`.

## Faster for 90 days

The trial credit can pay for a bigger server while it lasts. In the console, **Stop** the
server, click **Edit**, change the machine type to **e2-medium** (4 GB), **Save**, and **Start**
it. It costs about $25 a month from your $300 credit, so nothing comes out of your pocket.
**Change it back to e2-micro before day 90**, or before upgrading, or it will be billed.
The setup doesn't need to run again.
