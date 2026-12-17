#!/bin/bash
# Read-only: loop alive? restarts? health incidents and last events.
cd /opt/engine/terminal
echo "CHECK restarts-today:$(systemctl show terminal -p NRestarts --value) started:$(systemctl show terminal -p ActiveEnterTimestamp --value | cut -c16-23) now:$(TZ=Asia/Kolkata date +%H:%M:%S) wd120:$(grep -c '> 120' engine.py)"
sudo /opt/engine/venv/bin/python - <<'PY'
import json, sqlite3
try:
    b = json.load(open("/opt/engine/data/engine_beat.json")); print("LOOP beat at", b["at"])
except Exception as e:
    print("LOOP: no heartbeat", e)
a = sqlite3.connect("file:/opt/engine/data/algo.db?mode=ro", uri=True)
try:
    for r in a.execute("SELECT ts,kind,msg FROM health ORDER BY rowid DESC LIMIT 6"):
        print("HEALTH", r[0][:5], r[1], "|", r[2][:70])
except Exception as e:
    print("HEALTH n/a", e)
for r in a.execute("SELECT ts,strat,msg FROM algo_events ORDER BY id DESC LIMIT 4"):
    print("LOG", r[0][11:16], r[1][:12], "|", r[2][:60])
PY
echo "QUOTES: $(grep -c "client rebuilt" /opt/engine/logs/terminal.log) reconnects in log"; echo "--- last errors"; tail -400 /opt/engine/logs/terminal.log | grep -iE "traceback|error\b|Error:" | grep -v neo_api_client | tail -4 | cut -c1-160
echo DIAG-DONE
