#!/bin/bash
# Prints why CrudeoilM isn't trading on Engine-1 (read-only).
sudo /opt/engine/venv/bin/python - <<'PY'
import sqlite3, json, sys
sys.path.insert(0, "/opt/engine/terminal")
db = sqlite3.connect("file:/opt/engine/data/market.db?mode=ro", uri=True)
rows = db.execute("SELECT ts, ok, substr(payload,1,160) FROM chain_snap WHERE label='CRUDEOILM' ORDER BY ts DESC LIMIT 3").fetchall()
print("RECORDER last 3 crude rows:")
for r in rows: print(" ", r[0], "ok" if r[1] else "FAIL", r[2] if not r[1] else "")
ok = db.execute("SELECT ts, payload FROM chain_snap WHERE label='CRUDEOILM' AND ok=1 ORDER BY ts DESC LIMIT 1").fetchone()
if ok:
    try:
        from desk import parse_chain, atm_of
        ch, lot, exp = parse_chain(json.loads(ok[1]), "CRUDEOILM")
        print("LAST GOOD:", ok[0], "strikes", len(ch), "expiry", exp, "synth", atm_of(ch))
    except Exception as e:
        print("PARSE ERROR", repr(e))
a = sqlite3.connect("file:/opt/engine/data/algo.db?mode=ro", uri=True)
print("ENGINE LOG (crude):")
for r in a.execute("SELECT ts,msg FROM algo_events WHERE strat LIKE 'Crude%' ORDER BY id DESC LIMIT 4"): print(" ", r[0], r[1][:300])
PY
sudo journalctl -u terminal --since "-15 min" --no-pager 2>/dev/null | grep -i -m5 "crude\|error\|traceback"
echo DIAG-DONE
