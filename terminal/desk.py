"""Trading Desk data for Engine-1.

Sources (all Kotak, consumer key only):
  * live option chain        -> client.option_chain (with OI, OI change, prev close)
  * today's minute history   -> recorder DB (/opt/engine/data/market.db, one chain per minute)
  * index candles / pivots   -> client.historical_data, with the recorder's synthetic
                                future as fallback (and always for MCX)
"""
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta

from market import IST, RECORDER_DB, deep, fnum, now_ist, strike_from_symbol

DESK = {
    "NIFTY": {"fo": "nse_fo", "step": 50, "idx": [("nse_cm", "Nifty 50"), ("nse_cm", "26000")], "mcx": False},
    "BANKNIFTY": {"fo": "nse_fo", "step": 100, "idx": [("nse_cm", "Nifty Bank"), ("nse_cm", "26009")], "mcx": False},
    "SENSEX": {"fo": "bse_fo", "step": 100, "idx": [("bse_cm", "SENSEX"), ("bse_cm", "1")], "mcx": False},
    "CRUDEOILM": {"fo": "mcx_fo", "step": 50, "idx": [], "mcx": True},
    "GOLDM": {"fo": "mcx_fo", "step": 500, "idx": [], "mcx": True},
}


def clean_oi(v):
    """Kotak sends junk (huge negative) OI for some illiquid strikes: treat as 0."""
    x = fnum(v)
    return x if 0 <= x < 5e9 else 0.0


def parse_chain(r, und):
    """-> (rows{k:{CE:{...},PE:{...}}}, lot, expiry). Handles documented and live short-key shapes."""
    if not isinstance(r, dict):
        return {}, 0, None
    d = r.get("data") if isinstance(r.get("data"), dict) else r
    if not isinstance(d, dict):
        return {}, 0, None
    cd = d.get("common_data", {}) or {}
    rows = {}
    for side in ("call", "put"):
        for it in d.get(side) or []:
            ins = it.get("instrument") or it.get("inst") or {}
            q = it.get("quote") or it.get("q") or {}
            oi = it.get("openInterest") or it.get("oi") or {}
            sym = ins.get("symbol") or ""
            ot = "CE" if side == "call" else "PE"
            k = 0.0
            for key in ("strkPrc", "strikePrice", "strike", "stkPrc", "sp"):
                if ins.get(key) not in (None, ""):
                    k = fnum(ins[key])
                    break
            k = k or strike_from_symbol(sym, und)
            if not k:
                continue
            ltp = fnum(q.get("ltp", q.get("lp"))) or fnum(deep(it, ("ltp", "lp", "lastPrice")))
            cur = clean_oi(oi.get("current", oi.get("cur")))
            prev = oi.get("previous", oi.get("prev"))
            prev = clean_oi(prev) if prev not in (None, "") else None
            pc = q.get("prevClose", q.get("pc"))
            ltp = ltp if 0 <= ltp < 1e7 else 0.0
            rows.setdefault(k, {})[ot] = {
                "neo": ins.get("neoSymbol"), "ltp": ltp, "oi": cur,
                "oiPrev": prev,
                "vol": fnum(q.get("volume", q.get("vol"))),
                "pc": fnum(pc) if pc not in (None, "") and 0 <= fnum(pc) < 1e7 else None,
            }
    return rows, int(fnum(cd.get("mktLot"), 0)), cd.get("expiryDt")


def atm_of(rows):
    best = None
    for k, l in rows.items():
        c, p = l.get("CE"), l.get("PE")
        if c and p and c["ltp"] > 0 and p["ltp"] > 0:
            d = abs(c["ltp"] - p["ltp"])
            if best is None or d < best[0]:
                best = (d, k, c["ltp"], p["ltp"])
    return best and {"k": best[1], "synth": round(best[1] + best[2] - best[3], 2)}


class Desk:
    def __init__(self, client):
        self.c = client
        self.lock = threading.RLock()
        self.cache = {}          # (und, exp) -> (ts, payload)
        self.exps = {}           # und -> (ts, [dates])
        self.hist = {}           # (und, day) -> {"last": ts, "pts": [(HH:MM, rows, exp)]}
        self.idx = {}            # und -> (ts, candles)
        self.pivot = {}          # (und, day) -> dict

    # ------------------------------------------------------------ live chain
    def expiries(self, und):
        t, e = self.exps.get(und, (0, []))
        if time.time() - t < 3600 and e:
            return e
        try:
            r = self.c.expiries(exchange=DESK[und]["fo"], underlying=und, instrument_type="option")
            data = r.get("expiries") or (r.get("data") or {}).get("expiries") or [] if isinstance(r, dict) else r
            today = now_ist().strftime("%Y-%m-%d")
            e = [str(x)[:10] for x in data if str(x)[:10] >= today][:8]
            if e:
                self.exps[und] = (time.time(), e)
        except Exception:
            pass
        return e

    def chain(self, und, exp=None):
        key = (und, exp)
        t, p = self.cache.get(key, (0, None))
        if p and time.time() - t < 4:
            return p
        if not exp:
            # after today's expiry has closed, show the next expiry instead
            ex, t = self.expiries(und), now_ist()
            close = "23:30" if DESK[und]["mcx"] else "15:30"
            if ex and ex[0] == t.strftime("%Y-%m-%d") and t.strftime("%H:%M") > close and len(ex) > 1:
                exp = ex[1]
        r = self.c.option_chain(exchange=DESK[und]["fo"], underlying=und, expiry=exp or None, count=60)
        rows, lot, cexp = parse_chain(r, und)
        if not rows:
            raise RuntimeError("Kotak chain not readable: " + str(r)[:160])
        a = atm_of(rows)
        spot = self.spot(und) or (a and a["synth"])
        out = {"und": und, "expiry": cexp, "lot": lot, "spot": spot, "synth": a and a["synth"],
               "atm": a and a["k"], "step": DESK[und]["step"], "mcx": DESK[und]["mcx"],
               "expiries": self.expiries(und), "at": time.time(),
               "rows": [{"k": k, "ce": v.get("CE"), "pe": v.get("PE")} for k, v in sorted(rows.items())]}
        self.cache[key] = (time.time(), out)
        return out

    def spot(self, und):
        I = DESK[und]
        if I["mcx"]:
            try:
                r = self.c.option_chain(exchange="mcx_fo", underlying=und, instrument_type="fut")
                d = r.get("data") if isinstance(r.get("data"), dict) else r
                futs = d.get("fut") or []
                if futs:
                    return fnum(deep(futs[0], ("ltp",)))
            except Exception:
                return None
            return None
        for seg, tok in I["idx"]:
            try:
                q = self.c.quotes(instrument_tokens=[{"instrument_token": tok, "exchange_segment": seg}], quote_type="ltp")
                if isinstance(q, list) and q and fnum(q[0].get("ltp")):
                    return fnum(q[0]["ltp"])
            except Exception:
                pass
        return None

    # --------------------------------------------------------- recorder data
    def history(self, und, day=None):
        """Parsed minute chains for a day from the recorder DB (incremental)."""
        day = day or now_ist().strftime("%Y-%m-%d")
        with self.lock:
            h = self.hist.setdefault((und, day), {"last": "", "pts": []})
            if not os.path.exists(RECORDER_DB):
                return h["pts"]
            try:
                db = sqlite3.connect(f"file:{RECORDER_DB}?mode=ro", uri=True, timeout=5)
                rows = db.execute("SELECT ts,payload FROM chain_snap WHERE label=? AND ok=1 AND ts LIKE ? AND ts>? ORDER BY ts",
                                  (und, day + "%", h["last"])).fetchall()
                db.close()
            except Exception:
                return h["pts"]
            for ts, payload in rows:
                try:
                    ch, _, exp = parse_chain(json.loads(payload), und)
                except Exception:
                    continue
                if ch:
                    h["pts"].append((ts[11:16], ch, exp))
                h["last"] = ts
            return h["pts"]

    def last_day(self, und):
        """Most recent recorded day before today."""
        if not os.path.exists(RECORDER_DB):
            return None
        today = now_ist().strftime("%Y-%m-%d")
        try:
            db = sqlite3.connect(f"file:{RECORDER_DB}?mode=ro", uri=True, timeout=5)
            r = db.execute("SELECT MAX(substr(ts,1,10)) FROM chain_snap WHERE label=? AND ok=1 AND ts<?", (und, today)).fetchone()
            db.close()
            return r and r[0]
        except Exception:
            return None

    def series(self, und, ce=0, pe=0, day=None):
        """Minute series: synthetic spot, straddle (rolling ATM or fixed strikes), OI ±10 and whole chain."""
        pts = self.history(und, day)
        step = DESK[und]["step"]
        out = []
        exp0 = pts[0][2] if pts else None
        for t, ch, exp in pts:
            if exp != exp0:
                continue
            a = atm_of(ch)
            if not a:
                continue
            kc, kp = ce or a["k"], pe or a["k"]
            c, p = (ch.get(kc) or {}).get("CE"), (ch.get(kp) or {}).get("PE")
            band = [l for k, l in ch.items() if abs(k - a["k"]) <= step * 10.5]
            sum_ = lambda ls, s: sum((l.get(s) or {}).get("oi", 0) for l in ls)
            out.append({"t": t, "spot": a["synth"], "atm": a["k"],
                        "ce": c["ltp"] if c else None, "pe": p["ltp"] if p else None,
                        "ceOI": sum_(band, "CE"), "peOI": sum_(band, "PE"),
                        "ceAll": sum_(ch.values(), "CE"), "peAll": sum_(ch.values(), "PE")})
        return {"und": und, "expiry": exp0, "pts": out}

    # ------------------------------------------------------- candles, pivots
    def candles(self, und):
        """Today's 1-min candles: Kotak index history if it answers, else synthetic future from the recorder."""
        today = now_ist().strftime("%Y-%m-%d")
        t, cached = self.idx.get(und, (0, None))
        if cached and time.time() - t < 30:
            return cached
        I, out = DESK[und], None
        for seg, tok in I["idx"]:
            try:
                r = self.c.historical_data(neosymbol=f"{seg}|{tok}", interval="1min", from_date=today, to_date=today)
                cs = ((r or {}).get("data") or {}).get("candles") or []
                if cs:
                    out = {"src": "Kotak index", "bars": [[str(x[0])[11:16], fnum(x[1]), fnum(x[2]), fnum(x[3]), fnum(x[4]),
                                                          fnum(x[5]) if len(x) > 5 else 0] for x in cs]}
                    break
            except Exception:
                pass
        if not out:
            bars, prev = [], None
            for p in self.series(und)["pts"]:
                v = p["spot"]
                o = prev if prev is not None else v
                bars.append([p["t"], o, max(o, v), min(o, v), v, 0])
                prev = v
            out = {"src": "synthetic future (recorder)", "bars": bars}
        self.idx[und] = (time.time(), out)
        return out

    def pivots(self, und):
        """Previous session H/L/C: Kotak daily candles for indices, else the recorder's last day."""
        today = now_ist().strftime("%Y-%m-%d")
        if (und, today) in self.pivot:
            return self.pivot[(und, today)]
        res = None
        for seg, tok in DESK[und]["idx"]:
            try:
                fr = (now_ist() - timedelta(days=12)).strftime("%Y-%m-%d")
                r = self.c.historical_data(neosymbol=f"{seg}|{tok}", interval="D", from_date=fr, to_date=today)
                cs = [c for c in (((r or {}).get("data") or {}).get("candles") or []) if str(c[0])[:10] < today]
                if cs:
                    c = cs[-1]
                    res = {"h": fnum(c[2]), "l": fnum(c[3]), "c": fnum(c[4]), "day": str(c[0])[:10], "src": "Kotak daily"}
                    break
            except Exception:
                pass
        if not res:
            d = self.last_day(und)
            if d:
                s = [p["spot"] for p in self.series(und, day=d)["pts"]]
                if s:
                    res = {"h": max(s), "l": min(s), "c": s[-1], "day": d, "src": "recorder synthetic"}
        if res:
            self.pivot[(und, today)] = res
        return res
