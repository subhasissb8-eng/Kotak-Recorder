#!/bin/bash
# Read-only: why CrudeoilM hasn't sold its straddle on Engine-1.
cd /opt/engine/terminal && sudo /opt/engine/venv/bin/python - <<'PY'
import sqlite3, sys
sys.path.insert(0, ".")
import desk, engine
from market import now_ist
d = desk.Desk(None)
pts = d.history("CRUDEOILM")
print("minutes recorded today:", len(pts), "| last:", pts[-1][0] if pts else None, "| expiries in data:", sorted({p[2] for p in pts}))
if pts:
    t, ch, exp = pts[-1]
    a = desk.atm_of(ch)
    print("synth:", a)
    print("strikes:", min(ch), "to", max(ch), "count", len(ch))
    for k in sorted(ch):
        if 6800 <= k <= 7400:
            c, p = ch[k].get("CE"), ch[k].get("PE")
            print(f"  {k:g}  CE {c and c['ltp']} vol {c and c.get('vol')}   PE {p and p['ltp']} vol {p and p.get('vol')}")
    class M: pass
    ctx = engine.Ctx(M(), d, None)
    atm = int(round(a["synth"] / 100.0)) * 100 if a else None
    print("engine ATM:", atm, "-> bars5:", ctx.bars5("CRUDEOILM", [(atm, "CE"), (atm, "PE")], 540) if atm else None)
a = sqlite3.connect("file:/opt/engine/data/algo.db?mode=ro", uri=True)
for r in a.execute("SELECT ts,msg FROM algo_events WHERE strat LIKE 'Crude%' ORDER BY id DESC LIMIT 3"): print("LOG", r[0][11:], r[1][:200])
PY
echo DIAG-DONE
