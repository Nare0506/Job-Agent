#!/usr/bin/env bash
# setup_server.sh - Run JobAstra around the clock on a small Linux server (made for an
# Oracle Cloud Always Free or Google Cloud free tier Ubuntu VM; works on any Ubuntu/Debian server).
#
#   sudo apt-get install -y git && git clone https://github.com/nare0506/job-agent.git && cd job-agent && bash deploy/setup_server.sh
#
# What it does (safe to run again, e.g. after a git pull). config.json "schedule"."mode" decides
# how much it installs:
#   "apply"        everything: tailoring, applying with the browser agent, portal sync. Best with
#                  3 GB+ memory; on 1 GB servers it adds 4 GB of swap and runs slowly. Chromium
#                  runs on a virtual screen (Xvfb) that you can watch and use from your Mac over
#                  VNC, e.g. to log in to job sites.
#   "tailor_only"  find jobs, tailor resumes and email them; no browser (fits the 1 GB AMD server).
#
#   1. Installs Python 3.11+ (and for "apply": Chromium, Xvfb, x11vnc); swap on small machines.
#   2. Makes .venv and installs requirements.txt ("apply") or requirements-server.txt.
#   3. Creates .env and asks for your Gemini key and (optional) Gmail app password.
#   4. Installs a systemd timer that runs `scheduler.py tick` every 15 minutes, which starts the
#      run at the times in config.json "schedule" (04:00 and 10:00 US Eastern). Missed runs
#      (server restarted) catch up, and a run never happens twice.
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

MODE=$(python3 -c 'import json; print(json.load(open("config.json")).get("schedule", {}).get("mode", "apply"))' 2>/dev/null || echo apply)
[ "$MODE" = "tailor_only" ] || [ "$MODE" = "tailor-only" ] && MODE=tailor_only || MODE=apply
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
echo "Mode (config.json schedule.mode): $MODE"
SWAP_GB=2
if [ "$MODE" = "apply" ] && [ "$MEM_MB" -lt 3000 ]; then
  # A 1 GB server (Google Cloud e2-micro, Oracle E2.1.Micro): the browser fits only with plenty of
  # swap, and applications run slowly. The schedule still works; each run just takes longer.
  SWAP_GB=4
  cat >&2 <<WARN

Note: this server has ${MEM_MB} MB of memory. The browser will run, using ${SWAP_GB} GB of swap,
but applications will be slow (several minutes each). If runs fail with out-of-memory errors,
lower "max_applications_per_run" in config.json, or set "mode": "tailor_only".
WARN
fi

say "Installing system packages"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git curl nano python3 python3-venv python3-pip tzdata ca-certificates >/dev/null
if [ "$MODE" = "apply" ]; then
  # A virtual screen for the browser, VNC to see it from your Mac, and fonts so pages render.
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq xvfb x11vnc fonts-liberation fonts-noto-color-emoji >/dev/null
fi

PY=python3
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  say "Python $(python3 -V | cut -d' ' -f2) is too old; installing python3.11"
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3.11 python3.11-venv >/dev/null
  PY=python3.11
fi

# Free 1 GB servers: swap keeps pip, pandas and the browser from running out of memory.
if [ "$MEM_MB" -lt 3000 ] && ! swapon --show | grep -q .; then
  say "Adding ${SWAP_GB} GB of swap (this machine has ${MEM_MB} MB of memory)"
  sudo fallocate -l "${SWAP_GB}G" /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=$((SWAP_GB * 1024)) status=none
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null
  sudo swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

say "Installing Python packages into .venv (takes a few minutes the first time)"
[ -x .venv/bin/python ] || "$PY" -m venv .venv
.venv/bin/pip install -q --upgrade pip
if [ "$MODE" = "apply" ]; then
  .venv/bin/pip install -q -r requirements.txt
  say "Installing Chromium for the browser agent"
  sudo "$APP_DIR/.venv/bin/python" -m playwright install-deps chromium >/dev/null
  .venv/bin/python -m playwright install chromium >/dev/null

  # Ubuntu 23.10+ blocks the browser's security sandbox for programs it doesn't know, and the
  # browser then quits at once ("No usable sandbox"). Allow it for this browser only.
  CHROMIUM=$(.venv/bin/python -c 'from browser_profile import browser_executable; print(browser_executable())')
  browser_starts() {
    local tmp out; tmp=$(mktemp -d)
    out=$(timeout 90 "$CHROMIUM" --headless --disable-gpu --disable-dev-shm-usage --user-data-dir="$tmp" --dump-dom about:blank 2>/dev/null || true)
    rm -rf "$tmp"
    [[ "$out" == *"<html"* ]]
  }
  if ! browser_starts; then
    if [ -d /etc/apparmor.d ] && command -v apparmor_parser >/dev/null; then
      sudo tee /etc/apparmor.d/job-agent-chromium >/dev/null <<PROFILE
abi <abi/4.0>,
include <tunables/global>

profile job-agent-chromium ${HOME}/.cache/ms-playwright/chromium-*/chrome-linux*/chrome flags=(unconfined) {
  userns,
}
PROFILE
      sudo apparmor_parser -r /etc/apparmor.d/job-agent-chromium || sudo rm -f /etc/apparmor.d/job-agent-chromium
    fi
    if browser_starts; then
      echo "Browser: OK (allowed in Ubuntu's security settings)."
    else
      echo "WARNING: the browser doesn't start on this server. This is what it says:" >&2
      timeout 30 "$CHROMIUM" --headless --user-data-dir=/tmp/job-agent-browser-test --dump-dom about:blank 2>&1 | grep -v dbus | head -5 >&2 || true
    fi
  else
    echo "Browser: OK."
  fi
else
  .venv/bin/pip install -q -r requirements-server.txt
fi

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
  for _ in 1 2 3; do
    # Exit 1 = missing or wrong key: ask for it. Exit 2 = couldn't check (e.g. network): move on.
    rc=0; .venv/bin/python llm.py || rc=$?
    [ "$rc" -eq 1 ] || break
    read -r -s -p "Paste your Gemini API key (from https://aistudio.google.com/apikey), then Enter (just Enter to skip): " key; echo
    [ -n "$key" ] || break
    set_env GEMINI_API_KEY "$key"
  done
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

DISPLAY_ENV=""
AFTER_DISPLAY=""
if [ "$MODE" = "apply" ]; then
  say "Virtual screen for the browser (Xvfb :99) and VNC on 127.0.0.1:5900"
  mkdir -p "$HOME/.vnc"
  if [ ! -f "$HOME/.vnc/passwd" ]; then
    VNC_PW=$(.venv/bin/python -c 'import secrets, string; print("".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(8)))')
    x11vnc -storepasswd "$VNC_PW" "$HOME/.vnc/passwd" >/dev/null 2>&1
    echo "$VNC_PW" > "$HOME/.vnc/password.txt"
    chmod 600 "$HOME/.vnc/passwd" "$HOME/.vnc/password.txt"
  fi
  sudo tee /etc/systemd/system/job-agent-display.service >/dev/null <<UNIT
[Unit]
Description=JobAstra virtual screen (Xvfb :99) for the browser

[Service]
User=${RUN_USER}
ExecStart=/usr/bin/Xvfb :99 -screen 0 1280x800x24 -nolisten tcp
Restart=always

[Install]
WantedBy=multi-user.target
UNIT
  sudo tee /etc/systemd/system/job-agent-vnc.service >/dev/null <<UNIT
[Unit]
Description=JobAstra screen over VNC (127.0.0.1:5900 only; reach it through an SSH tunnel)
After=job-agent-display.service
Requires=job-agent-display.service

[Service]
User=${RUN_USER}
ExecStart=/usr/bin/x11vnc -display :99 -localhost -rfbport 5900 -rfbauth ${HOME}/.vnc/passwd -forever -shared -quiet
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
  DISPLAY_ENV="Environment=DISPLAY=:99"
  AFTER_DISPLAY="job-agent-display.service"
fi

say "Installing the schedule (systemd timer, every 15 minutes)"
sudo tee /etc/systemd/system/job-agent.service >/dev/null <<UNIT
[Unit]
Description=JobAstra scheduled run check
After=network-online.target ${AFTER_DISPLAY}
Wants=network-online.target ${AFTER_DISPLAY}

[Service]
Type=oneshot
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
Environment=PYTHONUNBUFFERED=1
${DISPLAY_ENV}
ExecStart=${APP_DIR}/.venv/bin/python ${APP_DIR}/scheduler.py tick
UNIT
sudo tee /etc/systemd/system/job-agent.timer >/dev/null <<UNIT
[Unit]
Description=Check every 15 minutes whether a JobAstra run is due

[Timer]
OnCalendar=*:0/15
Persistent=true

[Install]
WantedBy=timers.target
UNIT
sudo tee /etc/systemd/system/job-agent-dashboard.service >/dev/null <<UNIT
[Unit]
Description=JobAstra dashboard (127.0.0.1:8765, open it through an SSH tunnel)
After=network-online.target ${AFTER_DISPLAY}
Wants=${AFTER_DISPLAY}

[Service]
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
Environment=PYTHONUNBUFFERED=1
${DISPLAY_ENV}
ExecStart=${APP_DIR}/.venv/bin/python ${APP_DIR}/dashboard.py --no-browser
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
if [ "$MODE" = "apply" ]; then
  sudo systemctl enable --now job-agent-display.service job-agent-vnc.service >/dev/null 2>&1 || true
  sleep 3
  for unit in job-agent-display job-agent-vnc; do
    systemctl is-active --quiet "$unit" || { echo "WARNING: $unit isn't running:" >&2; sudo journalctl -u "$unit" -n 5 --no-pager >&2 || true; }
  done
fi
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
PYEOF

if [ "$MODE" = "apply" ]; then
  TRY_CMD="DISPLAY=:99 .venv/bin/python main.py --auto --max-apps 1 --email"
else
  TRY_CMD=".venv/bin/python main.py --tailor-only --email"
fi
IP=$(curl -s --max-time 5 https://ifconfig.me 2>/dev/null || echo "<server-ip>")
cat <<DONE

Done. The schedule is on; it survives restarts.
$( [ "$missing" -eq 1 ] && printf '%s\n' "Before the first run, copy your files from your Mac (run this ON THE MAC, in the job-agent folder):" \
   "   scp -i <your-key-file> master_resume.txt candidate_profile.json ${RUN_USER}@${IP}:${APP_DIR}/" )

Try a run now:        cd ${APP_DIR} && ${TRY_CMD}
Next runs, history:   .venv/bin/python scheduler.py status
Logs of each run:     ls ${APP_DIR}/logs/
Dashboard: on your Mac run   ssh -i <your-key-file> -L 8765:127.0.0.1:8765 -L 5901:127.0.0.1:5900 ${RUN_USER}@${IP}
           then open http://127.0.0.1:8765
DONE
if [ "$MODE" = "apply" ]; then
cat <<DONE
Server screen (to log in to job sites, or watch an application): with that ssh window open,
           on your Mac open Finder > Go > Connect to Server, enter vnc://127.0.0.1:5901
           VNC password: $(cat "$HOME/.vnc/password.txt" 2>/dev/null || echo "see ~/.vnc/password.txt")
           Then click "Log in to job sites" in the dashboard, or run: .venv/bin/python portals.py login
DONE
fi
