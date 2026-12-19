#!/bin/bash
# Update the Engine-1 terminal + desk code and restart it. Keeps password and paper trades.
#   bash <(curl -sL https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/main/terminal/update.sh)
set -e
# 17 Dec 2026: fetch by exact commit, not "main" - GitHub's raw cache served a stale index.html for minutes
# 19 Dec 2026: retry the commit lookup, and add a cache-buster to every file fetch, so a stale copy is never installed
for i in 1 2 3; do
  SHA=$(curl -sf -H "Cache-Control: no-cache" "https://api.github.com/repos/subhasissb8-eng/Kotak-Recorder/commits/main?t=$(date +%s)" | grep -m1 '"sha"' | cut -d'"' -f4)
  [ -n "$SHA" ] && break; sleep 3
done
REF=${SHA:-main}
REPO=https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/$REF/terminal
echo "Updating to ${REF:0:7}"
DIR=/opt/engine/terminal
mkdir -p $DIR/static
# Face ID sign-in (passkeys) needs the webauthn package - install first so a failure stops before any file changes
/opt/engine/venv/bin/pip install -q "webauthn>=2.2,<4"
for f in app.py passkey.py market.py paper.py desk.py engine.py tools.py history.py mock_kotak.py static/index.html static/login.html static/desk.html static/apple-touch-icon.png static/icon-512.png; do
  curl -sfL "$REPO/$f?t=$(date +%s)" -o "$DIR/$f"
done
# one-time: 2 GB swap so the server doesn't freeze when memory runs out
if ! swapon --show | grep -q /swapfile; then
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi
# recorder too (same repo)
curl -sfL "https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/$REF/recorder.py" -o /tmp/recorder.py && python3 -m py_compile /tmp/recorder.py && sudo cp /tmp/recorder.py /opt/engine/recorder.py && sudo systemctl restart recorder
touch /opt/engine/data/planned_restart   # code update: not an unplanned restart
sudo systemctl restart terminal
sleep 3
echo "UPDATED - terminal is $(systemctl is-active terminal), recorder is $(systemctl is-active recorder)"
free -m | awk '/Mem|Swap/{print $1, $2" MB total,", $7?$7" MB free":$4" MB free"}'
