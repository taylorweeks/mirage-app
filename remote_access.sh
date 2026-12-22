#!/bin/bash
# Run on the server over SSH by the Mirage app's "Set up a server"
# (launcher/): updates Mirage, installs Tailscale and signs the server in (its sign-in link shows as a button), opens
# the hub (where everyone signs in with their key and code; the dashboard is reached only through it) on the
# internet, then makes
# the first admin's key. Says its results as MIRAGE_ADDRESS, MIRAGE_HUB, MIRAGE_KEY and MIRAGE_CODE lines.
# Safe to run again: each step is skipped when it's done, and the first admin is made only once.
set -euo pipefail
say() { echo "MIRAGE_STEP $*"; }

dir=$(systemctl show mirage -p WorkingDirectory --value 2>/dev/null || true)
if [ -z "$dir" ] || [ ! -d "$dir/.git" ]; then
  echo "Mirage isn't installed as a service here: install it first (README: Set up a Linux server)"
  exit 3
fi
say "Updating Mirage on the server"
(cd "$dir" && .venv/bin/python -m mirage.update >/dev/null)  # (it pulls; a pull that can't is no reason to stop)

# The service as the app needs it: recording and the hub (--server), and a restart that leaves the recording running
start=$(systemctl show mirage -p ExecStart --value)
sudo mkdir -p /etc/systemd/system/mirage.service.d
{
  echo "[Service]"
  echo "KillMode=process"
  if ! grep -q -- "--server" <<<"$start"; then
    echo "ExecStart="
    echo "ExecStart=/bin/bash -c '.venv/bin/python -m mirage.update; exec .venv/bin/python -m mirage --no-browser --server'"
  fi
} | sudo tee /etc/systemd/system/mirage.service.d/app.conf >/dev/null
sudo systemctl daemon-reload

if ! command -v tailscale >/dev/null 2>&1; then
  say "Installing Tailscale on the server (about a minute)"
  curl -fsSL https://tailscale.com/install.sh | sh >/dev/null 2>&1
fi
if ! sudo tailscale status >/dev/null 2>&1; then
  say "Sign in to Tailscale: press the button below"
  sudo tailscale up --ssh --hostname mirage-server
fi
# The dashboard is reached only through the hub (key and code): an earlier setup's `tailscale serve` of it comes off
sudo tailscale serve --https=443 off >/dev/null 2>&1 || true
say "Opening the sign-in address to the internet (if asked, press the button below to allow Funnel)"
sudo tailscale funnel --bg --https=8443 http://127.0.0.1:8767
name=$(tailscale status --json | python3 -c 'import json, sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')

say "Restarting Mirage on the server"
(cd "$dir" && .venv/bin/python -m mirage.hub address "https://$name:8443")
sudo systemctl restart mirage
make=first-admin  # (a new admin key even when there's one: MIRAGE_NEW_ADMIN=1, from the app's "New admin key")
[ -n "${MIRAGE_NEW_ADMIN:-}" ] && make=new-admin
admin=$(cd "$dir" && .venv/bin/python -m mirage.hub "$make" "${MIRAGE_ADMIN_NAME:-Admin}")
echo "$admin"
echo "MIRAGE_HUB https://$name:8443"
echo "MIRAGE_ADDRESS https://$name"
