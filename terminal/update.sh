#!/bin/bash
# Update the Engine-1 terminal + desk code and restart it. Keeps password and paper trades.
#   bash <(curl -sL https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/main/terminal/update.sh)
set -e
REPO=https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/main/terminal
DIR=/opt/engine/terminal
mkdir -p $DIR/static
for f in app.py market.py paper.py desk.py engine.py mock_kotak.py static/index.html static/login.html static/desk.html static/apple-touch-icon.png static/icon-512.png; do
  curl -sfL "$REPO/$f?$(date +%s)" -o "$DIR/$f"
done
sudo systemctl restart terminal
sleep 3
echo "UPDATED - terminal is $(systemctl is-active terminal)"
