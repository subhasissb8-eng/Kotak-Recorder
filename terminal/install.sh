#!/bin/bash
# Engine-1 Trading Terminal (paper mode) installer. Run on Engine-1 with:
#   bash <(curl -sL https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/main/terminal/install.sh)
# Safe to re-run: it updates the code and keeps your password and paper trades.
set -e
REPO=https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/main/terminal
DIR=/opt/engine/terminal
ENV=/opt/engine/config/.env

echo "1/5 Downloading terminal code..."
mkdir -p $DIR/static
for f in app.py passkey.py market.py paper.py desk.py engine.py mock_kotak.py static/index.html static/login.html static/desk.html static/apple-touch-icon.png static/icon-512.png; do
  curl -sfL "$REPO/$f?$(date +%s)" -o "$DIR/$f"
done

echo "2/5 Installing Python packages..."
/opt/engine/venv/bin/pip install -q "fastapi>=0.110" "uvicorn>=0.29" "webauthn>=2.2,<4"

echo "3/5 Setting password..."
touch "$ENV"; chmod 600 "$ENV"
if ! grep -q '^TERMINAL_PASSWORD=' "$ENV"; then
  echo "TERMINAL_PASSWORD=$(tr -dc 'a-hj-km-np-z2-9' </dev/urandom | head -c 10)" >> "$ENV"
  echo "TERMINAL_SECRET=$(tr -dc 'a-zA-Z0-9' </dev/urandom | head -c 40)" >> "$ENV"
fi
grep -q '^NTFY_TOPIC=' "$ENV" || echo "NTFY_TOPIC=engine1-e2cb0a7b6cb8" >> "$ENV"

echo "4/5 Starting terminal service..."
sudo tee /etc/systemd/system/terminal.service >/dev/null <<'EOF'
[Unit]
Description=Engine-1 Trading Terminal (paper)
After=network-online.target
Wants=network-online.target

[Service]
User=ubuntu
WorkingDirectory=/opt/engine/terminal
Environment=TZ=Asia/Kolkata
ExecStart=/opt/engine/venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 8767
Restart=always
RestartSec=5
StandardOutput=append:/opt/engine/logs/terminal.log
StandardError=append:/opt/engine/logs/terminal.log

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable terminal >/dev/null 2>&1
sudo systemctl restart terminal

echo "5/5 Setting up HTTPS (Caddy)..."
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a NEEDRESTART_SUSPEND=1
if ! command -v caddy >/dev/null; then
  sudo -E apt-get install -y -q debian-keyring debian-archive-keyring apt-transport-https curl >/dev/null
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  sudo -E apt-get update -q >/dev/null && sudo -E apt-get install -y -q caddy >/dev/null
fi
if sudo ufw status | grep -q "Status: active"; then sudo ufw allow 22/tcp >/dev/null; sudo ufw allow 80/tcp >/dev/null; sudo ufw allow 443/tcp >/dev/null; fi
IP=$(curl -s https://checkip.amazonaws.com | tr -d '\n')
HOST="${IP//./-}.sslip.io"
echo "$HOST {
  reverse_proxy 127.0.0.1:8767
}" | sudo tee /etc/caddy/Caddyfile >/dev/null
sudo systemctl restart caddy

sleep 4
echo
echo "================ TERMINAL READY ================"
echo "Service : $(systemctl is-active terminal)"
echo "Open    : https://$HOST"
echo "Password: $(grep '^TERMINAL_PASSWORD=' $ENV | cut -d= -f2)"
echo "================================================"
tail -2 /opt/engine/logs/terminal.log
