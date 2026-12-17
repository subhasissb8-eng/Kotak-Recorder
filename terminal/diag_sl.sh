#!/bin/bash
# Read-only: is the strategy loop alive, and what does each strategy hold?
cd /opt/engine/terminal
echo "CHECK timeout:$(grep -c TimeoutClient app.py) resync:$(grep -c RESYNC engine.py) started:$(systemctl show terminal -p ActiveEnterTimestamp --value | cut -c16-23) now:$(TZ=Asia/Kolkata date +%H:%M:%S)"
sudo /opt/engine/venv/bin/python - <<'PY'
import json, sqlite3
try:
    b = json.load(open("/opt/engine/data/engine_beat.json"))
    print("LOOP alive at", b["at"])
    for n, s in b["strats"].items():
        print(" ", n[:16], "on" if s.get("on") else "OFF", "DONE" if s.get("done") else "live", s.get("open"), s.get("err") or "")
except Exception as e:
    print("LOOP: no heartbeat yet", e)
a = sqlite3.connect("file:/opt/engine/data/algo.db?mode=ro", uri=True)
for r in a.execute("SELECT ts,strat,msg FROM algo_events ORDER BY id DESC LIMIT 8"):
    print("LOG", r[0][11:16], r[1][:12], "|", r[2][:70])
PY
echo DIAG-DONE
