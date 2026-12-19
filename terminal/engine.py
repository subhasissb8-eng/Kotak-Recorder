"""Engine-1 strategy engine (paper mode).

Runs copies of the live Tradetron strategies on Kotak data so their paper
results can be compared with Tradetron for a month:
  * Sensex Straddle v3      (template 999157974)
  * Sensex Vwap             (template 999402626)
  * CrudeoilM Vwap Straddle (template 999356102)
  * Golden Gold Mini        (template 999412094)

Each strategy has its own paper book (table `algo_trades`), separate from the
manual Terminal book. Signals use the recorder's 1-minute chain snapshots
(5-min closes and VWAP built from them); stops and targets use live quotes.
"""
import json
import math
import os
import sqlite3
import threading
import time
import traceback
import urllib.request
from datetime import date, datetime, time as dtime

from market import fnum, now_ist, UNDERLYINGS

EVENT_DAYS = {"2026-12-04", "2027-02-01", "2027-02-05"}     # Sensex v3: 10:45-11:15 window

# Rupees per 1-point move per lot, where Kotak's lot x multiplier gives the wrong figure.
# GOLDM: Kotak reports lot 100 (grams) with prices per 10 g, so P&L came out 10x too big.
# Tradetron books 1 GOLDM lot as qty 10 at Rs 1 a point = Rs 10 per point per lot.
# CRUDEOILM (10 barrels) is also Rs 10 per point per lot; listed so a wrong Kotak multiplier cannot inflate it.
POINT_VALUE = {"GOLDM": 10, "CRUDEOILM": 10}


def point_mult(und, lot, mult):
    """Multiplier that makes lot x multiplier equal the real rupees per point per lot."""
    pv = POINT_VALUE.get(und)
    if pv and lot:
        return pv / float(lot)
    return mult or 1


def _deep(obj, keys):
    """First value for any of `keys` anywhere inside nested dicts."""
    if isinstance(obj, dict):
        for k in keys:
            if obj.get(k) not in (None, ""):
                return obj[k]
        for v in obj.values():
            r = _deep(v, keys)
            if r is not None:
                return r
    return None


def hm(t):
    return t.hour * 100 + t.minute


def mins(t):
    return t.hour * 60 + t.minute


# =========================================================================== book
class Book:
    """Per-strategy paper fills; positions rebuilt from fills (average cost)."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(
            """CREATE TABLE IF NOT EXISTS algo_trades (
                   id INTEGER PRIMARY KEY, strat TEXT, ts TEXT, day TEXT, neo TEXT, symbol TEXT,
                   und TEXT, expiry TEXT, strike REAL, otype TEXT, lot INTEGER, mult REAL,
                   side TEXT, qty INTEGER, price REAL, tag TEXT);
               CREATE TABLE IF NOT EXISTS algo_events (id INTEGER PRIMARY KEY, strat TEXT, ts TEXT, msg TEXT);
               CREATE TABLE IF NOT EXISTS algo_state (strat TEXT, day TEXT, state TEXT, PRIMARY KEY (strat, day));""")
        self.db.commit()

    def add(self, strat, meta, neo, side, qty, price, tag):
        t = now_ist()
        with self.lock:
            self.db.execute(
                "INSERT INTO algo_trades(strat,ts,day,neo,symbol,und,expiry,strike,otype,lot,mult,side,qty,price,tag)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (strat, t.strftime("%Y-%m-%d %H:%M:%S"), t.strftime("%Y-%m-%d"), neo, meta["symbol"], meta["und"],
                 meta["expiry"], meta["strike"], meta["type"], meta["lot"],
                 point_mult(meta["und"], meta["lot"], meta.get("mult", 1)), side, qty, price, tag))
            self.db.commit()

    def event(self, strat, msg):
        with self.lock:
            self.db.execute("INSERT INTO algo_events(strat,ts,msg) VALUES (?,?,?)",
                            (strat, now_ist().strftime("%Y-%m-%d %H:%M:%S"), msg))
            self.db.commit()

    def events(self, strat=None, n=80):
        with self.lock:
            q = "SELECT strat,ts,msg FROM algo_events" + (" WHERE strat=?" if strat else "") + " ORDER BY id DESC LIMIT ?"
            return [dict(zip(("strat", "ts", "msg"), r)) for r in self.db.execute(q, ((strat, n) if strat else (n,)))]

    def trades(self, strat, day=None):
        with self.lock:
            q = "SELECT ts,symbol,side,qty,price,tag FROM algo_trades WHERE strat=?" + (" AND day=?" if day else "") + " ORDER BY id"
            return [dict(zip(("ts", "symbol", "side", "qty", "price", "tag"), r))
                    for r in self.db.execute(q, (strat, day) if day else (strat,))]

    def positions(self, strat, price_fn, day=None):
        day = day or now_ist().strftime("%Y-%m-%d")
        with self.lock:
            rows = self.db.execute("SELECT neo,symbol,und,expiry,strike,otype,lot,mult,side,qty,price FROM algo_trades"
                                   " WHERE strat=? AND day=? ORDER BY id", (strat, day)).fetchall()
        pos = {}
        for neo, sym, und, exp, k, ot, lot, mult, side, qty, px in rows:
            p = pos.setdefault(neo, {"neo": neo, "symbol": sym, "und": und, "expiry": exp, "strike": k, "type": ot,
                                     "lot": lot, "mult": point_mult(und, lot, mult), "qty": 0, "avg": 0.0, "realised": 0.0})
            q = qty if side == "BUY" else -qty
            if p["qty"] == 0 or (p["qty"] > 0) == (q > 0):
                tot = p["qty"] + q
                p["avg"] = (p["avg"] * abs(p["qty"]) + px * abs(q)) / abs(tot)
                p["qty"] = tot
            else:
                close = min(abs(q), abs(p["qty"]))
                p["realised"] += (px - p["avg"]) * close * (1 if p["qty"] > 0 else -1) * p["mult"]
                left = p["qty"] + q
                p["qty"], p["avg"] = (left, p["avg"]) if left and (left > 0) == (p["qty"] > 0) else (left, px if left else 0.0)
        for p in pos.values():
            ltp, _ = price_fn(p["neo"])
            p["ltp"] = ltp
            p["unreal"] = (ltp - p["avg"]) * p["qty"] * p["mult"] if p["qty"] and ltp else 0.0
        return pos

    def save_state(self, strat, st):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO algo_state VALUES (?,?,?)",
                            (strat, now_ist().strftime("%Y-%m-%d"), json.dumps(st)))
            self.db.commit()

    def load_state(self, strat):
        with self.lock:
            r = self.db.execute("SELECT state FROM algo_state WHERE strat=? AND day=?",
                                (strat, now_ist().strftime("%Y-%m-%d"))).fetchone()
        return json.loads(r[0]) if r else None

    def daily(self, strat, price_fn, days=30):
        with self.lock:
            ds = [r[0] for r in self.db.execute("SELECT DISTINCT day FROM algo_trades WHERE strat=? ORDER BY day DESC LIMIT ?",
                                                (strat, days))]
        out = []
        for d in sorted(ds):
            pos = self.positions(strat, price_fn, d)
            out.append([d, round(sum(p["realised"] + (p["unreal"] if d == now_ist().strftime("%Y-%m-%d") else 0)
                                     for p in pos.values()), 2)])
        return out


# ====================================================================== helpers

class Health:
    """17 Dec 2026: self-check for go-live. Every failure that hit Engine-1 on 17 Dec is counted per session;
    a session is CLEAN only if none happened. Go-live gate = last 10 sessions clean."""
    CHECKS = [("loop_stall", "Strategy loop never froze"), ("exit_reject", "No rejected exit / SL order"),
              ("sl_late", "Every SL filled within 5 s of breach"), ("stale_quote", "No sold leg left without a quote > 30 s"),
              ("restart", "No unplanned restart")]
    NEED = 10

    def __init__(self, book, push):
        self.book, self.push, self._alert_t = book, push, {}
        with book.lock:
            book.db.execute("CREATE TABLE IF NOT EXISTS health (day TEXT, ts TEXT, kind TEXT, msg TEXT)")
            book.db.commit()

    def note(self, kind, msg, alert=True, every=300):
        t = now_ist()
        with self.book.lock:
            self.book.db.execute("INSERT INTO health VALUES (?,?,?,?)",
                                 (t.strftime("%Y-%m-%d"), t.strftime("%H:%M:%S"), kind, msg[:200]))
            self.book.db.commit()
        k = kind + msg[:40]
        if alert and time.time() - self._alert_t.get(k, 0) > every:
            self._alert_t[k] = time.time()
            self.push(f"⚠️ {msg}", title="Engine-1 health", tags="warning")

    def report(self):
        with self.book.lock:
            rows = self.book.db.execute("SELECT day, ts, kind, msg FROM health ORDER BY rowid DESC LIMIT 400").fetchall()
            days = [r[0] for r in self.book.db.execute(
                "SELECT DISTINCT day FROM algo_trades ORDER BY day DESC LIMIT 30").fetchall()]
        today = now_ist().strftime("%Y-%m-%d")
        if today not in days and now_ist().weekday() < 5:
            days.insert(0, today)
        bad = {}
        for d, ts, k, m in rows:
            if k in dict(self.CHECKS):
                bad.setdefault(d, set()).add(k)
        streak = 0
        for d in days:
            if d == today and now_ist().hour < 16 and not bad.get(d):
                continue                         # today counts only once the session is over
            if bad.get(d):
                break
            streak += 1
        return {"today": [{"k": k, "label": lbl, "ok": k not in bad.get(today, set()),
                           "n": sum(1 for r in rows if r[0] == today and r[2] == k)} for k, lbl in self.CHECKS],
                "streak": streak, "need": self.NEED, "ready": streak >= self.NEED,
                "sessions": [{"day": d, "clean": not bad.get(d)} for d in days[:self.NEED]],
                "incidents": [{"ts": r[1], "kind": r[2], "msg": r[3]} for r in rows if r[0] == today][:15]}


class Ctx:
    """Market access shared by all strategies."""

    def __init__(self, market, desk, book, ntfy=""):
        self.m, self.d, self.book, self.ntfy = market, desk, book, ntfy
        self._exp = {}
        self._fut = {}
        self._futk = {}
        self._vix = (0, None)
        self._direct = {}
        self.health = None

    # -- expiries
    def expiries(self, und):
        t, e = self._exp.get(und, (0, []))
        if time.time() - t < 1800 and e:
            return e
        try:
            r = self.m.c.expiries(exchange=UNDERLYINGS[und]["fo"], underlying=und, instrument_type="option")
            data = (r.get("expiries") or (r.get("data") or {}).get("expiries") or []) if isinstance(r, dict) else r
            today = now_ist().strftime("%Y-%m-%d")
            e = sorted({str(x)[:10] for x in data if str(x)[:10] >= today})
            if e:
                self._exp[und] = (time.time(), e)
        except Exception:
            pass
        return e

    def is_expiry_day(self, und):
        e = self.expiries(und)
        return bool(e) and e[0] == now_ist().strftime("%Y-%m-%d")

    # -- prices
    def spot(self, und):
        """Index LTP (NSE/BSE) or front future LTP (MCX)."""
        if UNDERLYINGS[und].get("idx"):
            s = self.m.spot.get(und)
            return s["ltp"] if s and time.time() - s["ts"] < 30 else None
        # MCX: synthetic future from the recorder first (no extra Kotak call);
        # Kotak's future quote only as a backup, at most once a minute (rate limit).
        t, v = self._fut.get(und, (0, None))
        if time.time() - t > 5:
            s = self.synth(und)
            if not s and time.time() - self._futk.get(und, 0) > 60:
                self._futk[und] = time.time()
                s = self.d.spot(und)
            v = s or v
            self._fut[und] = (time.time(), v)
        return v

    def front_future(self, und):
        """LTP of the nearest-expiry MCX future from Kotak (what Tradetron's ATM() keyword anchors to).
        Cached 5 s. None if Kotak doesn't answer."""
        import re
        t, v = self._ffut.get(und, (0, None)) if hasattr(self, "_ffut") else (0, None)
        self._ffut = getattr(self, "_ffut", {})
        if time.time() - t < 5 and v:
            return v
        v = None
        try:
            r = self.d.c.option_chain(exchange=UNDERLYINGS[und]["fo"], underlying=und, instrument_type="fut")
            d = r.get("data") if isinstance(r.get("data"), dict) else r
            futs = d.get("fut") or []
            today = now_ist().date()
            best = None
            for i, f in enumerate(futs):
                ltp = fnum(_deep(f, ("ltp",)))
                if not ltp:
                    continue
                sym = str(_deep(f, ("symbol", "trdSym", "pTrdSymbol")) or "")
                m = re.search(re.escape(und) + r"(\d{2})([A-Z]{3})(\d{2})", sym.upper())
                exp = None
                if m:
                    try:
                        exp = datetime.strptime(m.group(1) + m.group(2).title() + m.group(3), "%d%b%y").date()
                    except ValueError:
                        exp = None
                if exp is not None and exp < today:
                    continue
                key = (exp is None, exp or today, i)      # dated contracts first, nearest expiry, then list order
                if best is None or key < best[0]:
                    best = (key, ltp)
            v = best and best[1]
            if not v:
                self._ffut_diag(und, r)
        except Exception as ex:
            v = None
            self._ffut_diag(und, repr(ex))
        self._ffut[und] = (time.time(), v)
        return v

    def _ffut_diag(self, und, raw):
        """19 Dec 2026: Kotak gave no usable future for this MCX underlying - keep one raw sample a day
        in the event log so the parser can be fixed (17-18 Dec GOLDM fell back to the synthetic price)."""
        day = now_ist().strftime("%Y-%m-%d")
        seen = getattr(self, "_ffut_seen", {})
        if seen.get(und) == day:
            return
        seen[und] = day
        self._ffut_seen = seen
        try:
            txt = raw if isinstance(raw, str) else json.dumps(raw, default=str)
        except Exception:
            txt = repr(raw)
        try:
            self.book.event("Diag " + und, "no front future from Kotak; raw: " + txt[:600])
        except Exception:
            pass

    def synth(self, und):
        """Synthetic future from the recorder's latest chain (backup when Kotak's future quote fails)."""
        from desk import atm_of
        pts = self.d.history(und)
        if not pts:
            return None
        t, ch, exp = pts[-1]
        if abs(mins(now_ist()) - (int(t[:2]) * 60 + int(t[3:5]))) > 3:
            return None
        a = atm_of(ch)
        return a and a["synth"]

    def vix(self):
        t, v = self._vix
        if time.time() - t > 30:
            for tok in ("India VIX", "INDIA VIX", "26017"):
                try:
                    q = self.m.c.quotes(instrument_tokens=[{"instrument_token": tok, "exchange_segment": "nse_cm"}],
                                        quote_type="ltp")
                    if isinstance(q, list) and q and fnum(q[0].get("ltp")):
                        v = fnum(q[0]["ltp"])
                        break
                except Exception:
                    pass
            self._vix = (time.time(), v)
        return v

    def ltp(self, neo):
        return self.m.price(neo)

    def ltp_fresh(self, neo, max_age=4):
        """17 Dec 2026: for stop checks. If the polled quote is older than max_age s (Kotak 429s make the
        1-s poll miss), fetch this one instrument directly - at most once every 2 s per instrument."""
        ltp, ts = self.m.price(neo)
        if time.time() - ts <= max_age:
            return ltp, ts
        last = self._direct.get(neo, 0)
        if time.time() - last >= 2:
            self._direct[neo] = time.time()
            seg, tok = neo.split("|")
            try:
                r = self.m.c.quotes(instrument_tokens=[{"instrument_token": tok, "exchange_segment": seg}],
                                    quote_type="ltp")
                q = r[0] if isinstance(r, list) and r else {}
                v = fnum(q.get("ltp"))
                if v:
                    self.m.ltp[neo] = (v, time.time())
            except Exception:
                pass
        return self.m.price(neo)

    def leg(self, und, expiry, strike, otype):
        return self.m.find(und, expiry, float(strike), otype)

    def fill_price(self, neo, side, mode):
        """mode 'mid' = Avg of Bid/Ask (Tradetron setting), 'mkt' = bid for SELL / ask for BUY."""
        seg, tok = neo.split("|")
        try:
            r = self.m.c.quotes(instrument_tokens=[{"instrument_token": tok, "exchange_segment": seg}], quote_type="all")
            q = r[0] if isinstance(r, list) and r else {}
            dp = q.get("depth") or {}
            bid = fnum(((dp.get("buy") or [{}])[0]).get("price"))
            ask = fnum(((dp.get("sell") or [{}])[0]).get("price"))
            ltp = fnum(q.get("ltp"))
            if ltp:
                self.m.ltp[neo] = (ltp, time.time())
            if bid > 0 and ask > 0:
                return round((bid + ask) / 2, 2) if mode == "mid" else (bid if side == "SELL" else ask)
            if ltp:
                return ltp
        except Exception:
            pass
        return self.ltp(neo)[0]

    # -- 5-minute closes and VWAP from the recorder's minute snapshots
    def bars5(self, und, legs, sess_start, mode="perleg"):
        """legs: [(strike, 'CE'|'PE'), ...]. Returns (last completed 5m close of the legs summed, VWAP) or (None, None).

        Minute snapshots are grouped into 5-minute bars (a snapshot stamped HH:MM is the price at the end
        of the minute before, so 09:46..09:50 make the 09:45 bar). Bar volume = change in the day's
        cumulative volume over the bar.
          mode "perleg":   VWAP of each leg on its own (typical price (H+L+C)/3 x bar volume), then summed.
                           = Tradetron's  VWAP Series(CE, 5m) + VWAP Series(PE, 5m)  (Sensex v3, Sensex Vwap).
          mode "combined": sum(CE close + PE close) x (CE vol + PE vol) / sum(CE vol + PE vol), bar closes.
                           = the python block of the CrudeoilM Vwap Straddle template.
        """
        self.cover = getattr(self, "cover", {})
        pts = self.d.history(und)
        if not pts:
            return None, None
        end = (mins(now_ist()) // 5) * 5                     # last completed bar ends here
        exp0 = pts[-1][2]
        bars = {}                                            # bar start -> {leg: [h, l, c, cumvol]}
        for t, ch, exp in pts:
            if exp != exp0:
                continue
            m = int(t[:2]) * 60 + int(t[3:5])
            if m < sess_start or m > end:
                continue
            s0 = max(sess_start, ((m - 1) // 5) * 5)
            b = bars.setdefault(s0, {})
            for k, ot in legs:
                leg = (ch.get(float(k)) or {}).get(ot)
                if not leg or leg["ltp"] <= 0:
                    continue
                x, v = leg["ltp"], leg.get("vol", 0) or 0
                r = b.get((k, ot))
                b[(k, ot)] = [x, x, x, v] if r is None else [max(r[0], x), min(r[1], x), x, max(r[3], v)]
        # the last completed bar must have every leg (a missing minute is fine: the bar's last good
        # minute is its close); give up only if the whole bar is missing
        last = bars.get(end - 5)
        if not last or any(l not in last for l in legs):
            return None, None
        prev = {l: 0.0 for l in legs}
        per = {l: [0.0, 0.0, 0.0, 0] for l in legs}          # pv, vv, sum of typical, n  (per leg)
        cpv = cvv = 0.0
        first = None
        for s0 in sorted(bars):
            b = bars[s0]
            vols = {}
            for l in legs:
                r = b.get(l)
                if not r:
                    continue
                dv = max(0.0, r[3] - prev[l])
                prev[l] = max(prev[l], r[3])
                vols[l] = dv
                typ = (r[0] + r[1] + r[2]) / 3
                P = per[l]
                P[0] += typ * dv
                P[1] += dv
                P[2] += typ
                P[3] += 1
            if all(l in b for l in legs):
                first = s0 if first is None else first
                w = sum(vols.values())
                cpv += sum(b[l][2] for l in legs) * w
                cvv += w
        self.cover[und] = first
        close = sum(last[l][2] for l in legs)
        if mode == "combined":
            return (close, cpv / cvv) if cvv > 0 else (None, None)
        v = 0.0
        for l in legs:
            P = per[l]
            if P[1] > 0:
                v += P[0] / P[1]
            elif P[3]:
                v += P[2] / P[3]                             # no volume reported yet: plain average
            else:
                return None, None
        return close, v

    def spot_close(self, und, minutes, sess_start):
        """Last completed N-minute close of the index (1-min candles from Kotak or synthetic)."""
        cd = self.d.candles(und)
        c = cd.get("bars") or []
        if not c or cd.get("src") != "Kotak index":         # synthetic future is the forward, not the index
            return None
        now = mins(now_ist())
        end = (now // minutes) * minutes
        best = None
        for b in c:
            m = int(b[0][:2]) * 60 + int(b[0][3:5])
            if m < end:                                  # candle stamped by its start minute
                best = b[4]
        return best

    def push(self, msg, title="Algo (paper)", tags=""):
        if not self.ntfy:
            return
        def go():
            try:
                h = {"Title": title}
                if tags:
                    h["Tags"] = tags
                urllib.request.urlopen(urllib.request.Request(
                    f"https://ntfy.sh/{self.ntfy}", data=msg.encode(), headers=h), timeout=10)
            except Exception:
                pass
        threading.Thread(target=go, daemon=True).start()


# ===================================================================== strategy
class Strategy:
    name = ""
    und = ""
    tt_id = 0
    entry_mode = "mid"      # Avg of Bid/Ask
    exit_mode = "mkt"
    session = (dtime(9, 15), dtime(15, 30))
    sess_start = 555

    def __init__(self, ctx):
        self.c = ctx
        self.enabled = True
        self.st = self.fresh()
        self.day = None
        self.err = ""

    def fresh(self):
        return {"done": False, "peak": 0.0, "status": "waiting"}

    # -- state per day
    def roll_day(self):
        d = now_ist().strftime("%Y-%m-%d")
        if d != self.day:
            self.day = d
            self.st = self.c.book.load_state(self.name) or self.fresh()

    def save(self):
        self.c.book.save_state(self.name, self.st)

    def log(self, msg, push=False):
        self.c.book.event(self.name, msg)
        if push:
            self.c.push(f"{self.name}: {msg}")

    # -- orders
    def order(self, neo, side, lots, tag, mode=None):
        meta = self.c.m.meta.get(neo) or self._pos_meta(neo)
        if not meta:
            if time.time() - getattr(self, "_rej_t", 0) > 60:
                self._rej_t = time.time()
                self.log(f"REJECT {tag}: unknown instrument {neo}")
            if not tag.startswith(("entry", "hedge", "re-entry", "anchor")):
                self.c.health.note("exit_reject", f"{self.name}: {tag} rejected (unknown instrument)")
            return None
        px = self.c.fill_price(neo, side, mode or (self.entry_mode if tag.startswith(("entry", "hedge", "re-entry", "anchor"))
                                                  else self.exit_mode))
        if not px:
            self.log(f"REJECT {tag} {meta['symbol']}: no price")
            if not tag.startswith(("entry", "hedge", "re-entry", "anchor")):
                self.c.health.note("exit_reject", f"{self.name}: {tag} {meta['symbol']} rejected (no price)")
            return None
        qty = int(lots) * int(meta["lot"])
        self.c.book.add(self.name, meta, neo, side, qty, px, tag)
        self.log(f"{side} {lots}L {meta['symbol']} @ {px:.2f} ({tag})", push=True)
        return px

    def open_legs(self):
        return {n: p for n, p in self.positions().items() if p["qty"]}

    def positions(self):
        return self.c.book.positions(self.name, self.c.ltp)

    def pnl(self):
        return sum(p["realised"] + p["unreal"] for p in self.positions().values())

    def _pos_meta(self, neo):
        """17 Dec 2026: instrument details are in memory only and vanish on a restart, so exits of held legs
        were rejected as 'unknown instrument'. Rebuild them from today's trade record."""
        p = self.positions().get(neo)
        if not p:
            return None
        m = {"symbol": p["symbol"], "strike": p["strike"], "type": p["type"], "und": p["und"],
             "expiry": p["expiry"], "lot": p["lot"], "mult": 1, "seg": neo.split("|")[0]}
        try:
            self.c.m.find(p["und"], p["expiry"], float(p["strike"]), p["type"])   # reload chain so quotes flow
        except Exception:
            pass
        return self.c.m.meta.get(neo) or m

    def close_leg(self, neo, tag):
        p = self.positions().get(neo)
        if p and p["qty"]:
            lots = abs(p["qty"]) // max(1, p["lot"])
            return self.order(neo, "BUY" if p["qty"] < 0 else "SELL", lots, tag)

    def exit_all(self, why):
        legs = self.open_legs()
        for neo in sorted(legs, key=lambda n: legs[n]["qty"] > 0):   # shorts first
            self.close_leg(neo, "exit")
        if self.open_legs():                         # 17 Dec 2026: some exit failed - stay live, retry
            self.st["status"] = "EXIT RETRYING: " + why
            return
        self.st["done"] = True
        self.st["status"] = why
        self.log(f"EXIT ALL: {why}", push=True)
        self.save()

    def watch(self):
        """Instruments the engine needs live quotes for."""
        return list(self.open_legs()) + [n for n in self.st.get("watch", []) if n]

    def stale(self):
        now = time.time()
        # 17 Dec 2026: only SOLD legs count - a far-OTM hedge that rarely ticks must not block stops/locks
        out = []
        for p in self.open_legs().values():
            if p.get("qty", 0) < 0:
                ltp, ts = self.c.ltp_fresh(p["neo"])
                if not ltp or ltp <= 0 or now - ts > 30:     # 19 Dec 2026: a 0 price is no quote
                    out.append(p["symbol"])
        return out

    def step(self):
        raise NotImplementedError

    def info(self):
        pos = self.positions()
        return {"name": self.name, "und": self.und, "tt_id": self.tt_id, "enabled": self.enabled,
                "status": self.st.get("status"), "done": self.st.get("done"), "err": self.err,
                "pnl": round(sum(p["realised"] + p["unreal"] for p in pos.values()), 2),
                "peak": round(self.st.get("peak", 0), 2),
                "legs": [p for p in pos.values() if p["qty"]], "closed": [p for p in pos.values() if not p["qty"]]}


# -------------------------------------------------- sold leg with 20% SL + re-entries
def leg_cycle(s, key, max_re=2, cutoff=None):
    """Shared 20% SL / re-entry-at-cost logic for one sold leg stored in s.st[key].
    st[key] = {neo, lots, first, entry, open, re} ; first = first fill price (re-entry trigger)."""
    L = s.st.get(key)
    if not L:
        return
    held = s.positions().get(L["neo"], {}).get("qty", 0)
    if not L["open"] and held < 0:                      # 17 Dec 2026: resync - marked closed but still short
        L["open"] = True
        s.log(f"RESYNC {key}: leg still open in the book, managing it again")
    ltp, ts = s.c.ltp_fresh(L["neo"])
    if not ltp or time.time() - ts > 30:
        if time.time() - getattr(s, "_noq", 0) > 60:      # never skip a stop check silently
            s._noq = time.time()
            s.log(f"WARN no fresh quote for {key} - SL check waiting")
            if L["open"]:
                s.c.health.note("stale_quote", f"{s.name}: no quote > 30 s for sold {key} - SL blind")
        return
    if L["open"]:
        if ltp >= L["entry"] * 1.2:
            L.setdefault("sl_at", time.time())
            if not s.close_leg(L["neo"], f"SL 20% {key}") and s.positions().get(L["neo"], {}).get("qty"):
                if time.time() - L["sl_at"] > 5:            # breach not executed - alert every minute
                    s.c.health.note("sl_late", f"{s.name}: {key} SL breached {time.time() - L['sl_at']:.0f}s ago, "
                                               f"NOT executed (LTP {ltp:.2f} vs SL {L['entry'] * 1.2:.2f})", every=60)
                return                                  # exit failed: keep leg open, retry next second
            late = time.time() - L.pop("sl_at")
            if late > 5:
                s.c.health.note("sl_late", f"{s.name}: {key} SL filled {late:.0f}s after breach", alert=False)
            L["open"] = False
            if getattr(s, "BE_OTHER", False):              # 16 Dec 2026: other side now exits at its entry price
                O = s.st.get("PE" if key == "CE" else "CE")
                if O:
                    O["be"] = True
            s.save()
        elif L.get("be") and ltp >= L["entry"]:
            if not s.close_leg(L["neo"], f"exit at cost {key} (other side stopped)") and \
                    s.positions().get(L["neo"], {}).get("qty"):
                return
            L["open"] = False
            s.save()
    elif L["re"] < max_re and (cutoff is None or hm(now_ist()) < cutoff):
        if ltp <= L["first"]:
            px = s.order(L["neo"], "SELL", L["lots"], f"re-entry {L['re'] + 1} {key}")
            if px:
                L["entry"], L["open"], L["re"] = px, True, L["re"] + 1
                s.save()


def sensex_lots(t, ex):
    """16 Dec 2026: 3 lots Mon/Thu/Fri and on expiry day, 4 lots Tue/Wed."""
    if ex and ex[0] == t.strftime("%Y-%m-%d"):
        return 3
    return 4 if t.weekday() in (1, 2) else 3


def sensex_vwap_lots(t, ex):
    """19 Dec 2026 (margin fit, same as Tradetron 999402626): Sensex Vwap 2 lots Mon/Thu/Fri and on
    expiry day, 3 lots Tue/Wed. Hedges stay at the 2-lot base (VWAP_HEDGE_LOTS)."""
    if ex and ex[0] == t.strftime("%Y-%m-%d"):
        return 2
    return 3 if t.weekday() in (1, 2) else 2


VWAP_HEDGE_LOTS = 2


# ============================================================== Sensex Straddle v3
class SensexStraddleV3(Strategy):
    name, und, tt_id = "Sensex Straddle v3", "SENSEX", 999157974
    LOTS = 4                                    # default; actual lots per day in st["lots"] (sensex_lots)
    BE_OTHER = True

    def fresh(self):
        return {"done": False, "peak": 0.0, "status": "waiting for 09:50 VWAP signal", "hedged": False}

    def window(self, t):
        d = t.strftime("%Y-%m-%d")
        x = hm(t)
        return 1045 <= x <= 1115 if d in EVENT_DAYS else 950 <= x <= 1015

    def step(self):
        t = now_ist()
        st = self.st
        if st["done"]:
            return
        if "CE" in st or "PE" in st:                                 # in trade: legs + universal exit
            leg_cycle(self, "CE", cutoff=1330)          # Tradetron: re-entry until 13:29
            leg_cycle(self, "PE", cutoff=1330)
            self.universal(t)
            return
        if hm(t) >= 1512 or not self.window(t) and hm(t) > 1115:
            st["status"] = "no entry today (no VWAP signal in window)"
            return
        if not self.window(t):
            return
        ex = self.c.expiries("SENSEX")
        if len(ex) < 2:
            st["status"] = "waiting for Kotak expiries"
            return
        expiry_day = ex[0] == t.strftime("%Y-%m-%d")
        lots = st["lots"] = sensex_lots(t, ex)
        spot = self.c.spot("SENSEX")
        if not spot:
            return
        atm = round(spot / 100) * 100
        c, v = self.c.bars5("SENSEX", [(atm, "CE"), (atm, "PE")], self.sess_start)
        if c is None:
            st["status"] = "waiting for recorder 5-min data"
            return
        if not c < v:
            st["status"] = f"ATM straddle {c:.1f} ≥ VWAP {v:.1f}, waiting"
            return
        ref = self.c.spot_close("SENSEX", 10, self.sess_start) or spot
        base = round(ref / 100) * 100
        exp = ex[1] if expiry_day else ex[0]
        if expiry_day and not st["hedged"]:                         # hedges first (next week ±4000)
            for k, ot in ((base + 4000, "CE"), (base - 4000, "PE")):
                n = self.c.leg("SENSEX", exp, k, ot)
                if n:
                    self.order(n, "BUY", lots, f"hedge {ot}")
            st["hedged"] = True
        for k, ot in ((base + 500, "CE"), (base - 500, "PE")):
            n = self.c.leg("SENSEX", exp, k, ot)
            if not n:
                self.log(f"{ot} {k} {exp} not found")
                continue
            px = self.order(n, "SELL", lots, f"entry {ot}")
            if px:
                st[ot] = {"neo": n, "lots": lots, "first": px, "entry": px, "open": True, "re": 0}
        st["status"] = f"in trade · {lots}L · signal {c:.1f} < VWAP {v:.1f} · sells {base + 500:g}/{base - 500:g} {exp}"
        self.save()

    def universal(self, t):
        if self.stale():
            return
        p = self.pnl()
        st = self.st
        if p > st["peak"]:
            st["peak"] = p
        lots = st.get("lots", self.LOTS)
        if hm(t) >= 1512:
            self.exit_all("15:12 exit")
        elif p <= -1250 * lots:
            self.exit_all(f"stop ₹{1250 * lots:,} hit (P&L {p:.0f})")
        elif st["peak"] >= 2500 * lots and p <= st["peak"] * 0.8:
            self.exit_all(f"profit lock: peak {st['peak']:.0f}, P&L {p:.0f}")


# ===================================================================== Sensex Vwap
class SensexVwap(Strategy):
    name, und, tt_id = "Sensex Vwap", "SENSEX", 999402626
    LOTS = 2                                    # default; actual lots per day in st["lots"] (sensex_vwap_lots)
    BE_OTHER = True

    def fresh(self):
        return {"done": False, "peak": 0.0, "status": "waiting for 09:50 VWAP signal"}

    def step(self):
        t = now_ist()
        st = self.st
        if st["done"]:
            return
        if "CE" in st or "PE" in st:
            leg_cycle(self, "CE", cutoff=1330)          # 16 Dec 2026: no re-entry after 13:30
            leg_cycle(self, "PE", cutoff=1330)
            if not self.stale():
                p = self.pnl()
                st["peak"] = max(st["peak"], p)
                lots = st.get("lots", self.LOTS)
                if hm(t) >= 1512:
                    self.exit_all("15:12 exit")
                elif p <= -1250 * lots:
                    self.exit_all(f"stop ₹{1250 * lots:,} hit (P&L {p:.0f})")
                elif st["peak"] >= 2500 * lots and p <= st["peak"] * 0.8:
                    self.exit_all(f"profit lock: peak {st['peak']:.0f}, P&L {p:.0f}")
            return
        if not (950 <= hm(t) < 1500):
            if hm(t) >= 1500:
                st["status"] = "no entry today"
            return
        vix = self.c.vix()
        if vix is not None and vix > 20:
            st["status"] = f"VIX {vix:.1f} > 20, skipping"
            return
        ex = self.c.expiries("SENSEX")
        spot = self.c.spot("SENSEX")
        if len(ex) < 2 or not spot:
            return
        atm = round(spot / 100) * 100
        c, v = self.c.bars5("SENSEX", [(atm + 500, "CE"), (atm - 500, "PE")], self.sess_start)
        if c is None:
            st["status"] = "waiting for recorder 5-min data"
            return
        if not c < v:
            st["status"] = f"ATM±5 strangle {c:.1f} ≥ VWAP {v:.1f}, waiting"
            return
        exp = ex[1] if ex[0] == t.strftime("%Y-%m-%d") else ex[0]
        lots = st["lots"] = sensex_vwap_lots(t, ex)
        for k, ot in ((atm + 3000, "CE"), (atm - 3000, "PE")):
            n = self.c.leg("SENSEX", exp, k, ot)
            if n:
                self.order(n, "BUY", VWAP_HEDGE_LOTS, f"hedge {ot}")
        for k, ot in ((atm + 500, "CE"), (atm - 500, "PE")):
            n = self.c.leg("SENSEX", exp, k, ot)
            if not n:
                continue
            px = self.order(n, "SELL", lots, f"entry {ot}")
            if px:
                st[ot] = {"neo": n, "lots": lots, "first": px, "entry": px, "open": True, "re": 0}
        st["status"] = f"in trade · {lots}L · VIX {vix if vix is not None else '?'} · {atm + 500:g}/{atm - 500:g} {exp}"
        self.save()


# ============================================================= Nifty Vwap Straddle
class NiftyVwapStraddle(Strategy):
    """19 Dec 2026: same rules as Tradetron template 999324582 ("Nifty Vwap Straddle", read 19 Dec 2026).
    - 09:45-15:00: sell 2 lots ATM CE + PE (current week, ATM = spot rounded to 50) once, when the last
      completed 5-min close of CE+PE is below VWAP(CE,5m) + VWAP(PE,5m) and the last two 5-min NIFTY
      candles span <= 100 pts (or the last candle alone <= 50 pts).
    - Expiry day: same, plus buy 2 lots hedges at ATM +/- 8 strikes (400 pts) first.
    - 20% SL on each sold leg (only that leg), re-entry at the first entry price up to 2 times, 20% SL on
      each re-entry, no re-entry from 15:00. No 'other side exits at cost' rule.
    - Anchor: buy 1 lot current-week CE with LTP <= Rs 5 from 09:45, held till exit.
    - Universal: 15:15, P&L <= -5,500, or once the day's peak reaches 8,000, P&L <= 80% of peak.
      One run a day (Reactivate every 720 min)."""
    name, und, tt_id = "Nifty Vwap Straddle", "NIFTY", 999324582
    LOTS, ANCHOR_LOTS, HEDGE_STEPS = 2, 1, 8
    STOP, LOCK_AT, LOCK_KEEP = 5500, 8000, 0.8

    def fresh(self):
        return {"done": False, "peak": 0.0, "status": "waiting for 09:45 VWAP signal",
                "anchor": None, "entered": False}

    def range_ok(self):
        """Tradetron: max(H) - min(L) of the last two 5-min NIFTY candles <= 100, or last candle H-L <= 50."""
        bars = (self.c.d.candles("NIFTY") or {}).get("bars") or []
        end = (mins(now_ist()) // 5) * 5                     # last completed 5-min bar ends here
        b5 = {}
        for b in bars:                                       # 1-min candles stamped by their start minute
            m = int(b[0][:2]) * 60 + int(b[0][3:5])
            if m >= end or m < end - 10:
                continue
            s0 = (m // 5) * 5
            r = b5.get(s0)
            b5[s0] = [b[2], b[3]] if r is None else [max(r[0], b[2]), min(r[1], b[3])]
        a, z = b5.get(end - 10), b5.get(end - 5)
        if not z:
            return None, "waiting for NIFTY 5-min candles"
        last = z[0] - z[1]
        two = (max(a[0], z[0]) - min(a[1], z[1])) if a else last
        if two <= 100 or last <= 50:
            return True, ""
        return False, f"NIFTY 5-min range {two:.0f} > 100 (last {last:.0f} > 50), waiting"

    def anchor(self, t, exp):
        st = self.st
        if st["anchor"] is not None or time.time() - st.get("anchor_try", 0) < 60:
            return
        st["anchor_try"] = time.time()
        # Find Strike(NIFTY, this week, ltp, 5, CE, 'lesser'): the CE whose LTP is nearest to Rs 5 from below
        # strike picked from the recorder's latest NIFTY chain (fresh, same expiry), price checked live below
        best = None
        pts = self.c.d.history("NIFTY")
        if pts:
            tt, ch, cexp = pts[-1]
            if abs(mins(t) - (int(tt[:2]) * 60 + int(tt[3:5]))) <= 3:   # recorder = nearest (current-week) expiry
                for k, legs in ch.items():
                    x = fnum(((legs or {}).get("CE") or {}).get("ltp"))
                    if 0 < x <= 5 and (best is None or x > best[1]):
                        best = (float(k), x)
        if best is None:
            if time.time() - st.get("anchor_warn", 0) > 600:
                st["anchor_warn"] = time.time()
                self.log("anchor: no CE at or below Rs 5 in the loaded chain yet, retrying")
            return
        n = self.c.leg("NIFTY", exp, best[0], "CE")
        if n and self.order(n, "BUY", self.ANCHOR_LOTS, "anchor CE"):
            st["anchor"] = n
            self.save()

    def step(self):
        t = now_ist()
        st = self.st
        if st["done"] or t.weekday() >= 5:
            return
        x = hm(t)
        ex = self.c.expiries("NIFTY")
        if st["entered"] or st["anchor"]:                  # in trade: legs + universal exit
            leg_cycle(self, "CE", cutoff=1500)
            leg_cycle(self, "PE", cutoff=1500)
            if ex and 945 <= x < 1500 and st["anchor"] is None:
                self.anchor(t, ex[0])
            self.universal(t)
            if st["done"] or st["entered"] or x < 945:
                return
        if x < 945:
            return
        if x >= 1500:
            if not self.open_legs():
                st["status"] = "no entry today (no VWAP signal by 15:00)"
            return
        if not ex:
            st["status"] = "waiting for Kotak expiries"
            return
        exp = ex[0]
        self.anchor(t, exp)                                  # Tradetron: anchor set fires at 09:45 on its own
        spot = self.c.spot("NIFTY")
        if not spot:
            return
        atm = round(spot / 50) * 50
        c, v = self.c.bars5("NIFTY", [(atm, "CE"), (atm, "PE")], self.sess_start)
        if c is None:
            st["status"] = "waiting for recorder 5-min data"
            return
        if not c < v:
            st["status"] = f"ATM straddle {c:.1f} ≥ VWAP {v:.1f}, waiting"
            return
        ok, why = self.range_ok()
        if not ok:
            st["status"] = why
            return
        expiry_day = exp == t.strftime("%Y-%m-%d")
        if expiry_day:                                       # hedges first, ATM +/- 8 strikes
            for k, ot in ((atm + 50 * self.HEDGE_STEPS, "CE"), (atm - 50 * self.HEDGE_STEPS, "PE")):
                n = self.c.leg("NIFTY", exp, k, ot)
                if n:
                    self.order(n, "BUY", self.LOTS, f"hedge {ot}")
        for ot in ("CE", "PE"):
            n = self.c.leg("NIFTY", exp, atm, ot)
            if not n:
                self.log(f"{ot} {atm} {exp} not found")
                continue
            px = self.order(n, "SELL", self.LOTS, f"entry {ot}")
            if px:
                st[ot] = {"neo": n, "lots": self.LOTS, "first": px, "entry": px, "open": True, "re": 0}
        st["entered"] = True
        st["status"] = (f"in trade · {self.LOTS}L · {c:.1f} < VWAP {v:.1f} · ATM {atm:g} {exp}"
                        + (" · expiry hedges ±400" if expiry_day else ""))
        self.save()

    def universal(self, t):
        if hm(t) >= 1515:
            if self.open_legs():
                self.exit_all("15:15 exit")
            else:
                self.st["done"] = True
                self.save()
            return
        if self.stale():
            return
        p = self.pnl()
        st = self.st
        st["peak"] = max(st["peak"], p)
        if p <= -self.STOP:
            self.exit_all(f"stop ₹{self.STOP:,} hit (P&L {p:.0f})")
        elif st["peak"] >= self.LOCK_AT and p <= st["peak"] * self.LOCK_KEEP:
            self.exit_all(f"profit lock: peak {st['peak']:.0f}, P&L {p:.0f}")


# ========================================================== CrudeoilM Vwap Straddle
class CrudeVwapStraddle(Strategy):
    name, und, tt_id = "CrudeoilM Vwap Straddle", "CRUDEOILM", 999356102
    LOTS, SL_PER_LOT = 10, 600
    sess_start = 540
    exit_mode = "mid"                       # "Exit at market: No" on Tradetron

    def fresh(self):
        return {"done": False, "peak": 0.0, "status": "waiting for 09:30 VWAP signal", "n": 0, "halt": 1,
                "anchor": None, "ref": None, "legs": []}

    def end_hm(self, t):
        dst = (t.month == 3 and t.day >= 10) or (4 <= t.month <= 10) or (t.month == 11 and t.day < 7)
        return 2325 if dst else 2345

    def step(self):
        t = now_ist()
        st = self.st
        if st["done"] or t.weekday() >= 5:
            return
        x = hm(t)
        if x >= self.end_hm(t):
            if self.open_legs():
                self.exit_all(f"{self.end_hm(t)} exit")
            else:
                st["done"] = True
            return
        if x < 925:
            return
        ex = self.c.expiries("CRUDEOILM")
        fut = self.c.spot("CRUDEOILM")
        if not ex or not fut:
            st["status"] = "waiting for crude future price"
            return
        exp = ex[0]
        atm = int(round(fut / 100.0)) * 100
        # anchor CE (bought once, held till exit)
        if x >= 930 and x < 2315 and st["anchor"] is None and time.time() - st.get("anchor_try", 0) > 300:
            st["anchor_try"] = time.time()
            # 19 Dec 2026 (same as Tradetron 999356102): first round-1000 CE from ATM+1000 whose LTP is
            # Rs 5-50; a strike above Rs 50 is kept as the fallback if the next one has no usable quote.
            k, n, prev_k, prev_n = None, None, None, None
            k0 = int((atm + 1000 + 999) / 1000) * 1000
            for i in range(6):
                stk = k0 + i * 1000
                cand = self.c.leg("CRUDEOILM", exp, stk, "CE")
                a_ltp = self.c.ltp_fresh(cand, max_age=30)[0] if cand else None
                if a_ltp is not None and a_ltp >= 5:
                    if a_ltp <= 50:
                        k, n = stk, cand
                        break
                    prev_k, prev_n = stk, cand
                else:
                    k, n = prev_k, prev_n
                    break
            if n is None and prev_n is not None:
                k, n = prev_k, prev_n
            if k is None:
                k = k0
            if n and self.order(n, "BUY", 1, "anchor CE"):
                st["anchor"] = n
                self.save()
            elif not n and not st.get("anchor_warned"):
                st["anchor_warned"] = True
                self.log(f"anchor CE {k} not in Kotak chain yet, will keep trying")
        # halt: stop and profit lock (on the whole strategy P&L)
        if not self.stale():
            p = self.pnl()
            if st["halt"] == 1:
                if p <= -(self.SL_PER_LOT * self.LOTS):
                    st["halt"] = 2
                    self.close_straddle("stop")
                    st["status"] = f"stop ₹{self.SL_PER_LOT * self.LOTS:,} hit (P&L {p:.0f}); anchor held till close"
                    self.log(st["status"], push=True)
                else:
                    st["peak"] = max(st["peak"], p)
                    pk = st["peak"]
                    if pk >= 750 * self.LOTS:
                        lock = 500 * self.LOTS + int((pk - 750 * self.LOTS) / (125 * self.LOTS)) * (125 * self.LOTS)
                        if p <= lock:
                            st["halt"] = 2
                            self.close_straddle("profit lock")
                            st["status"] = f"profit lock: peak {pk:.0f}, lock {lock}, P&L {p:.0f}"
                            self.log(st["status"], push=True)
        if st["halt"] != 1:
            self.save()
            return
        if st["legs"]:                                               # in a straddle: shift on 150-pt move
            if abs(fut - st["ref"]) >= 150:
                self.close_straddle(f"shift (fut {fut:.0f} vs {st['ref']:.0f})")
                if st["n"] < 6 and x < 2315:
                    self.sell_straddle(exp, atm, fut, "shift")
            return
        if st["n"] == 0 and 930 <= x < 2315:
            if exp == t.strftime("%Y-%m-%d") and x >= 2200:      # 17 Dec 2026: no fresh entry on option expiry day from 22:00
                st["status"] = "option expiry day after 22:00, no fresh entry"
                return
            c, v = self.c.bars5("CRUDEOILM", [(atm, "CE"), (atm, "PE")], self.sess_start, mode="combined")
            if c is None:
                st["status"] = f"waiting for recorder 5-min data on the {atm} straddle"
                if x >= 945 and not st.get("data_warned"):
                    st["data_warned"] = True
                    self.log(f"no 5-min data yet for the {atm} straddle in the recorder (strike missing from Kotak's chain?)", push=True)
                return
            first = self.c.cover.get("CRUDEOILM")
            if first is not None and first > self.sess_start + 30 and not st.get("cover_warned"):
                st["cover_warned"] = True
                self.log(f"VWAP for {atm} starts at {first // 60:02d}:{first % 60:02d}, not 09:00: "
                         "signal may differ from Tradetron", push=True)
            if c < v:
                self.sell_straddle(exp, atm, fut, f"VWAP {c:.1f} < {v:.1f}")
            else:
                st["status"] = f"ATM {atm} straddle {c:.1f} ≥ VWAP {v:.1f}, waiting"

    def sell_straddle(self, exp, atm, fut, why):
        st = self.st
        legs = []
        for ot in ("CE", "PE"):
            n = self.c.leg("CRUDEOILM", exp, atm, ot)
            if n and self.order(n, "SELL", self.LOTS, f"entry {ot} #{st['n'] + 1}"):
                legs.append(n)
        if len(legs) < 2:                                   # strike not found: undo and retry
            for n in legs:
                self.close_leg(n, "exit (other leg not found)")
            st["status"] = f"{atm} CE/PE {exp} not found in Kotak chain, retrying"
            self.save()
            return
        st["legs"], st["ref"], st["n"] = legs, fut, st["n"] + 1
        st["status"] = f"straddle #{st['n']} at {atm} ({why})"
        self.save()

    def close_straddle(self, why):
        for n in self.st["legs"]:
            self.close_leg(n, f"exit straddle ({why})")
        self.st["legs"] = []
        self.save()


# ================================================================= Golden Gold Mini
class GoldenGoldMini(Strategy):
    name, und, tt_id = "Golden Gold Mini", "GOLDM", 999412094
    LOTS = 1
    entry_mode = exit_mode = "mkt"          # Market Price execution
    sess_start = 540

    def fresh(self):
        return {"done": False, "peak": 0.0, "status": "waiting for 15:28"}

    def step(self):
        t = now_ist()
        st = self.st
        if st["done"] or t.weekday() >= 5:
            return
        x = hm(t)
        if "CE" in st or "PE" in st:
            for ot in ("CE", "PE"):
                L = st.get(ot)
                if L and L["open"]:
                    ltp, ts = self.c.ltp(L["neo"])
                    if ltp and time.time() - ts < 15 and ltp <= L["entry"] * 0.5:
                        self.close_leg(L["neo"], f"target 50% {ot}")
                        L["open"] = False
                        self.save()
            if not self.stale():
                p = self.pnl()
                st["peak"] = max(st["peak"], p)
                if x >= 2345:
                    self.exit_all("23:45 exit")
                elif p <= -5000 * self.LOTS:
                    self.exit_all(f"stop ₹5,000 hit (P&L {p:.0f})")
            if not any(st[o]["open"] for o in ("CE", "PE") if o in st) and not self.open_legs():
                st["done"], st["status"] = True, "both legs exited at target"
                self.save()
            return
        if not (1528 <= x < 2300):
            return
        ex = self.c.expiries("GOLDM")
        # Tradetron ATM('Goldm', 0) = near-month GOLDM future LTP rounded to the 500 strike step.
        # Checked on 10, 11, 14, 15, 16 Dec: front future at 15:28 rounded to 500 = Tradetron's strike
        # every day. The recorder's synthetic future tracked the next month (16 Dec: 125600 -> 125500).
        fut = self.c.front_future("GOLDM")
        src = "future"
        if not fut and x >= 1535:                    # Kotak future quote failing: last resort
            fut, src = self.c.synth("GOLDM"), "synthetic"
            if fut and not st.get("synth_warned"):
                st["synth_warned"] = True
                self.log(f"gold future quote not available, using synthetic {fut:.0f} for ATM "
                         "(strike may differ from Tradetron)", push=True)
        if not ex or not fut:
            st["status"] = "waiting for gold future price"
            return
        step = UNDERLYINGS["GOLDM"].get("step", 500)
        want = math.floor(fut / step + 0.5) * step                   # half rounds up
        strikes = self.c.m.strikes_for("GOLDM", ex[0]) or []
        if not strikes:
            self.c.leg("GOLDM", ex[0], want, "CE")                         # loads the chain
            strikes = self.c.m.strikes_for("GOLDM", ex[0]) or []
        if not strikes:
            return
        atm = min(strikes, key=lambda k: (abs(k - want), k))
        self.log(f"ATM {atm:g} from {src} {fut:.0f}")
        for ot in ("PE", "CE"):
            n = self.c.leg("GOLDM", ex[0], atm, ot)
            px = n and self.order(n, "SELL", self.LOTS, f"entry {ot}")
            if px:
                st[ot] = {"neo": n, "entry": px, "open": True}
        st["status"] = f"in trade · ATM {atm:g} straddle"
        self.save()


# ========================================================================= engine
class Engine:
    def __init__(self, market, desk, path, ntfy=""):
        self.book = Book(path)
        self.ctx = Ctx(market, desk, self.book, ntfy)
        self.health = self.ctx.health = Health(self.book, self.ctx.push)
        market.on_rate_limit = lambda: None
        self.strats = [SensexStraddleV3(self.ctx), SensexVwap(self.ctx), NiftyVwapStraddle(self.ctx),
                       CrudeVwapStraddle(self.ctx), GoldenGoldMini(self.ctx)]
        en = self._kv_get()
        for s in self.strats:
            s.enabled = en.get(s.name, True)

    def _kv_get(self):
        try:
            with self.book.lock:
                r = self.book.db.execute("SELECT state FROM algo_state WHERE strat='_enabled' AND day='all'").fetchone()
            return json.loads(r[0]) if r else {}
        except Exception:
            return {}

    def set_enabled(self, name, on):
        for s in self.strats:
            if s.name == name:
                s.enabled = bool(on)
                self.book.event(name, "turned " + ("ON" if on else "OFF"))
        with self.book.lock:
            self.book.db.execute("INSERT OR REPLACE INTO algo_state VALUES ('_enabled','all',?)",
                                 (json.dumps({s.name: s.enabled for s in self.strats}),))
            self.book.db.commit()

    def held(self):
        out = []
        for s in self.strats:
            try:
                out += s.watch()
            except Exception:
                pass
        return out

    def start(self):
        self._loop_t = time.time()
        self._startup_note()
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._watchdog, daemon=True).start()

    def _startup_note(self):
        """An unplanned restart during market hours (crash / out of memory / watchdog) counts against the session.
        update.sh writes /opt/engine/data/planned_restart first, so code updates don't count."""
        flag = os.path.join(os.path.dirname(self.book.path), "planned_restart")
        planned = os.path.exists(flag) and time.time() - os.path.getmtime(flag) < 300
        if planned:
            os.remove(flag)
        t = now_ist()
        if not planned and t.weekday() < 5 and 915 <= hm(t) <= 2345:
            self.health.note("restart", "engine restarted unexpectedly during market hours")

    def _watchdog(self):
        """Self-heal: if the strategy loop stops beating for 30 s (hung call, deadlock), alert and restart the
        service - systemd brings it back in 5 s, state and positions reload from the database."""
        while True:
            time.sleep(5)
            if time.time() - self._loop_t > 120:     # one call is capped at 8 s, so 120 s silent = truly stuck
                since = (now_ist() - __import__("datetime").timedelta(minutes=30)).strftime("%H:%M:%S")
                with self.book.lock:
                    n = self.book.db.execute("SELECT COUNT(*) FROM health WHERE day=? AND ts>=? AND msg LIKE "
                                             "'%auto-restarting%'", (now_ist().strftime("%Y-%m-%d"), since)).fetchone()[0]
                if n >= 2:                  # never restart-loop: alert only
                    self.health.note("loop_stall", "strategy loop frozen again - NOT restarting (2 restarts in 30 min)")
                    self._loop_t = time.time()
                    continue
                self.health.note("loop_stall", f"strategy loop frozen {time.time() - self._loop_t:.0f}s - auto-restarting")
                time.sleep(2)
                flag = os.path.join(os.path.dirname(self.book.path), "planned_restart")
                open(flag, "w").close()          # the restart itself is already counted as loop_stall
                os._exit(1)

    def _beat(self):
        """Heartbeat for diag: proves the strategy loop is alive and shows each strategy's state."""
        if time.time() - getattr(self, "_beat_t", 0) < 5:
            return
        self._beat_t = time.time()
        out = {"at": now_ist().strftime("%H:%M:%S"), "strats": {}}
        for s in self.strats:
            try:
                out["strats"][s.name] = {"on": s.enabled, "done": s.st.get("done"), "err": s.err[:80],
                                         "open": {p["symbol"]: p["qty"] for p in s.open_legs().values()}}
            except Exception as e:
                out["strats"][s.name] = {"err": repr(e)[:80]}
        with open(os.path.join(os.path.dirname(self.book.path), "engine_beat.json"), "w") as f:
            json.dump(out, f)

    # ---- intraday MTM range (day low / high) per strategy, kept in algo_state so restarts keep it
    def _range_get(self, day):
        if getattr(self, "_rng_day", "") != day:
            self._rng_day, self._rng = day, {}
            try:
                with self.book.lock:
                    r = self.book.db.execute("SELECT state FROM algo_state WHERE strat='_mtm_range' AND day=?",
                                             (day,)).fetchone()
                self._rng = json.loads(r[0]) if r else {}
            except Exception:
                self._rng = {}
        return self._rng

    def _curve_get(self, day):
        if getattr(self, "_curve_day", "") != day:
            self._curve_day, self._curve = day, {}
            try:
                with self.book.lock:
                    r = self.book.db.execute("SELECT state FROM algo_state WHERE strat='_mtm_curve' AND day=?",
                                             (day,)).fetchone()
                self._curve = json.loads(r[0]) if r else {}
            except Exception:
                self._curve = {}
        return self._curve

    def mtm_at(self, name, day, hhmm):
        """Engine-1 MTM of one strategy at (or just before) a minute, from the stored curve."""
        cv = self._curve_get(day).get(name, {}) if day == now_ist().strftime("%Y-%m-%d") else {}
        if not cv:
            try:
                with self.book.lock:
                    r = self.book.db.execute("SELECT state FROM algo_state WHERE strat='_mtm_curve' AND day=?",
                                             (day,)).fetchone()
                cv = (json.loads(r[0]) if r else {}).get(name, {})
            except Exception:
                cv = {}
        ks = [k for k in sorted(cv) if k <= hhmm.replace(":", "")]
        return cv[ks[-1]] if ks else (0 if cv else None)

    # ---- Portfolios (17 Dec 2026): book-level stop + profit lock across several strategies, like Tradetron
    #      Portfolio Management. Settings editable from the Algo tab; state per day survives restarts.
    PF_DEFAULT = [
        {"name": "NSE Morning", "strats": ["Sensex Straddle v3", "Sensex Vwap"], "on": True,
         "stop": 10000, "target": 0, "act": 5000, "lock": 3000, "step": 500, "raise": 200, "start": "09:15", "end": "15:30"},
        {"name": "MCX Evening", "strats": ["CrudeoilM Vwap Straddle", "Golden Gold Mini"], "on": True,
         "stop": 10000, "target": 0, "act": 5000, "lock": 3000, "step": 500, "raise": 200, "start": "09:00", "end": "23:55"},
    ]

    def _kv(self, key, day, default):
        try:
            with self.book.lock:
                r = self.book.db.execute("SELECT state FROM algo_state WHERE strat=? AND day=?", (key, day)).fetchone()
            return json.loads(r[0]) if r else default
        except Exception:
            return default

    def _kv_set(self, key, day, val):
        with self.book.lock:
            self.book.db.execute("INSERT OR REPLACE INTO algo_state VALUES (?,?,?)", (key, day, json.dumps(val)))
            self.book.db.commit()

    def portfolios(self):
        if not hasattr(self, "_pf"):
            self._pf = self._kv("_portfolios", "all", None) or json.loads(json.dumps(self.PF_DEFAULT))
            for p in self._pf:
                p.setdefault("target", 0)   # 18 Dec 2026: book target added
            # 19 Dec 2026: a strategy may sit in only one portfolio (Sensex v3 was ticked in MCX Evening too,
            # so MCX's stop/lock could have exited it). Keep it in the first portfolio that lists it.
            if self._dedupe_pf(self._pf):
                self._kv_set("_portfolios", "all", self._pf)
        return self._pf

    @staticmethod
    def _dedupe_pf(pf, keep=None):
        """Remove a strategy from every portfolio but one. keep = name of the portfolio that wins (else the first)."""
        changed, seen = False, {}
        order = sorted(pf, key=lambda p: p["name"] != keep) if keep else pf
        for p in order:
            kept = []
            for n in p["strats"]:
                if n in seen:
                    changed = True
                else:
                    seen[n] = p["name"]
                    kept.append(n)
            p["strats"] = kept
        return changed

    def set_portfolio(self, cfg):
        pf = self.portfolios()
        names = {s.name for s in self.strats}
        for p in pf:
            if p["name"] == cfg.get("name"):
                for k in ("stop", "target", "act", "lock", "step", "raise"):
                    if k in cfg:
                        p[k] = max(0.0, float(cfg[k] or 0))
                if "on" in cfg:
                    p["on"] = bool(cfg["on"])
                if "strats" in cfg:
                    p["strats"] = [n for n in cfg["strats"] if n in names]
                    self._dedupe_pf(pf, keep=p["name"])   # ticking it here takes it out of the other portfolio
                if p["act"] and p["lock"] > p["act"]:
                    raise ValueError("lock can't be above the activation profit")
                if p["target"] and p["act"] and p["target"] <= p["act"]:
                    raise ValueError("target must be above the lock-start profit")
                self._kv_set("_portfolios", "all", pf)
                self.book.event("Portfolio " + p["name"], "settings: " + self._pf_text(p))
                return p
        raise ValueError("unknown portfolio")

    @staticmethod
    def _pf_text(p):
        s = f"{'ON' if p['on'] else 'OFF'} · stop {p['stop']:.0f}"
        if p.get("target"):
            s += f" · target {p['target']:.0f}"
        if p["act"]:
            s += f" · at +{p['act']:.0f} lock {p['lock']:.0f}, every +{p['step']:.0f} raise {p['raise']:.0f}"
        return s

    @staticmethod
    def pf_lock(p, peak):
        """Locked profit for a given peak: lock at act, then +raise for every full +step above act."""
        if not p["act"] or peak < p["act"]:
            return None
        n = int((peak - p["act"]) // p["step"]) if p["step"] else 0
        return p["lock"] + n * p["raise"]

    def _pf_state(self, day):
        if getattr(self, "_pfs_day", "") != day:
            self._pfs_day, self._pfs = day, self._kv("_pf_state", day, {})
        return self._pfs

    def _portfolio_step(self):
        t = now_ist()
        day = t.strftime("%Y-%m-%d")
        sts = self._pf_state(day)
        for p in self.portfolios():
            st = sts.setdefault(p["name"], {"peak": 0.0, "pnl": 0.0, "hit": "", "lock": None})
            ss = [s for s in self.strats if s.name in p["strats"]]
            if not ss:
                continue
            try:
                st["pnl"] = round(sum(s.pnl() for s in ss), 2)
            except Exception:
                continue
            if not p["on"] or st["hit"] or t.weekday() >= 5:
                continue
            if not p["start"].replace(":", "") <= t.strftime("%H%M") <= p["end"].replace(":", ""):
                continue
            if not any(s.open_legs() for s in ss) or any(s.stale() for s in ss):
                continue
            pnl = st["pnl"]
            if pnl > st["peak"]:
                st["peak"] = pnl
            st["lock"] = self.pf_lock(p, st["peak"])
            why = ""
            if p.get("target") and pnl >= p["target"]:
                why = f"portfolio {p['name']} target ₹{p['target']:,.0f} hit (P&L {pnl:,.0f})"
            elif p["stop"] and pnl <= -p["stop"]:
                why = f"portfolio {p['name']} stop ₹{p['stop']:,.0f} hit (P&L {pnl:,.0f})"
            elif st["lock"] is not None and pnl <= st["lock"]:
                why = f"portfolio {p['name']} profit lock ₹{st['lock']:,.0f} hit (peak {st['peak']:,.0f}, P&L {pnl:,.0f})"
            if why:
                st["hit"] = why
                for s in ss:
                    s.exit_all(why)
                    s.st["done"] = True
                    s.save()
                self.book.event("Portfolio " + p["name"], "EXIT ALL: " + why)
                self.ctx.push(why + " - all its strategies exited for the day", tags="warning")
            if time.time() - getattr(self, "_pfs_saved", 0) > 10 or why:
                self._pfs_saved = time.time()
                self._kv_set("_pf_state", day, sts)

    def pf_info(self):
        sts = self._pf_state(now_ist().strftime("%Y-%m-%d"))
        out = []
        for p in self.portfolios():
            st = sts.get(p["name"], {})
            nxt = None
            if p["act"]:
                pk = st.get("peak", 0)
                nxt = p["act"] if pk < p["act"] else p["act"] + (int((pk - p["act"]) // p["step"]) + 1) * p["step"] if p["step"] else None
            out.append(dict(p, pnl=st.get("pnl", 0), peak=st.get("peak", 0), locked=st.get("lock"), hit=st.get("hit", ""),
                            next_at=nxt, text=self._pf_text(p)))
        return out

    def _track_range(self):
        n = time.time()
        if n - getattr(self, "_rng_at", 0) < 2:
            return
        self._rng_at = n
        day = now_ist().strftime("%Y-%m-%d")
        rng, changed = self._range_get(day), False
        self._curve_get(day)
        for s in self.strats:
            try:
                pos = self.book.positions(s.name, self.ctx.ltp, day)
            except Exception:
                continue
            if not pos:  # no trade yet today -> no range
                continue
            p = round(sum(x["realised"] + x["unreal"] for x in pos.values()), 2)
            r = rng.get(s.name)
            if not r:
                pk = max(p, float(s.st.get("peak", 0) or 0))  # keep today's peak if tracking starts mid-day
                rng[s.name] = r = {"lo": p, "hi": pk, "lo_t": now_ist().strftime("%H:%M"), "hi_t": now_ist().strftime("%H:%M")}
                changed = True
            if p < r["lo"]:
                r["lo"], r["lo_t"], changed = p, now_ist().strftime("%H:%M"), True
            if p > r["hi"]:
                r["hi"], r["hi_t"], changed = p, now_ist().strftime("%H:%M"), True
            # 17 Dec 2026: minute-by-minute MTM, so the evening check can compare with Tradetron at the exact
            # minute Tradetron exited (portfolio stop, manual exit, pause) instead of comparing different days
            cv = self._curve.setdefault(s.name, {})
            k = now_ist().strftime("%H%M")
            if cv.get(k) != round(p):
                cv[k] = round(p)
                self._curve_dirty = True
        if getattr(self, "_curve_dirty", False) and n - getattr(self, "_curve_saved", 0) > 20:
            self._curve_saved, self._curve_dirty = n, False
            try:
                with self.book.lock:
                    self.book.db.execute("INSERT OR REPLACE INTO algo_state VALUES ('_mtm_curve',?,?)",
                                         (day, json.dumps(self._curve, separators=(",", ":"))))
                    self.book.db.commit()
            except Exception:
                pass
        if changed and n - getattr(self, "_rng_saved", 0) > 10:
            self._rng_saved = n
            try:
                with self.book.lock:
                    self.book.db.execute("INSERT OR REPLACE INTO algo_state VALUES ('_mtm_range',?,?)",
                                         (day, json.dumps(rng)))
                    self.book.db.commit()
            except Exception:
                pass

    def daily_report(self, day=None):
        """Compact per-strategy summary for the evening Tradetron comparison."""
        day = day or now_ist().strftime("%Y-%m-%d")
        out = {"type": "algo-daily", "day": day, "strats": {}}
        for s in self.strats:
            try:
                pos = self.book.positions(s.name, self.ctx.ltp, day)
                tr = self.book.trades(s.name, day)
                out["strats"][s.name] = {
                    "pnl": round(sum(p["realised"] + p["unreal"] for p in pos.values()), 2),
                    "open": sum(1 for p in pos.values() if p.get("qty")),
                    "trades": len(tr),
                    "first": tr[0]["ts"][-8:] if tr else "",
                    "last": tr[-1]["ts"][-8:] if tr else "",
                    "on": s.enabled,
                    "err": getattr(s, "err", "")[:80],
                    "fills": [f'{x["ts"][-8:-3]} {x["side"]} {x["symbol"]} {x["qty"]}@{x["price"]}' for x in tr][:24],
                }
            except Exception as e:
                out["strats"][s.name] = {"err": repr(e)[:120]}
        return out

    def _maybe_report(self):
        n = now_ist()
        if n.weekday() >= 5 or (n.hour, n.minute) < (23, 50):
            return
        day = n.strftime("%Y-%m-%d")
        if getattr(self, "_reported", "") == day:
            return
        self._reported = day
        self.ctx.push(json.dumps(self.daily_report(day), separators=(",", ":"))[:3900],
                      title="Algo daily report " + day, tags="bar_chart")
        for name, cv in self._curve_get(day).items():
            ks = sorted(cv)
            if not ks:
                continue
            step = max(1, math.ceil(len(ks) / 330))   # keep each message under ntfy's 4 KB
            pts = [ks[i] for i in range(0, len(ks), step)]
            if pts[-1] != ks[-1]:
                pts.append(ks[-1])
            body = {"type": "algo-mtm", "day": day, "strat": name, "curve": ",".join(f"{k}:{cv[k]}" for k in pts)}
            time.sleep(1)
            self.ctx.push(json.dumps(body, separators=(",", ":"))[:3900], title=f"Algo MTM {name} {day}")

    def _lots_note(self):
        """19 Dec 2026: at 09:15 push today's lots for each Sensex strategy (the Tradetron day schedule), so a
        lot mismatch like 17 Dec's (4L on Engine-1 vs 3L on Tradetron) is seen before the 09:50 entry."""
        n = now_ist()
        if n.weekday() >= 5 or (n.hour, n.minute) < (9, 15) or (n.hour, n.minute) > (9, 45):
            return
        day = n.strftime("%Y-%m-%d")
        if getattr(self, "_lots_day", "") == day:
            return
        ex = self.ctx.expiries("SENSEX")
        if not ex:
            return
        self._lots_day = day
        exp_day = " (expiry day)" if ex[0] == day else ""
        msg = (f"Lots today{exp_day}: Sensex Straddle v3 {sensex_lots(n, ex)}L, Sensex Vwap {sensex_vwap_lots(n, ex)}L "
               f"(hedges {VWAP_HEDGE_LOTS}L), CrudeoilM {CrudeVwapStraddle.LOTS}L, Golden Gold Mini {GoldenGoldMini.LOTS}L")
        self.book.event("Lots check", msg)
        self.ctx.push(msg, title="Algo lots check", tags="clipboard")

    def _loop(self):
        while True:
            try:
                self._maybe_report()
            except Exception:
                pass
            try:
                self._lots_note()
            except Exception:
                pass
            try:
                self._track_range()
            except Exception:
                pass
            try:
                self._portfolio_step()
            except Exception as e:
                if time.time() - getattr(self, "_pf_err_t", 0) > 300:
                    self._pf_err_t = time.time()
                    self.book.event("Portfolio", "ERROR " + repr(e)[:200])
            self._loop_t = time.time()
            try:
                self._beat()
            except Exception:
                pass
            for s in self.strats:
                self._loop_t = time.time()
                try:
                    s.roll_day()
                    if s.enabled and s.st.get("done") and s.open_legs():   # done but legs left open: flatten
                        if time.time() - getattr(s, "_flat_t", 0) > 5:
                            s._flat_t = time.time()
                            s.exit_all((s.st.get("status") or "exit").replace("EXIT RETRYING: ", ""))
                    if s.enabled:
                        s.step()
                    s.err = ""
                except Exception as e:
                    s.err = repr(e)[:200]
                    if not getattr(s, "_last_tb", None) or time.time() - s._last_tb > 300:
                        s._last_tb = time.time()
                        s.log("ERROR " + traceback.format_exc()[-400:])
            time.sleep(1)

    def info(self):
        out = []
        for s in self.strats:
            try:
                d = s.info()
                d["daily"] = self.book.daily(s.name, self.ctx.ltp)
                r = self._range_get(now_ist().strftime("%Y-%m-%d")).get(s.name)
                if r:  # include the live value so the bar never lags the card
                    d["range"] = dict(r, lo=min(r["lo"], d["pnl"]), hi=max(r["hi"], d["pnl"]))
                out.append(d)
            except Exception as e:
                out.append({"name": s.name, "err": repr(e)})
        try:
            h = self.health.report()
        except Exception as e:
            h = {"err": repr(e)}
        m = self.ctx.m
        h["gov"] = {"q": round(getattr(m, "q_every", 1), 1), "c": round(getattr(m, "c_every", 3), 1),
                    "rl": getattr(m, "rl_count", 0), "rebuilds": getattr(m.c, "rebuilds", 0), "loop_age": round(time.time() - getattr(self, "_loop_t", 0), 1)}
        try:
            pf = self.pf_info()
        except Exception as e:
            pf = [{"name": "error", "err": repr(e)}]
        return {"strats": out, "events": self.book.events(n=60), "health": h, "portfolios": pf}
