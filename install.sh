#!/bin/bash
# Engine-1 recorder installer. Run with:
#   bash <(curl -sL https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/main/install.sh)
set -e
REPO=https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/main

sudo mkdir -p /opt/engine/data /opt/engine/logs /opt/engine/config
sudo chown -R ubuntu:ubuntu /opt/engine
curl -sfL "$REPO/recorder.py" -o /opt/engine/recorder.py
curl -sfL "$REPO/status.sh" -o /opt/engine/status.sh
chmod +x /opt/engine/status.sh

ENV=/opt/engine/config/.env
touch "$ENV"; chmod 600 "$ENV"
if ! grep -q '^KOTAK_CONSUMER_KEY=.\+' "$ENV"; then
  echo
  read -r -s -p "Paste your Kotak consumer key (hidden), then press return: " KEY </dev/tty
  echo
  grep -v '^KOTAK_CONSUMER_KEY=' "$ENV" > "$ENV.tmp" || true
  echo "KOTAK_CONSUMER_KEY=$KEY" >> "$ENV.tmp"
  mv "$ENV.tmp" "$ENV"; chmod 600 "$ENV"
fi

sudo tee /etc/systemd/system/recorder.service >/dev/null <<'EOF'
[Unit]
Description=Engine-1 market data recorder
After=network-online.target
Wants=network-online.target

[Service]
User=ubuntu
ExecStart=/opt/engine/venv/bin/python /opt/engine/recorder.py
Restart=always
RestartSec=10
StandardOutput=append:/opt/engine/logs/recorder.log
StandardError=append:/opt/engine/logs/recorder.log

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now recorder
sleep 3
echo
echo "=== RECORDER INSTALLED ==="
systemctl is-active recorder
tail -3 /opt/engine/logs/recorder.log
