"""OI tools: today's minute-by-minute option chain from the recorder DB (chain_snap), per underlying.

Cached and read incrementally (only new minutes are parsed), so a phone refresh is cheap.
"""
import json
import os
import sqlite3
import threading

from market import RECORDER_DB, now_ist, straddle_of

WINDOW = 15          # strikes either side of the latest ATM sent to the phone


class Tools:
    def __init__(self, market):
        self.m = market
        self.cache = {}              # und -> {"day", "last", "mins": [(hhmm, synth, {k: (co, po, cl, pl)}, expiry)]}
        self.lock = threading.Lock()

    def _load(self, und):
        day = now_ist().strftime("%Y-%m-%d")
        c = self.cache.get(und)
        if not c or c["day"] != day:
            c = self.cache[und] = {"day": day, "last": day + " 00:00", "mins": []}
        if not os.path.exists(RECORDER_DB):
            return c
        db = sqlite3.connect(f"file:{RECORDER_DB}?mode=ro", uri=True, timeout=5)
        try:
            rows = db.execute("SELECT ts, payload FROM chain_snap WHERE label=? AND ok=1 AND ts>? AND ts LIKE ? ORDER BY ts",
                              (und, c["last"], day + "%")).fetchall()
        finally:
            db.close()
        for ts, payload in rows:
            c["last"] = ts
            try:
                chain, _, exp = self.m._parse_chain(json.loads(payload), und)
            except Exception:
                continue
            st = straddle_of(chain)
            if not st:
                continue
            snap = {}
            for k, legs in chain.items():
                ce, pe = legs.get("CE") or {}, legs.get("PE") or {}
                snap[k] = (ce.get("oi") or 0, pe.get("oi") or 0, ce.get("ltp") or 0, pe.get("ltp") or 0)
            c["mins"].append((ts[11:16], st["synth"], snap, exp, st["strike"]))
        return c

    def series(self, und):
        with self.lock:
            c = self._load(und)
            mins = list(c["mins"])
        if not mins:
            return {"und": und, "t": [], "msg": "No recorder data for today yet. It fills in from the first minute of the session."}
        exp = mins[-1][3]
        mins = [m for m in mins if m[3] == exp]          # one expiry only (recorder follows the nearest)
        atm = mins[-1][4]
        ks = sorted({k for m in mins for k in m[2]})
        if atm in ks:
            i = ks.index(atm)
            ks = ks[max(0, i - WINDOW): i + WINDOW + 1]

        def col(j):
            return [[(m[2].get(k) or (None,) * 4)[j] for k in ks] for m in mins]

        with self.m.lock:
            vc = dict(self.m.candles.get("VIX", {}))
        vix = [(vc.get(m[0]) or [None] * 4)[3] for m in mins] if not und in ("CRUDEOILM", "GOLDM") else []
        return {"und": und, "expiry": exp, "atm": atm, "k": ks, "vix": vix,
                "t": [m[0] for m in mins], "spot": [m[1] for m in mins],
                "co": col(0), "po": col(1), "cl": col(2), "pl": col(3)}
