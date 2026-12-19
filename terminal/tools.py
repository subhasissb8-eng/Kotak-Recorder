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

    def days(self, und, n=40):
        """19 Dec 2026: recorded sessions for this underlying, newest first (for the day picker)."""
        if not os.path.exists(RECORDER_DB):
            return []
        db = sqlite3.connect(f"file:{RECORDER_DB}?mode=ro", uri=True, timeout=5)
        try:
            rows = db.execute("SELECT DISTINCT substr(ts,1,10) d FROM chain_snap WHERE label=? AND ok=1 ORDER BY d DESC LIMIT ?",
                              (und, n)).fetchall()
        finally:
            db.close()
        return [r[0] for r in rows]

    def _load(self, und, day=None):
        day = day or now_ist().strftime("%Y-%m-%d")
        key = (und, day)
        c = self.cache.get(key)
        if not c:
            if len(self.cache) > 12:                 # keep memory small: drop old past-day caches
                self.cache.pop(next(iter(self.cache)))
            c = self.cache[key] = {"day": day, "last": day + " 00:00", "mins": []}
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
                raw = json.loads(payload)
                chain, _, exp = self.m._parse_chain(raw, und)
            except Exception:
                continue
            st = straddle_of(chain)
            if not st:
                continue
            try:                                            # back-filled days carry the real index close
                ix = float(((raw.get("data") or {}).get("common_data") or {}).get("spot") or 0)
            except Exception:
                ix = 0
            if ix > 0:
                st = dict(st, synth=ix)
            snap = {}
            good = c.setdefault("good", {})                 # last sane value per (strike, field)
            for k, legs in chain.items():
                ce, pe = legs.get("CE") or {}, legs.get("PE") or {}
                vals = []
                for f, v, hi in (("co", ce.get("oi"), 5e9), ("po", pe.get("oi"), 5e9),
                                 ("cl", ce.get("ltp"), 1e7), ("pl", pe.get("ltp"), 1e7)):
                    try:
                        v = float(v or 0)
                    except (TypeError, ValueError):
                        v = 0.0
                    # 19 Dec 2026: Kotak sometimes sends junk (e.g. 2.7e18 OI at 14:30 on 18 Dec) - keep the last sane value
                    if not (0 <= v < hi):
                        v = good.get((k, f), 0.0)
                    elif v > 0:
                        good[(k, f)] = v
                    vals.append(v)
                snap[k] = tuple(vals)
            c["mins"].append((ts[11:16], st["synth"], snap, exp, st["strike"]))
        return c

    def series(self, und, day=None):
        today = now_ist().strftime("%Y-%m-%d")
        with self.lock:
            days = self.days(und)
            c = self._load(und, day)
            mins = list(c["mins"])
            if not mins and not day and days:            # weekend / before 09:15: show the last session
                day = days[0] if days[0] != today else (days[1] if len(days) > 1 else None)
                if day:
                    c = self._load(und, day)
                    mins = list(c["mins"])
        if not mins:
            return {"und": und, "t": [], "days": days, "day": day or today,
                    "msg": "No recorder data for this day. It fills in from the first minute of the session."}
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
        if (day or today) != today:
            vix = []                                         # VIX candles are kept for today only
        return {"und": und, "expiry": exp, "atm": atm, "k": ks, "vix": vix, "days": days, "day": day or today,
                "past": (day or today) != today,
                "t": [m[0] for m in mins], "spot": [m[1] for m in mins],
                "co": col(0), "po": col(1), "cl": col(2), "pl": col(3)}
