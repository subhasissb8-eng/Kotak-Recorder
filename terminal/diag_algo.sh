#!/bin/bash
# Read-only: what the Engine-1 paper strategy engine is doing today.
echo "terminal: $(systemctl is-active terminal) | recorder: $(systemctl is-active recorder) | now: $(TZ=Asia/Kolkata date +%H:%M)"
sudo /opt/engine/venv/bin/python - <<'PY'
import sqlite3, json, datetime
day = (datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
a = sqlite3.connect("file:/opt/engine/data/algo.db?mode=ro", uri=True)
en = a.execute("SELECT state FROM algo_state WHERE strat='_enabled'").fetchone()
print("ON/OFF:", en[0] if en else "(never set = all ON)")
for s, st in a.execute("SELECT strat, state FROM algo_state WHERE day=?", (day,)):
    try: print("STATE", s, "->", json.loads(st).get("status"))
    except Exception: print("STATE", s, st[:120])
print("trades today:", a.execute("SELECT COUNT(*) FROM algo_trades WHERE day=?", (day,)).fetchone()[0])
for r in a.execute("SELECT ts,strat,msg FROM algo_events ORDER BY id DESC LIMIT 12"):
    print("LOG", r[0][5:16], r[1], "|", r[2][:160])
PY
echo "--- terminal errors (last 15 min)"
sudo journalctl -u terminal --since "15 min ago" --no-pager | grep -i -E "error|traceback|exception" | tail -8
echo DIAG-DONE
