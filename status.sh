#!/bin/bash
# Quick health check: is the recorder running, and what did it save today?
echo "Service: $(systemctl is-active recorder)"
/opt/engine/venv/bin/python - <<'EOF'
import sqlite3, datetime
db = sqlite3.connect("/opt/engine/data/market.db")
today = datetime.datetime.now().strftime("%Y-%m-%d")
rows = db.execute(
    "SELECT label, SUM(ok), COUNT(*), MAX(ts) FROM chain_snap WHERE ts LIKE ? GROUP BY label",
    (today + "%",),
).fetchall()
print(f"Today {today}:")
for label, ok, n, last in rows or [("-", 0, 0, "no data yet")]:
    print(f"  {label:10s} ok {ok}/{n}  last {last}")
EOF
tail -2 /opt/engine/logs/recorder.log
