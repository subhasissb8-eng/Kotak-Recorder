"""19 Dec 2026: back-fill the recorder DB with past sessions from Upstox (expired weekly/monthly options).

For each past trading day that the recorder doesn't have, it writes one chain_snap row per minute
(09:16..15:30) in the same JSON shape the recorder stores from Kotak, so every tool (Trending OI,
OI Spurt, straddle chart, Trend, day picker) works on those days unchanged.

Data: 1-minute candles [ts, open, high, low, close, volume, oi] for the nearest-expiry options,
ATM +/- WIDTH strikes around the day's index range. The Upstox token is used in memory only.
"""
import datetime as dt
import json
import os
import sqlite3
import threading
import time
import urllib.parse as up
import urllib.request

from market import RECORDER_DB, now_ist

API = "https://api.upstox.com"
UNDS = {   # label -> (index key, strike step, lot)
    "NIFTY": ("NSE_INDEX|Nifty 50", 50, 65),
    "BANKNIFTY": ("NSE_INDEX|Nifty Bank", 100, 30),
    "SENSEX": ("BSE_INDEX|SENSEX", 100, 20),
}
WIDTH = 20          # strikes either side of the day's ATM range


class History:
    def __init__(self):
        self.st = {"running": False, "msg": "", "done": 0, "total": 0, "days": {}, "err": ""}
        self.lock = threading.Lock()

    # ---------------------------------------------------------------- http
    def _get(self, path, token, params=None):
        url = API + path + ("?" + up.urlencode(params) if params else "")
        for a in range(8):
            req = urllib.request.Request(url, headers={"Accept": "application/json", "Authorization": "Bearer " + token,
                                                  "User-Agent": "Mozilla/5.0 (Engine-1 history)"})   # Cloudflare blocks urllib's default
            try:
                with urllib.request.urlopen(req, timeout=40) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise RuntimeError("Upstox token rejected (expired or wrong) - paste a fresh one")
                if e.code == 429:
                    self.st["msg"] = "Upstox rate limit - pausing 60 s"
                    time.sleep(60)
                    continue
                if e.code >= 500:
                    time.sleep(5)
                    continue
                if e.code == 403:
                    raise RuntimeError("Upstox refused the request (403)")
                return {}
            except Exception:
                time.sleep(3)
        return {}

    # ---------------------------------------------------------------- public
    def status(self):
        return dict(self.st)

    def start(self, token, days=30, unds=None):
        with self.lock:
            if self.st["running"]:
                return False, "already running"
            self.st = {"running": True, "msg": "starting", "done": 0, "total": 0, "days": {}, "err": ""}
        threading.Thread(target=self._run, args=(token.strip(), int(days), unds or list(UNDS)), daemon=True).start()
        return True, "started"

    # ---------------------------------------------------------------- worker
    def _have(self, label):
        try:
            db = sqlite3.connect(RECORDER_DB, timeout=30)
            rows = db.execute("SELECT substr(ts,1,10), COUNT(*) FROM chain_snap WHERE label=? AND ok=1 GROUP BY 1",
                              (label,)).fetchall()
            db.close()
            return {d for d, n in rows if n >= 300}          # a near-full session is already there
        except Exception:
            return set()

    def _run(self, token, ndays, unds):
        try:
            end = now_ist().date() - dt.timedelta(days=1)
            start = end - dt.timedelta(days=min(ndays, 30) - 1)   # Upstox: 1-min candles up to 1 month a call
            for label in unds:
                self._one(label, token, start, end)
            self.st["msg"] = "✓ done: " + ", ".join(f"{u} {n} days" for u, n in self.st["days"].items())
        except Exception as e:
            self.st["err"] = str(e)
            self.st["msg"] = "✗ " + str(e)
        finally:
            self.st["running"] = False

    def _one(self, label, token, start, end):
        ikey, step, lot = UNDS[label]
        self.st["msg"] = f"{label}: index minutes"
        j = self._get(f"/v3/historical-candle/{up.quote(ikey, safe='')}/minutes/1/{end}/{start}", token)
        idx = (j.get("data") or {}).get("candles") or []
        rng = {}                                            # day -> (lo, hi) of the index
        spot = {}                                           # "YYYY-MM-DD HH:MM" (snapshot stamp) -> index close
        for c in idx:
            d = c[0][:10]
            hh, mm = int(c[0][11:13]), int(c[0][14:16]) + 1
            spot[f"{d} {hh + mm // 60:02d}:{mm % 60:02d}"] = c[4]
            lo, hi = rng.get(d, (1e12, 0))
            rng[d] = (min(lo, c[3]), max(hi, c[2]))
        have = self._have(label)
        days = sorted(d for d in rng if d not in have)
        if not days:
            self.st["days"][label] = 0
            return
        exps = (self._get("/v2/expired-instruments/expiries", token, {"instrument_key": ikey}).get("data") or [])
        live = self._get("/v2/option/contract", token, {"instrument_key": ikey}).get("data") or []
        live_exps = sorted({c.get("expiry") for c in live if c.get("expiry")})
        allx = sorted(set(exps) | set(live_exps))
        by_exp = {}                                         # expiry -> [days]
        for d in days:
            fut = [e for e in allx if e >= d]
            if fut:
                by_exp.setdefault(fut[0], []).append(d)    # recorder follows the nearest expiry
        # contracts and the strikes each expiry needs
        jobs = []
        for E, ds in sorted(by_exp.items()):
            if E in exps:
                cj = self._get("/v2/expired-instruments/option/contract", token, {"instrument_key": ikey, "expiry_date": E})
            else:
                cj = self._get("/v2/option/contract", token, {"instrument_key": ikey, "expiry_date": E})
            con = {(float(c["strike_price"]), c["instrument_type"]): c["instrument_key"] for c in cj.get("data") or []}
            lo = min(rng[d][0] for d in ds)
            hi = max(rng[d][1] for d in ds)
            ks = {k for k, _ in con if round(lo / step) * step - WIDTH * step <= k <= round(hi / step) * step + WIDTH * step}
            for k in sorted(ks):
                for ot in ("CE", "PE"):
                    key = con.get((k, ot))
                    if key:
                        jobs.append((E, ds, k, ot, key, E in exps))
        self.st["total"] += len(jobs)
        data = {}                                           # day -> minute -> {(k, ot): (close, cumvol, oi)}
        prev_close = {}                                     # (day, k, ot) -> previous session close / oi
        for E, ds, k, ot, key, expired in jobs:
            d0, d1 = ds[0], ds[-1]
            # one session before the first day, for prev close and OI change
            p0 = (dt.date.fromisoformat(d0) - dt.timedelta(days=5)).isoformat()
            if expired:
                path = f"/v2/expired-instruments/historical-candle/{up.quote(key, safe='')}/1minute/{d1}/{p0}"
            else:
                path = f"/v3/historical-candle/{up.quote(key, safe='')}/minutes/1/{d1}/{p0}"
            rows = sorted((self._get(path, token).get("data") or {}).get("candles") or [])
            self.st["done"] += 1
            self.st["msg"] = f"{label}: options {self.st['done']}/{self.st['total']}"
            cum, last_day, last = {}, None, None
            for c in rows:
                d, m = c[0][:10], c[0][11:16]
                if d != last_day:
                    if last is not None:
                        prev_close[(d, k, ot)] = last       # previous session's (close, oi)
                    last_day = d
                cum[d] = cum.get(d, 0) + (c[5] or 0)
                last = (c[4], c[6])
                if d in ds:
                    hh, mm = int(m[:2]), int(m[3:5]) + 1    # snapshot stamped at the end of the minute
                    hh, mm = hh + mm // 60, mm % 60
                    data.setdefault(d, {}).setdefault(f"{hh:02d}:{mm:02d}", {})[(k, ot)] = (c[4], cum[d], c[6])
            time.sleep(0.35)                                # stay well under Upstox's limits
        self.st["msg"] = f"{label}: writing"
        db = sqlite3.connect(RECORDER_DB, timeout=60)
        written = 0
        for d, mins_ in sorted(data.items()):
            E = next(e for e, ds in by_exp.items() if d in ds)
            state = {}                                      # carry last value forward for quiet strikes
            for m in sorted(mins_):
                if not ("09:16" <= m <= "15:30"):
                    continue
                state.update(mins_[m])
                call, put = [], []
                for (k, ot), (cl, vol, oi) in state.items():
                    pc, poi = prev_close.get((d, k, ot), (None, None))
                    it = {"instrument": {"neoSymbol": f"hist|{label}{E}{int(k)}{ot}", "symbol": f"{label}{E}{int(k)}{ot}",
                                         "strikePrice": k, "optionType": ot},
                          "quote": {"ltp": cl, "volume": vol, "prevClose": pc},
                          "openInterest": {"current": oi, "previous": poi, "change": (oi - poi) if poi is not None else 0}}
                    (call if ot == "CE" else put).append(it)
                payload = {"data": {"common_data": {"mktLot": lot, "expiryDt": E, "source": "upstox-history",
                                                    "spot": spot.get(f"{d} {m}")},
                                    "call": call, "put": put}}
                db.execute("INSERT OR IGNORE INTO chain_snap VALUES (?,?,?,?)", (f"{d} {m}", label, 1, json.dumps(payload)))
            written += 1
            db.commit()
        db.close()
        self.st["days"][label] = written
