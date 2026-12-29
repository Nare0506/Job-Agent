#!/usr/bin/env bash
# jobastra-share - Your dashboard for a friend to look at: view only, with a password, over HTTPS.
#
#   bash share/jobastra-share.sh install   set it up (safe to run again; makes a new password)
#   bash share/jobastra-share.sh update    new version of the page; same link and password
#   jobastra-share password                choose a new password, or get a random one (the old one stops working)
#   jobastra-share off | on                take the page off the internet, or put it back
#   jobastra-share status                  is it on?
#
# How it works: every minute export.py makes a view-only copy of the live dashboard, with an allow-list
# of its data, in /var/www/jobastra-share. Changes to the dashboard show up there by themselves after a
# git pull. Caddy, a web server, serves that one folder with a password. No code of the job agent runs
# behind the page, so it has no controls to reach. The dashboard stays on 127.0.0.1. fail2ban blocks an
# address for an hour after 10 wrong passwords. Nothing in the job-agent folder is changed.
set -euo pipefail

LIB=/opt/jobastra-share
WEB=/var/www/jobastra-share
CONF=/etc/caddy/jobastra.caddyfile
LOGIN=friend
AGENT_DIR="${AGENT_DIR:-$HOME/job-agent}"
say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }
APT=(sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 -qq)

public_ip() {
  local ip
  ip=$(curl -fs --max-time 5 -H 'Metadata-Flavor: Google' \
    http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip 2>/dev/null) ||
    ip=$(curl -fs --max-time 10 https://ifconfig.me 2>/dev/null) || true
  [[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "couldn't find this server's public IP address."
  echo "$ip"
}

# Two addresses for the same page: the IP address itself, and a name that points to it (sslip.io),
# in case a certificate for one of them can't be issued. Only port 443 is used.
write_conf() {  # write_conf IP PASSWORD, or write_conf IP "" to keep the password
  local hash
  # A light hash keeps strangers' login attempts from slowing down the job agent. Guessing is
  # stopped by fail2ban (see limit_guessing), and only root and Caddy can read the hash.
  if [ -n "$2" ]; then
    hash=$(printf '%s\n' "$2" | caddy hash-password --algorithm bcrypt --bcrypt-cost 10)
  else
    hash=$(sudo awk -v login="$LOGIN" '$1 == login { print $2; exit }' "$CONF")
  fi
  [[ "$hash" == '$2'* ]] || die "couldn't prepare the password."
  sudo install -m 640 -o root -g caddy /dev/null "$CONF"
  sudo tee "$CONF" >/dev/null <<CADDY
{
	default_sni $1
	auto_https disable_redirects
	servers {
		protocols h1 h2
	}
}

https://$1, https://${1//./-}.sslip.io {
	tls {
		issuer acme {
			profile shortlived
			disable_http_challenge
		}
	}
	log
	encode gzip
	header {
		Cache-Control "no-store"
		Content-Security-Policy "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
		Referrer-Policy "no-referrer"
		X-Content-Type-Options "nosniff"
		X-Robots-Tag "noindex, nofollow"
		-Server
	}
	basic_auth bcrypt "JobAstra results" {
		${LOGIN} ${hash}
	}
	root * ${WEB}
	@page {
		method GET HEAD
		path / /index.html /data.json /static/*
	}
	handle @page {
		file_server
	}
	handle {
		respond 404
	}
}
CADDY
}

ask_password() {  # sets PASSWORD; it is typed here so that it is never part of a command
  local again
  echo "Type the new password for your friend, then press Enter. Nothing shows while you type."
  echo "Use at least 8 characters. Or just press Enter to get a strong random one."
  while :; do
    IFS= read -r -s -p "New password: " PASSWORD || die "no password was typed."
    echo
    if [ -z "$PASSWORD" ]; then PASSWORD=$(new_password); return; fi
    if [ "${#PASSWORD}" -lt 8 ] || [ "${#PASSWORD}" -gt 64 ]; then echo "Use 8 to 64 characters."; continue; fi
    if LC_ALL=C grep -q '[^ -~]' <<<"$PASSWORD"; then echo "Use only plain English letters, numbers and symbols."; continue; fi
    IFS= read -r -s -p "Type it again: " again || die "no password was typed."
    echo
    [ "$PASSWORD" = "$again" ] && return
    echo "Those two are different. Start again."
  done
}

# Block an address for an hour after 10 wrong passwords in 10 minutes. Opening the page without
# a password doesn't count, only sending a wrong one (Caddy logs it as "REDACTED").
limit_guessing() {
  local had=yes
  command -v fail2ban-client >/dev/null || had=no
  sudo install -d -m 755 /etc/fail2ban/filter.d /etc/fail2ban/jail.d
  sudo tee /etc/fail2ban/filter.d/jobastra-share.conf >/dev/null <<'FILTER'
[Definition]
failregex = ^.*?"remote_ip":"<HOST>".*"Authorization":\["REDACTED"\].*"status":401\b
journalmatch = _SYSTEMD_UNIT=caddy.service
FILTER
  sudo tee /etc/fail2ban/jail.d/jobastra-share.local >/dev/null <<'JAIL'
[jobastra-share]
enabled = true
backend = systemd
filter = jobastra-share
port = 443
banaction = nftables-multiport
maxretry = 10
findtime = 10m
bantime = 1h
JAIL
  if [ "$had" = no ]; then
    say "Installing the guard against password guessing (fail2ban)"
    # Its default SSH rule stays off: SSH here uses keys, and it could lock you out of your server.
    printf '[sshd]\nenabled = false\n' | sudo tee /etc/fail2ban/jail.d/jobastra-no-sshd.local >/dev/null
    "${APT[@]}" update
    "${APT[@]}" install -y fail2ban python3-systemd nftables >/dev/null
  fi
  sudo systemctl enable fail2ban >/dev/null 2>&1
  sudo systemctl restart fail2ban
  for _ in $(seq 1 15); do
    if sudo fail2ban-client status jobastra-share >/dev/null 2>&1; then return; fi
    sleep 1
  done
  die "the guard against password guessing didn't start, so the password was not changed."
}

new_password() {
  python3 -c 'import secrets
a = "abcdefghjkmnpqrstuvwxyz23456789"
print("-".join("".join(secrets.choice(a) for _ in range(4)) for _ in range(4)))'
}

works() {  # works ADDRESS PASSWORD: a trusted certificate, closed without the password, open with it
  local c=(curl -s -o /dev/null -w '%{http_code}' --max-time 10 --connect-to '::127.0.0.1:443')
  local quoted=${2//\\/\\\\}   # curl reads the password from a quoted line
  quoted=${quoted//\"/\\\"}
  [ "$("${c[@]}" "https://$1/data.json" || true)" = 401 ] &&
    [ "$(printf 'user = "%s:%s"\n' "$LOGIN" "$quoted" | "${c[@]}" -K - "https://$1/data.json" || true)" = 200 ]
}

go_live() {  # go_live IP PASSWORD
  local address=""
  sudo caddy validate --config "$CONF" --adapter caddyfile >/dev/null 2>&1 || die "the web server settings aren't valid."
  sudo systemctl enable caddy >/dev/null 2>&1
  sudo systemctl restart caddy
  say "Getting a security certificate (up to 3 minutes)"
  for _ in $(seq 1 36); do
    if works "$1" "$2"; then address="$1"; break; fi
    if works "${1//./-}.sslip.io" "$2"; then address="${1//./-}.sslip.io"; break; fi
    sleep 5
  done
  if [ -z "$address" ]; then
    sudo journalctl -u caddy -n 200 --no-pager -o cat | grep -E '"level":"(error|warn)"' | tail -4 | cut -c1-500 >&2 || true
    die "no security certificate yet. Check that \"Allow HTTPS traffic\" is ticked and saved for this server in Google Cloud, wait a minute, then run the same command again."
  fi
  cat <<DONE

DONE. Send your friend these three lines:

   Link:      https://${address}
   Username:  ${LOGIN}
   Password:  $2

DONE
}

put_files() {
  local src
  src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  sudo install -d -m 755 "$LIB"
  sudo install -d -m 755 -o "$(id -un)" "$WEB"
  sudo install -m 644 "$src/export.py" "$LIB/export.py"
  sudo install -m 755 "${BASH_SOURCE[0]}" /usr/local/bin/jobastra-share
}

refresh_page() {  # the newest exporter, its schedule, and a first copy of the dashboard
  put_files
  sudo tee /etc/systemd/system/jobastra-share.service >/dev/null <<UNIT
[Unit]
Description=JobAstra: update the view-only results page

[Service]
Type=oneshot
User=$(id -un)
WorkingDirectory=${AGENT_DIR}
ExecStart=${AGENT_DIR}/.venv/bin/python -I ${LIB}/export.py ${AGENT_DIR} ${WEB}
TimeoutStartSec=120
Nice=19
NoNewPrivileges=yes
PrivateNetwork=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=${WEB}
UNIT
  sudo tee /etc/systemd/system/jobastra-share.timer >/dev/null <<UNIT
[Unit]
Description=JobAstra: update the view-only results page every minute

[Timer]
OnCalendar=*:*:00
AccuracySec=5s

[Install]
WantedBy=timers.target
UNIT
  sudo systemctl daemon-reload
  sudo systemctl start jobastra-share.service || {
    sudo journalctl -u jobastra-share -n 8 --no-pager -o cat >&2 || true
    die "couldn't copy the dashboard to the page."
  }
  sudo test -s "$WEB/index.html" && grep -q '"api"' "$WEB/data.json" || die "the page wasn't written."
}

change_password() {
  local ip
  [ -f "$CONF" ] || die "the page isn't installed."
  ask_password
  ip=$(public_ip)
  # Run from a downloaded copy, this also brings the page up to date.
  if [ -f "$(dirname "${BASH_SOURCE[0]}")/export.py" ]; then refresh_page; fi
  limit_guessing
  write_conf "$ip" "$PASSWORD"
  go_live "$ip" "$PASSWORD"
}

update_page() {
  local ip
  [ -f "$CONF" ] || die "the page isn't installed yet. Use install instead of update."
  ip=$(public_ip)
  refresh_page
  [ -f /etc/fail2ban/jail.d/jobastra-share.local ] || limit_guessing
  sudo cp -p "$CONF" "$CONF.before"
  write_conf "$ip" ""
  if ! sudo caddy validate --config "$CONF" --adapter caddyfile >/dev/null 2>&1; then
    sudo mv "$CONF.before" "$CONF"
    die "the web server settings aren't valid, so the old ones stay."
  fi
  sudo rm -f "$CONF.before" "$WEB/icon.svg"
  if systemctl is-active --quiet caddy; then
    sudo systemctl enable jobastra-share.timer >/dev/null 2>&1
    sudo systemctl restart jobastra-share.timer
    sudo systemctl restart caddy
    sleep 2
    systemctl is-active --quiet caddy || die "the web server didn't start again."
    echo "UPDATED. The page now follows your dashboard by itself. The link, username and password are the same as before."
  else
    echo "UPDATED, but the page is off. Turn it on with: jobastra-share on"
  fi
}

install_all() {
  local ip pw
  [ "$(id -u)" -ne 0 ] || die "run this as your normal user, not root."
  [ -f "$AGENT_DIR/main.py" ] || die "there is no job agent in $AGENT_DIR."
  if ! systemctl is-active --quiet caddy && sudo ss -Hltn 'sport = :443' | grep -q .; then
    die "another program on this server already uses port 443."
  fi
  ip=$(public_ip)

  if ! command -v caddy >/dev/null; then
    say "Installing the web server (Caddy)"
    "${APT[@]}" update
    "${APT[@]}" install -y curl gnupg ca-certificates >/dev/null
    curl -fsSL https://dl.cloudsmith.io/public/caddy/stable/gpg.key | sudo gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -fsSL https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
    sudo chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
    # Let Ubuntu's automatic security updates cover Caddy too.
    echo 'Unattended-Upgrade::Origins-Pattern { "site=dl.cloudsmith.io"; };' | sudo tee /etc/apt/apt.conf.d/52jobastra-caddy >/dev/null
    "${APT[@]}" update
    "${APT[@]}" install -y caddy >/dev/null
  fi

  say "Setting up the page"
  refresh_page
  # The page may use a little of the server and can't see your files.
  sudo install -d -m 755 /etc/systemd/system/caddy.service.d
  sudo tee /etc/systemd/system/caddy.service.d/jobastra.conf >/dev/null <<UNIT
[Service]
ExecStart=
ExecStart=/usr/bin/caddy run --config ${CONF} --adapter caddyfile
ExecReload=
CPUQuota=40%
MemoryMax=300M
ProtectHome=yes
Restart=on-failure
RestartSec=10
UNIT
  sudo systemctl daemon-reload
  sudo systemctl enable --now jobastra-share.timer >/dev/null 2>&1
  limit_guessing
  pw=$(new_password)
  write_conf "$ip" "$pw"
  go_live "$ip" "$pw"
}

case "${1:-}" in
  install) install_all ;;
  update) update_page ;;
  password) change_password ;;
  off)
    sudo systemctl disable --now caddy jobastra-share.timer >/dev/null 2>&1 || true
    ! systemctl is-active --quiet caddy || die "the page is still on."
    echo "OFF. Your friend can't open the page any more." ;;
  on)
    sudo systemctl enable --now caddy jobastra-share.timer >/dev/null 2>&1 || die "couldn't start the page."
    echo "ON. The link and password are the same as before." ;;
  status)
    if systemctl is-active --quiet caddy; then echo "ON"; else echo "OFF"; fi ;;
  *) echo "usage: jobastra-share install | update | password | on | off | status" >&2; exit 2 ;;
esac
