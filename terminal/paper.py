"""Paper broker + server-side risk engine.

Every fill is a row in `trades`. Positions, average price and realised P&L
are rebuilt from trades (average-cost method), so nothing can drift.
Risk rules run on Engine-1 after every quote cycle, not in the browser.
"""
import json
import sqlite3
import threading
import time
import urllib.request

from market import fnum, market_open, now_ist

DEFAULT_RISK = {
    "max_loss_on": False, "max_loss": 5000,
    "trail_on": False, "trail_every": 500, "trail_by": 500,
    "lock_on": False, "lock_at": 3000, "lock_min": 1000,
    "leg_sl_on": False, "leg_sl_pct": 50,
}
STALE_SECS = 15


class Paper:
    def __init__(self, path, market, ntfy_topic=""):
        self.m = market
        self.ntfy = ntfy_topic
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(
            """CREATE TABLE IF NOT EXISTS trades (
                   id INTEGER PRIMARY KEY, ts TEXT, day TEXT, neo TEXT, symbol TEXT,
                   und TEXT, expiry TEXT, strike REAL, otype TEXT, lot INTEGER,
                   side TEXT, qty INTEGER, price REAL, src TEXT, tag TEXT);
               CREATE TABLE IF NOT EXISTS events (
                   id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, msg TEXT);
               CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);"""
        )
        self.db.commit()
        self.risk = {**DEFAULT_RISK, **json.loads(self._kv("risk") or "{}")}
        st = json.loads(self._kv("risk_state") or "{}")
        self.rs = {"day": st.get("day"), "peak": st.get("peak", 0.0),
                   "tripped": st.get("tripped", ""), "stop": None, "warn": ""}

    # ------------------------------------------------------------------ kv
    def _kv(self, k, v=None):
        with self.lock:
            return self._kv_raw(k, v)

    def _kv_raw(self, k, v=None):
        if v is None:
            r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
            return r[0] if r else None
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, v))
        self.db.commit()

    def event(self, kind, msg, push=False):
        with self.lock:
            self._event_raw(kind, msg)
        if push and self.ntfy:
            threading.Thread(target=self._push, args=(msg,), daemon=True).start()

    def _event_raw(self, kind, msg):
        self.db.execute("INSERT INTO events(ts,kind,msg) VALUES (?,?,?)",
                        (now_ist().strftime("%Y-%m-%d %H:%M:%S"), kind, msg))
        self.db.commit()

    def _push(self, msg):
        try:
            req = urllib.request.Request(f"https://ntfy.sh/{self.ntfy}", data=msg.encode(),
                                         headers={"Title": "Terminal (paper)", "Priority": "high"})
            urllib.request.urlopen(req, timeout=10)
        except Exception:
            pass

    # -------------------------------------------------------------- orders
    def order(self, neo, side, qty, tag="manual"):
        """Market order, filled at best bid/ask. Returns (ok, message)."""
        side = side.upper()
        if side not in ("BUY", "SELL") or qty <= 0:
            return False, "bad order"
        meta = self.m.meta.get(neo)
        if not meta:
            return False, "unknown instrument"
        px, src = self.m.best_price(neo, side)
        if px <= 0:
            self.event("REJECT", f"{side} {qty} {meta['symbol']}: no price")
            return False, "no price available"
        if not market_open(und=meta["und"]):
            src += "/after-hours"
        t = now_ist()
        with self.lock:
            self.db.execute(
                "INSERT INTO trades(ts,day,neo,symbol,und,expiry,strike,otype,lot,side,qty,price,src,tag)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t.strftime("%Y-%m-%d %H:%M:%S"), t.strftime("%Y-%m-%d"), neo, meta["symbol"], meta["und"],
                 meta["expiry"], meta["strike"], meta["type"], meta["lot"], side, int(qty), px, src, tag))
            self.db.commit()
        msg = f"{side} {qty} {meta['symbol']} @ {px:.2f} ({tag})"
        self.event("FILL", msg)
        return True, msg

    # ----------------------------------------------------------- positions
    def positions(self):
        """Per instrument: net qty (+long/-short), avg, ltp, unrealised, realised today."""
        today = now_ist().strftime("%Y-%m-%d")
        pos = {}
        with self.lock:
            rows = self.db.execute(
                "SELECT neo,symbol,und,expiry,strike,otype,lot,side,qty,price,day FROM trades ORDER BY id").fetchall()
        for (neo, sym, und, exp, k, ot, lot, side, qty, px, day) in rows:
            p = pos.setdefault(neo, {"neo": neo, "symbol": sym, "und": und, "expiry": exp, "strike": k,
                                     "type": ot, "lot": lot, "qty": 0, "avg": 0.0, "realised": 0.0,
                                     "realised_today": 0.0, "traded_today": False})
            q = qty if side == "BUY" else -qty
            if day == today:
                p["traded_today"] = True
            if p["qty"] == 0 or (p["qty"] > 0) == (q > 0):           # open / add
                tot = p["qty"] + q
                p["avg"] = (p["avg"] * abs(p["qty"]) + px * abs(q)) / abs(tot)
                p["qty"] = tot
            else:                                                   # reduce / flip
                close = min(abs(q), abs(p["qty"]))
                pnl = (px - p["avg"]) * close * (1 if p["qty"] > 0 else -1)
                p["realised"] += pnl
                if day == today:
                    p["realised_today"] += pnl
                left = p["qty"] + q
                if left == 0:
                    p["qty"], p["avg"] = 0, 0.0
                elif (left > 0) != (p["qty"] > 0):                   # flipped
                    p["qty"], p["avg"] = left, px
                else:
                    p["qty"] = left
        now = time.time()
        for p in pos.values():
            ltp, ts = self.m.price(p["neo"])
            p["ltp"] = ltp
            p["age"] = round(now - ts, 1) if ts else None
            p["unreal"] = (ltp - p["avg"]) * p["qty"] if p["qty"] and ltp else 0.0
        return pos

    def held(self):
        return [n for n, p in self.positions().items() if p["qty"]]

    def summary(self, pos=None):
        pos = pos if pos is not None else self.positions()
        open_ = [p for p in pos.values() if p["qty"]]
        realised = sum(p["realised_today"] for p in pos.values())
        unreal = sum(p["unreal"] for p in open_)
        credit = sum(-p["qty"] * p["avg"] for p in open_)
        value = sum(-p["qty"] * p["ltp"] for p in open_)
        calls = sum(-p["qty"] * p["ltp"] for p in open_ if p["type"] == "CE")
        puts = sum(-p["qty"] * p["ltp"] for p in open_ if p["type"] == "PE")
        return {
            "mtm": round(realised + unreal, 2), "realised": round(realised, 2), "unreal": round(unreal, 2),
            "credit": round(credit, 2), "captured_pct": round((credit - value) / credit * 100, 1) if credit > 0 else 0,
            "max_profit": round(credit + realised, 2) if credit > 0 else None,
            "calls": round(calls, 2), "puts": round(puts, 2), "open_legs": len(open_),
        }

    # -------------------------------------------------------------- actions
    def exit_leg(self, neo, frac=1.0, tag="exit"):
        p = self.positions().get(neo)
        if not p or not p["qty"]:
            return False, "no open position"
        lots = abs(p["qty"]) // p["lot"]
        q = max(1, int(round(lots * frac))) * p["lot"] if frac < 1 else abs(p["qty"])
        q = min(q, abs(p["qty"]))
        return self.order(neo, "BUY" if p["qty"] < 0 else "SELL", q, tag)

    def exit_all(self, tag="exit all"):
        msgs = []
        for neo in self.held():
            ok, msg = self.exit_leg(neo, 1.0, tag)
            msgs.append(msg)
        return True, "; ".join(msgs) or "nothing to exit"

    def add(self, neo, lots):
        p = self.positions().get(neo)
        if not p or not p["qty"]:
            return False, "no open position"
        return self.order(neo, "BUY" if p["qty"] > 0 else "SELL", int(lots) * p["lot"], "add")

    def move(self, neo, strike=None, steps=0, frac=1.0):
        """Shift a leg to a new strike. steps>0 = further OTM (away), steps<0 = closer."""
        p = self.positions().get(neo)
        if not p or not p["qty"]:
            return False, "no open position"
        if strike is None:
            strikes = self.m.strikes_for(p["und"], p["expiry"])
            if p["strike"] not in strikes:
                return False, "strike list not loaded - open this underlying's chain first"
            i = strikes.index(p["strike"])
            j = i + (steps if p["type"] == "CE" else -steps)
            if not 0 <= j < len(strikes):
                return False, "no strike that far"
            strike = strikes[j]
        strike = float(strike)
        if strike == p["strike"]:
            return False, "same strike"
        new = self.m.find(p["und"], p["expiry"], strike, p["type"])
        if not new:
            return False, f"{strike:g} {p['type']} not found"
        lots = abs(p["qty"]) // p["lot"]
        q = (max(1, int(round(lots * frac))) * p["lot"]) if frac < 1 else abs(p["qty"])
        side_open = "SELL" if p["qty"] < 0 else "BUY"
        ok1, m1 = self.order(neo, "BUY" if side_open == "SELL" else "SELL", q, "move-exit")
        if not ok1:
            return False, f"move stopped: exit failed ({m1})"
        ok2, m2 = self.order(new, side_open, q, "move-entry")
        if not ok2:
            self.event("WARN", f"HALF-DONE MOVE: exited {p['symbol']} but new leg failed ({m2})", push=True)
            return False, f"exited old leg, new leg FAILED: {m2}"
        return True, f"{m1} | {m2}"

    # ---------------------------------------------------------------- risk
    def set_risk(self, d):
        for k, v in d.items():
            if k in DEFAULT_RISK:
                self.risk[k] = bool(v) if k.endswith("_on") else fnum(v)
        self._kv("risk", json.dumps(self.risk))
        self.event("RISK", "settings saved: " + json.dumps(self.risk))

    def reset_risk(self):
        self.rs.update(peak=0.0, tripped="")
        self._save_rs()
        self.event("RISK", "risk reset - rules armed again")

    def _save_rs(self):
        self._kv("risk_state", json.dumps({"day": self.rs["day"], "peak": self.rs["peak"],
                                          "tripped": self.rs["tripped"]}))

    def stop_level(self, peak):
        """Current whole-book stop (MTM rupees) or None."""
        r, stop = self.risk, None
        if r["max_loss_on"]:
            stop = -abs(r["max_loss"])
            if r["trail_on"] and r["trail_every"] > 0 and peak > 0:
                stop += (peak // r["trail_every"]) * r["trail_by"]
        if r["lock_on"] and peak >= r["lock_at"]:
            stop = max(stop if stop is not None else -1e18, r["lock_min"])
        return stop

    def check_risk(self):
        today = now_ist().strftime("%Y-%m-%d")
        if self.rs["day"] != today:
            self.rs.update(day=today, peak=0.0, tripped="")
            self._save_rs()
        pos = self.positions()
        open_ = [p for p in pos.values() if p["qty"]]
        s = self.summary(pos)
        if not open_:
            self.rs["stop"], self.rs["warn"] = self.stop_level(self.rs["peak"]), ""
            return
        stale = [p["symbol"] for p in open_ if p["age"] is None or p["age"] > STALE_SECS]
        if stale:
            self.rs["warn"] = "Stale prices, risk rules on hold: " + ", ".join(stale)
            return
        self.rs["warn"] = ""
        if s["mtm"] > self.rs["peak"]:
            self.rs["peak"] = s["mtm"]
            self._save_rs()
        self.rs["stop"] = self.stop_level(self.rs["peak"])
        if not any(market_open(und=p["und"]) for p in open_) or self.rs["tripped"]:
            return
        # leg stop-loss: exits only the losing leg
        if self.risk["leg_sl_on"] and self.risk["leg_sl_pct"] > 0:
            f = self.risk["leg_sl_pct"] / 100
            for p in open_:
                if not market_open(und=p["und"]):
                    continue
                hit = p["ltp"] >= p["avg"] * (1 + f) if p["qty"] < 0 else p["ltp"] <= p["avg"] * (1 - f)
                if hit:
                    ok, msg = self.exit_leg(p["neo"], 1.0, "leg SL")
                    self.event("RISK", f"Leg SL {self.risk['leg_sl_pct']:g}% hit: {msg}", push=True)
        stop = self.rs["stop"]
        if stop is not None and s["mtm"] <= stop:
            why = "Max loss" if stop < 0 else ("Trail/lock stop")
            self.rs["tripped"] = f"{why} hit at MTM {s['mtm']:.0f} (stop {stop:.0f})"
            self._save_rs()
            self.exit_all("risk exit")
            self.event("RISK", self.rs["tripped"] + " - all legs exited, rules paused", push=True)

    # -------------------------------------------------------------- reports
    def recent(self, n=60):
        with self.lock:
            return self._recent(n)

    def _recent(self, n):
        trades = [dict(zip(("ts", "symbol", "side", "qty", "price", "src", "tag"), r)) for r in self.db.execute(
            "SELECT ts,symbol,side,qty,price,src,tag FROM trades ORDER BY id DESC LIMIT ?", (n,))]
        events = [dict(zip(("ts", "kind", "msg"), r)) for r in self.db.execute(
            "SELECT ts,kind,msg FROM events ORDER BY id DESC LIMIT ?", (n,))]
        return trades, events
