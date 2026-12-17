#!/bin/bash
# Read-only: is the new engine code installed, and what does Sensex v3 hold?
cd /opt/engine/terminal
echo "installed engine.py: $(grep -c _track_range engine.py) range-code, $(grep -c 'only SOLD legs' engine.py) stale-fix | index.html range: $(grep -c mrng static/index.html)"
echo "github  engine.py:   $(curl -s "https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/main/terminal/engine.py?$(date +%s)" | grep -c _track_range) range-code"
echo "terminal started: $(systemctl show terminal -p ActiveEnterTimestamp --value)"
sudo /opt/engine/venv/bin/python - <<'PY'
import sqlite3, json, datetime
day = (datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
a = sqlite3.connect("file:/opt/engine/data/algo.db?mode=ro", uri=True)
for s in ("Sensex Straddle v3", "Sensex Vwap"):
    r = a.execute("SELECT state FROM algo_state WHERE strat=? AND day=?", (s, day)).fetchone()
    st = json.loads(r[0]) if r else {}
    print("V3" if "v3" in s else "VWAP", {k: st.get(k) for k in ("CE", "PE", "lots", "peak", "done")}, "| keys:", sorted(st)[:12])
PY
echo "--- errors"; tail -300 /opt/engine/logs/terminal.log | grep -i -E "error|traceback" | tail -5
echo DIAG-DONE
