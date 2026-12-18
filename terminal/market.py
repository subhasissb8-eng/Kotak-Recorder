"""Live market data for the terminal, from Kotak Neo REST (consumer key only).

One background thread polls:
  * the option chain of the selected underlying/expiry (every CHAIN_EVERY s)
  * index spot + every instrument we hold (every QUOTE_EVERY s)
and keeps 1-min spot candles and the 1-min ATM straddle series in memory.
"""
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
CHAIN_EVERY = 3.0        # 17 Dec 2026: was 2.0 - Kotak 429 rate limits
QUOTE_EVERY = 1.0
STRIKES = 40
RECORDER_DB = os.environ.get("RECORDER_DB", "/opt/engine/data/market.db")

# label -> F&O segment, index quote (segment, token), strike step
UNDERLYINGS = {
    "NIFTY": {"fo": "nse_fo", "idx": ("nse_cm", "Nifty 50"), "step": 50},
    "BANKNIFTY": {"fo": "nse_fo", "idx": ("nse_cm", "Nifty Bank"), "step": 100},
    "SENSEX": {"fo": "bse_fo", "idx": ("bse_cm", "SENSEX"), "step": 100},
    "CRUDEOILM": {"fo": "mcx_fo", "idx": None, "step": 50, "mcx": True},
    "GOLDM": {"fo": "mcx_fo", "idx": None, "step": 500, "mcx": True},
}


def now_ist():
    return datetime.now(IST)


def is_mcx(und):
    return bool(UNDERLYINGS.get(und, {}).get("mcx"))


def market_open(t=None, und=None):
    """NSE/BSE 09:15-15:30; MCX 09:00-23:30 (Mon-Fri)."""
    if os.environ.get("TERMINAL_FORCE_OPEN"):
        return True
    t = t or now_ist()
    if t.weekday() >= 5:
        return False
    if is_mcx(und):
        return dtime(9, 0) <= t.time() <= dtime(23, 30)
    return dtime(9, 15) <= t.time() <= dtime(15, 30)


def fnum(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


class Market:
    def __init__(self, client, held_fn=lambda: []):
        self.c = client
        self.held_fn = held_fn            # returns list of neoSymbols we hold
        self.lock = threading.RLock()
        self.und = "NIFTY"
        self.expiry = None                # None -> nearest
        self.expiries = {}                # und -> [iso dates]
        self.chain = {}                   # strike -> {"CE": row, "PE": row}
        self.chain_ts = 0
        self.chain_err = ""
        self.lot = 0
        self.chain_expiry = None
        self.spot = {}                    # und -> {"ltp","prev","ts"}
        self.ltp = {}                     # neoSymbol -> (ltp, ts)
        self.meta = {}                    # neoSymbol -> instrument info
        self.candles = {}                 # und -> {"HH:MM": [o,h,l,c]}
        self.straddle = {}                # (und, expiry) -> {"HH:MM": value}
        self.backfilled = set()
        self.day = now_ist().date()
        self.on_tick = None               # callback after each quote cycle
        self._stop = False

    # ---------------------------------------------------------------- control
    def select(self, und, expiry=None):
        if und not in UNDERLYINGS:
            raise ValueError("unknown underlying")
        with self.lock:
            if und != self.und or expiry != self.expiry:
                self.und, self.expiry = und, expiry
                self.chain, self.chain_ts = {}, 0
        self._refresh_chain()

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    # ---------------------------------------------------------------- polling
    def _loop(self):
        last_chain = last_quote = 0
        self.cool_until = 0
        self.q_every, self.c_every, self._rl_t, self.rl_count = QUOTE_EVERY, CHAIN_EVERY, 0, 0
        while not self._stop:
            t = time.time()
            if t < self.cool_until:              # backing off after a Kotak 429
                time.sleep(0.2)
                continue
            if now_ist().date() != self.day:          # new day: clear intraday series
                with self.lock:
                    self.day = now_ist().date()
                    self.candles, self.straddle, self.backfilled = {}, {}, set()
            try:
                if self._rl_t and t - self._rl_t > 60 and (self.q_every > QUOTE_EVERY or self.c_every > CHAIN_EVERY):
                    self.q_every = max(QUOTE_EVERY, self.q_every / 1.25)    # clean for 60 s: speed back up
                    self.c_every = max(CHAIN_EVERY, self.c_every / 1.25)
                    self._rl_t = t
                if t - last_chain >= self.c_every:
                    last_chain = t
                    self._refresh_chain()
                if t - last_quote >= self.q_every:
                    last_quote = t
                    self._refresh_quotes()
                    if self.on_tick:
                        self.on_tick()
            except Exception as e:  # never let the loop die
                self.chain_err = f"loop: {e!r}"[:200]
                self._throttled(e)
            time.sleep(0.2)

    def _throttled(self, e):
        """Adaptive governor: on a Kotak 429 pause 2 s and poll slower (quotes up to 4 s, chain up to 10 s);
        the loop speeds back up after each clean minute. Stop checks fetch their own quote, so they never wait."""
        if "429" in repr(e) or "rate limit" in repr(e).lower():
            self.rl_count = getattr(self, "rl_count", 0) + 1
            self._rl_t = time.time()
            self.cool_until = time.time() + 2
            self.q_every = min(4.0, getattr(self, "q_every", QUOTE_EVERY) * 1.5)
            self.c_every = min(10.0, getattr(self, "c_every", CHAIN_EVERY) * 1.5)

    def _load_expiries(self, und):
        if und in self.expiries:
            return
        try:
            r = self.c.expiries(exchange=UNDERLYINGS[und]["fo"], underlying=und, instrument_type="option")
            data = r.get("data", r) if isinstance(r, dict) else r
            if isinstance(data, dict):
                data = data.get("expiries") or data.get("expiry") or []
            exps = sorted({str(x)[:10] for x in data if x})
            if exps:
                self.expiries[und] = exps
        except Exception:
            pass

    def _refresh_chain(self):
        und, exp = self.und, self.expiry
        self._load_expiries(und)
        r = self.c.option_chain(exchange=UNDERLYINGS[und]["fo"], underlying=und, expiry=exp, count=STRIKES)
        rows, lot, cexp = self._parse_chain(r, und)
        if not rows:
            self.chain_err = "chain not readable: " + str(r)[:160]
            try:
                with open(os.path.join(os.path.dirname(RECORDER_DB), "chain_sample.json"), "w") as f:
                    json.dump(r, f, default=str)
            except Exception:
                pass
            return
        ts = time.time()
        with self.lock:
            if und != self.und or exp != self.expiry:
                return                       # selection changed meanwhile
            self.chain, self.lot, self.chain_expiry, self.chain_ts = rows, lot, cexp, ts
            self.chain_err = ""
            for k, legs in rows.items():
                for leg in legs.values():
                    if fnum(leg.get("ltp")) > 0:          # 19 Dec 2026: a 0 price is "no quote", not a price
                        self.ltp[leg["neo"]] = (leg["ltp"], ts)
            st = self.atm_straddle()
            if st and is_mcx(und):          # MCX has no index: use the synthetic future as spot
                prev = self.spot.get(und, {}).get("prev")
                self.spot[und] = {"ltp": st["synth"], "prev": prev, "ts": ts}
                self._candle(und, st["synth"])
            if st and market_open(und=und):
                self.straddle.setdefault((und, cexp), {})[now_ist().strftime("%H:%M")] = st["value"]
        if (und, cexp) not in self.backfilled:
            self.backfilled.add((und, cexp))
            threading.Thread(target=self._backfill, args=(und, cexp), daemon=True).start()

    def _parse_chain(self, r, und):
        """Accepts both the documented shape and Kotak's live short-key shape."""
        if not isinstance(r, dict):
            return {}, 0, None
        d = r.get("data") if isinstance(r.get("data"), dict) else r
        if not isinstance(d, dict) or not (d.get("call") or d.get("put")):
            return {}, 0, None
        cd = d.get("common_data", {}) or {}
        lot = int(fnum(cd.get("mktLot"), 0))
        mult = fnum(cd.get("multiplier"), 1) or 1
        cexp = cd.get("expiryDt")
        rows = {}
        for side in ("call", "put"):
            for item in d.get(side) or []:
                ins = item.get("instrument") or item.get("inst") or {}
                q = item.get("quote") or item.get("q") or {}
                oi = item.get("openInterest") or item.get("oi") or {}
                neo = ins.get("neoSymbol")
                sym = ins.get("symbol") or ins.get("trdSym") or ""
                ot = (ins.get("optionType") or ins.get("optTp") or ("CE" if side == "call" else "PE")).upper()
                k = 0.0
                for key in ("strikePrice", "strike", "stkPrc", "sp", "strkPrc"):
                    if ins.get(key) not in (None, ""):
                        k = fnum(ins.get(key))
                        break
                if not k:
                    k = strike_from_symbol(sym, und)
                if not neo or not k:
                    continue
                ltp = fnum(q.get("ltp", q.get("lp"))) or fnum(deep(item, ("ltp", "lp", "lastPrice")))
                row = {
                    "neo": neo, "symbol": sym, "strike": k, "type": ot,
                    "ltp": ltp, "prev": fnum(q.get("prevClose", q.get("pc"))),
                    "oi": fnum(oi.get("current", oi.get("cur"))), "oichg": fnum(oi.get("change", oi.get("chg"))),
                }
                rows.setdefault(k, {})[ot] = row
                self.meta[neo] = {"symbol": sym, "strike": k, "type": ot, "und": und,
                                  "expiry": cexp, "lot": lot, "mult": mult, "seg": neo.split("|")[0]}
        return rows, lot, cexp

    def _refresh_quotes(self):
        idx = [(u, UNDERLYINGS[u]["idx"]) for u in UNDERLYINGS if UNDERLYINGS[u]["idx"]]
        idx.append(("VIX", ("nse_cm", "India VIX")))          # Home screen card
        held = [n for n in self.held_fn() if n]
        toks = [{"instrument_token": tok, "exchange_segment": seg} for _, (seg, tok) in idx]
        toks += [{"instrument_token": n.split("|")[1], "exchange_segment": n.split("|")[0]} for n in held]
        out = []
        for i in range(0, len(toks), 50):
            try:
                r = self.c.quotes(instrument_tokens=toks[i:i + 50], quote_type="all")
            except Exception as e:
                self.chain_err = f"quotes: {e!r}"[:200]
                self._throttled(e)
                continue
            out += r if isinstance(r, list) else (r.get("data") or [] if isinstance(r, dict) else [])
        ts = time.time()
        keys = [f"{t['exchange_segment']}|{t['instrument_token']}" for t in toks]
        by_key = {}
        for q in out:
            if isinstance(q, dict):
                by_key[f"{q.get('exchange')}|{q.get('exchange_token')}".lower()] = q
        with self.lock:
            for pos, key in enumerate(keys):
                q = by_key.get(key.lower())
                if q is None and len(out) == len(keys) and isinstance(out[pos], dict):
                    q = out[pos]
                if not q:
                    continue
                ltp = fnum(q.get("ltp"))
                if not ltp:
                    continue
                if pos < len(idx):
                    u = idx[pos][0]
                    prev = fnum((q.get("ohlc") or {}).get("close")) or (ltp - fnum(q.get("change")))
                    self.spot[u] = {"ltp": ltp, "prev": prev, "ts": ts}
                    self._candle(u, ltp)
                else:
                    if ltp and ltp > 0:
                        self.ltp[key] = (ltp, ts)

    def _candle(self, und, px):
        if not market_open(und=und):
            return
        m = now_ist().strftime("%H:%M")
        c = self.candles.setdefault(und, {})
        if m in c:
            o, h, l, _ = c[m]
            c[m] = [o, max(h, px), min(l, px), px]
        else:
            c[m] = [px, px, px, px]

    def backfill_index(self, und):
        """Home sparklines: today's 1-min closes for an index (NIFTY/BANKNIFTY/SENSEX/VIX), once a day."""
        key = ("home", und, now_ist().strftime("%Y-%m-%d"))
        if key in self.backfilled:
            return
        self.backfilled.add(key)
        idx = ("nse_cm", "India VIX") if und == "VIX" else UNDERLYINGS[und]["idx"]
        try:
            r = self.c.historical_data(neosymbol=f"{idx[0]}|{idx[1]}", interval="1min",
                                       from_date=now_ist().strftime("%Y-%m-%d"), to_date=now_ist().strftime("%Y-%m-%d"))
            rows = ((r or {}).get("data") or {}).get("candles") or []
            with self.lock:
                c = self.candles.setdefault(und, {})
                for row in rows:
                    m = str(row[0])[11:16]
                    if m not in c:
                        c[m] = [fnum(row[1]), fnum(row[2]), fnum(row[3]), fnum(row[4])]
        except Exception:
            pass

    # -------------------------------------------------------------- backfill
    def _backfill(self, und, cexp):
        """Today's spot candles from Kotak history, today's straddle from the recorder DB."""
        today = now_ist().strftime("%Y-%m-%d")
        idx = UNDERLYINGS[und]["idx"]
        try:
            if not idx:
                raise ValueError("no index history for MCX")
            seg, tok = idx
            r = self.c.historical_data(neosymbol=f"{seg}|{tok}", interval="1min", from_date=today, to_date=today)
            candles = ((r or {}).get("data") or {}).get("candles") or []
            with self.lock:
                c = self.candles.setdefault(und, {})
                for row in candles:
                    m = str(row[0])[11:16]
                    if m not in c:
                        c[m] = [fnum(row[1]), fnum(row[2]), fnum(row[3]), fnum(row[4])]
        except Exception:
            pass
        if not os.path.exists(RECORDER_DB):
            return
        try:
            db = sqlite3.connect(f"file:{RECORDER_DB}?mode=ro", uri=True, timeout=5)
            rows = db.execute("SELECT ts, payload FROM chain_snap WHERE label=? AND ok=1 AND ts LIKE ?",
                              (und, today + "%")).fetchall()
            db.close()
        except Exception:
            return
        series = {}
        for ts, payload in rows:
            try:
                chain, _, e = self._parse_chain(json.loads(payload), und)
            except Exception:
                continue
            if cexp and e and e != cexp:
                continue
            st = straddle_of(chain)
            if st:
                series[ts[11:16]] = st["value"]
        with self.lock:
            s = self.straddle.setdefault((und, cexp), {})
            for k, v in series.items():
                s.setdefault(k, v)

    # --------------------------------------------------------------- lookups
    def price(self, neo):
        v = self.ltp.get(neo)
        return v if v else (0.0, 0)

    def atm_straddle(self):
        return straddle_of(self.chain)

    def find(self, und, expiry, strike, otype):
        """Instrument for und/expiry/strike/type; fetches that chain if not loaded."""
        for neo, m in list(self.meta.items()):
            if m["und"] == und and m["expiry"] == expiry and m["strike"] == strike and m["type"] == otype:
                return neo
        for count in (100, 200):
            r = self.c.option_chain(exchange=UNDERLYINGS[und]["fo"], underlying=und, expiry=expiry, count=count)
            rows, _, _ = self._parse_chain(r, und)
            leg = rows.get(strike, {}).get(otype)
            if leg:
                if fnum(leg.get("ltp")) > 0:
                    self.ltp[leg["neo"]] = (leg["ltp"], time.time())
                return leg["neo"]
        return None

    def strikes_for(self, und, expiry):
        return sorted({m["strike"] for m in self.meta.values() if m["und"] == und and m["expiry"] == expiry})

    def best_price(self, neo, side):
        """Paper fill price: best bid for SELL, best ask for BUY; LTP if no depth."""
        seg, tok = neo.split("|")
        try:
            r = self.c.quotes(instrument_tokens=[{"instrument_token": tok, "exchange_segment": seg}], quote_type="all")
            q = r[0] if isinstance(r, list) and r else {}
            depth = q.get("depth") or {}
            book = depth.get("buy" if side == "SELL" else "sell") or []
            px = fnum(book[0].get("price")) if book else 0
            ltp = fnum(q.get("ltp"))
            if ltp and ltp > 0:
                self.ltp[neo] = (ltp, time.time())
            if px > 0:
                return px, "depth"
            if ltp > 0:
                return ltp, "ltp"
        except Exception:
            pass
        ltp, ts = self.price(neo)
        return (ltp, "cached") if ltp else (0, "none")


def deep(obj, keys):
    """First value for any of `keys` anywhere inside nested dicts."""
    if isinstance(obj, dict):
        for k in keys:
            if obj.get(k) not in (None, ""):
                return obj[k]
        for v in obj.values():
            r = deep(v, keys)
            if r is not None:
                return r
    return None


def strike_from_symbol(sym, und):
    """NIFTY26D1523900CE (weekly) or NIFTY26DEC23900CE (monthly) -> 23900."""
    if not sym.startswith(und) or sym[-2:] not in ("CE", "PE"):
        return 0.0
    body = sym[len(und):-2]
    if len(body) < 5:
        return 0.0
    if len(body) > 7 and body[:2].isdigit() and body[2:5].isalpha() and body[5:7].isdigit() and und in ("CRUDEOILM", "GOLDM", "CRUDEOIL", "GOLD", "SILVERM", "NATURALGAS"):
        return fnum(body[7:])                         # MCX: 16DEC26 + strike
    body = body[2:]                                   # year
    body = body[3:]                                   # 'DEC' (monthly) or 'D15' (weekly)
    return fnum(body)


def straddle_of(chain):
    """ATM = strike where |CE-PE| is smallest. Returns strike, CE, PE, value, synthetic fut."""
    best = None
    for k, legs in chain.items():
        ce, pe = legs.get("CE"), legs.get("PE")
        if not ce or not pe or ce["ltp"] <= 0 or pe["ltp"] <= 0:
            continue
        d = abs(ce["ltp"] - pe["ltp"])
        if best is None or d < best[0]:
            best = (d, k, ce["ltp"], pe["ltp"])
    if not best:
        return None
    _, k, ce, pe = best
    return {"strike": k, "ce": ce, "pe": pe, "value": round(ce + pe, 2), "synth": round(k + ce - pe, 2)}
