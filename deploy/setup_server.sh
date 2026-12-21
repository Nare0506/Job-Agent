#!/usr/bin/env bash
# setup_server.sh - Run Job Hunter around the clock on a small Linux server (made for an
# Oracle Cloud Always Free Ubuntu VM, works on any Ubuntu/Debian server).
#
#   git clone https://github.com/nare0506/job-agent.git && cd job-agent && bash deploy/setup_server.sh
#
# What it does (safe to run again, e.g. after a git pull):
#   1. Installs Python 3.11+ and adds swap memory on 1 GB machines.
#   2. Makes .venv and installs requirements-server.txt (no browser: this server tailors resumes,
#      it doesn't fill in applications).
#   3. Creates .env and asks for your Gemini key and (optional) Gmail app password.
#   4. Installs a systemd timer that runs `scheduler.py tick` every 15 minutes, which starts
#      `main.py --tailor-only --email` at the times in config.json "schedule" (04:00 and 10:00
#      US Eastern). Missed runs (server restarted) catch up, and a run never happens twice.
#   5. Installs the dashboard as a service on 127.0.0.1:8765 (open it through an SSH tunnel).
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="$(id -un)"
cd "$APP_DIR"
say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

if [ "$(id -u)" -eq 0 ]; then
  echo "Run this as your normal user (e.g. ubuntu), not root. It uses sudo where needed." >&2
  exit 1
fi

say "Installing system packages"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git python3 python3-venv python3-pip tzdata ca-certificates >/dev/null

PY=python3
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  say "Python $(python3 -V | cut -d' ' -f2) is too old; installing python3.11"
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3.11 python3.11-venv >/dev/null
  PY=python3.11
fi

# The free AMD VM has 1 GB of memory. Swap keeps pip and pandas from running out of it.
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$MEM_MB" -lt 3000 ] && ! swapon --show | grep -q .; then
  say "Adding 2 GB of swap (this machine has ${MEM_MB} MB of memory)"
  sudo fallocate -l 2G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null
  sudo swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

say "Installing Python packages into .venv (takes a few minutes the first time)"
[ -x .venv/bin/python ] || "$PY" -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements-server.txt

say "Settings in .env"
[ -f .env ] || cp .env.example .env
chmod 600 .env
set_env() {  # set_env NAME VALUE: replace or add NAME=VALUE in .env
  local name="$1" value="$2"
  if grep -q "^${name}=" .env; then
    NAME="$name" VALUE="$value" .venv/bin/python - <<'PYEOF'
import os, re
p = ".env"
s = open(p, encoding="utf-8").read()
s = re.sub(rf"^{os.environ['NAME']}=.*$", lambda m: f"{os.environ['NAME']}={os.environ['VALUE']}", s, flags=re.M)
open(p, "w", encoding="utf-8").write(s)
PYEOF
  else
    printf '%s=%s\n' "$name" "$value" >> .env
  fi
}
current() { grep -E "^$1=" .env | head -1 | cut -d= -f2- || true; }
if [ -t 0 ]; then
  if [ -z "$(current GEMINI_API_KEY)" ]; then
    read -r -s -p "Paste your Gemini API key (from https://aistudio.google.com/apikey), then Enter: " key; echo
    [ -n "$key" ] && set_env GEMINI_API_KEY "$key"
  else
    echo "GEMINI_API_KEY is already set."
  fi
  if [ -z "$(current EMAIL_IMAP_PASSWORD)" ]; then
    echo "To get each run's resumes by email, enter your Gmail address and a Gmail app password"
    echo "(https://myaccount.google.com/apppasswords). Press Enter to skip."
    read -r -p "Gmail address: " gmail
    if [ -n "$gmail" ]; then
      read -r -s -p "Gmail app password (16 letters): " apppw; echo
      set_env EMAIL_IMAP_HOST imap.gmail.com
      set_env EMAIL_IMAP_USER "$gmail"
      set_env EMAIL_IMAP_PASSWORD "${apppw// /}"
    fi
  else
    echo "Email settings are already set."
  fi
fi

say "Installing the schedule (systemd timer, every 15 minutes)"
sudo tee /etc/systemd/system/job-agent.service >/dev/null <<UNIT
[Unit]
Description=Job Hunter scheduled run check
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
Environment=PYTHONUNBUFFERED=1
ExecStart=${APP_DIR}/.venv/bin/python ${APP_DIR}/scheduler.py tick
UNIT
sudo tee /etc/systemd/system/job-agent.timer >/dev/null <<UNIT
[Unit]
Description=Check every 15 minutes whether a Job Hunter run is due

[Timer]
OnCalendar=*:0/15
Persistent=true

[Install]
WantedBy=timers.target
UNIT
sudo tee /etc/systemd/system/job-agent-dashboard.service >/dev/null <<UNIT
[Unit]
Description=Job Hunter dashboard (127.0.0.1:8765, open it through an SSH tunnel)
After=network-online.target

[Service]
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
Environment=PYTHONUNBUFFERED=1
ExecStart=${APP_DIR}/.venv/bin/python ${APP_DIR}/dashboard.py --no-browser
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now job-agent.timer >/dev/null
sudo systemctl enable job-agent-dashboard.service >/dev/null 2>&1
sudo systemctl restart job-agent-dashboard.service

say "Checking your files"
missing=0
for f in master_resume.txt candidate_profile.json; do
  if [ ! -f "$f" ]; then echo "MISSING: $f"; missing=1; fi
done
[ -n "$(current GEMINI_API_KEY)" ] || { echo "MISSING: GEMINI_API_KEY in .env"; missing=1; }
.venv/bin/python - <<'PYEOF'
import json
s = json.load(open("config.json")).get("schedule", {})
print(f"Schedule: {', '.join(s.get('times', []))} {s.get('timezone', '')}, mode: {s.get('mode', 'apply')}")
if s.get("mode") != "tailor_only":
    print('WARNING: set "mode": "tailor_only" under "schedule" in config.json. This server has no browser to apply with.')
PYEOF

IP=$(curl -s --max-time 5 https://ifconfig.me 2>/dev/null || echo "<server-ip>")
cat <<DONE

Done. The schedule is on; it survives restarts.
$( [ "$missing" -eq 1 ] && printf '%s\n' "Before the first run, copy your files from your Mac (run this ON THE MAC, in the job-agent folder):" \
   "   scp -i <your-key-file> master_resume.txt candidate_profile.json ${RUN_USER}@${IP}:${APP_DIR}/" )

Try a run now:        cd ${APP_DIR} && .venv/bin/python main.py --tailor-only --email
Next runs, history:   .venv/bin/python scheduler.py status
Logs of each run:     ls ${APP_DIR}/logs/
Dashboard: on your Mac run   ssh -i <your-key-file> -L 8765:127.0.0.1:8765 ${RUN_USER}@${IP}
           then open http://127.0.0.1:8765
DONE
