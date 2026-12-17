#!/bin/bash
# Read-only: confirm the 17 Dec SL fix is installed and show the last engine events.
cd /opt/engine/terminal
echo "CHECK sl-fix:$(grep -c ltp_fresh engine.py) stale-fix:$(grep -c 'only SOLD legs' engine.py) range:$(grep -c mrng static/index.html) backoff:$(grep -c cool_until market.py)"
echo "terminal started: $(systemctl show terminal -p ActiveEnterTimestamp --value)"
sleep 20
sudo /opt/engine/venv/bin/python - <<'PY'
import sqlite3
a = sqlite3.connect("file:/opt/engine/data/algo.db?mode=ro", uri=True)
for r in a.execute("SELECT ts,strat,msg FROM algo_events ORDER BY id DESC LIMIT 8"):
    print("LOG", r[0][11:16], r[1][:14], "|", r[2][:90])
PY
echo DIAG-DONE
