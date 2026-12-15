# Engine-1 Trading Terminal (paper mode)

Click-to-trade option terminal for Engine-1. Kotak Neo market data (consumer key only),
paper fills at best bid/ask, risk rules (max loss, trail SL, lock profit, leg SL %) run on
the server every second. Served over HTTPS by Caddy at `https://<ip-with-dashes>.sslip.io`.

Install / update on Engine-1:

    bash <(curl -sL https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/main/terminal/install.sh)

No keys or passwords are stored in this repo; they live in /opt/engine/config/.env.
