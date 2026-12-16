"""Fake Kotak client for testing the terminal without a market (TERMINAL_MOCK=1)."""
import math
import random
import time
from datetime import date, timedelta

BASE = {"NIFTY": (25870.0, 50, 65, "nse_fo", "Nifty 50"), "BANKNIFTY": (58900.0, 100, 30, "nse_fo", "Nifty Bank"),
        "SENSEX": (84500.0, 100, 20, "bse_fo", "SENSEX"),
        "CRUDEOILM": (5600.0, 50, 10, "mcx_fo", "-"), "GOLDM": (132000.0, 500, 1, "mcx_fo", "--")}
VIX = [14.25]


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(s, k, t, v, call):
    if t <= 0:
        return max(0.0, s - k) if call else max(0.0, k - s)
    d1 = (math.log(s / k) + 0.5 * v * v * t) / (v * math.sqrt(t))
    d2 = d1 - v * math.sqrt(t)
    return s * ncdf(d1) - k * ncdf(d2) if call else k * ncdf(-d2) - s * ncdf(-d1)


class MockKotak:
    def __init__(self):
        self.spot = {u: b[0] for u, b in BASE.items()}
        self.t0 = time.time()
        self.tokens = {}  # token -> (und, strike, type, expiry)

    def _walk(self):
        for u in self.spot:
            self.spot[u] *= 1 + random.gauss(0, 0.00015)

    def _price(self, und, k, ot, exp):
        days = max(0.3, (date.fromisoformat(exp) - date.today()).days + 0.3)
        return round(bs(self.spot[und], k, days / 365, 0.12, ot == "CE"), 2)

    def expiries(self, exchange, underlying, instrument_type=None):
        d = date.today()
        out = [(d + timedelta(days=i)).isoformat() for i in range(0, 30) if (d + timedelta(days=i)).weekday() == 1]
        return {"expiries": out[:4]}

    def option_chain(self, exchange, underlying, expiry=None, instrument_type=None, count=40):
        self._walk()
        if instrument_type == "fut":
            return {"data": {"fut": [{"inst": {"symbol": underlying + "FUT"}, "quote": {"ltp": f"{self.spot[underlying]:.2f}"}}]}}
        s, step, lot, seg, _ = BASE[underlying]
        exp = expiry or self.expiries(exchange, underlying)["expiries"][0]
        atm = round(self.spot[underlying] / step) * step
        calls, puts = [], []
        for i in range(-(count // 2), count // 2 + 1):
            k = atm + i * step
            for ot, arr in (("CE", calls), ("PE", puts)):
                tok = str(abs(hash((underlying, k, ot, exp))) % 900000 + 10000)
                self.tokens[tok] = (underlying, k, ot, exp)
                arr.append({"instrument": {"neoSymbol": f"{seg}|{tok}", "symbol": f"{underlying}{exp}{int(k)}{ot}",
                                           "optionType": ot, "strikePrice": str(k)},
                            "quote": {"ltp": str(self._price(underlying, k, ot, exp)), "prevClose": "0"},
                            "openInterest": {"current": (abs(hash((k, ot))) % 9 + 1) * 100000 * (2 if (ot == "CE") == (k > atm) else 1), "change": (abs(hash((k, ot, 1))) % 7 - 2) * 15000}})
        return {"data": {"common_data": {"mktLot": str(lot), "expiryDt": exp}, "call": calls, "put": puts}}

    def quotes(self, instrument_tokens, quote_type="all"):
        self._walk()
        out = []
        for t in instrument_tokens:
            tok, seg = t["instrument_token"], t["exchange_segment"]
            idx = [u for u, b in BASE.items() if b[4] == tok]
            if tok == "India VIX":
                VIX[0] = max(9.0, VIX[0] + random.uniform(-0.03, 0.03))
                out.append({"exchange": seg, "exchange_token": tok, "ltp": f"{VIX[0]:.2f}", "ohlc": {"close": "13.92"}})
                continue
            if idx:
                u = idx[0]
                out.append({"exchange": seg, "exchange_token": tok, "ltp": f"{self.spot[u]:.2f}",
                            "ohlc": {"close": f"{BASE[u][0]:.2f}"}})
            elif tok in self.tokens:
                p = self._price(*self.tokens[tok])
                out.append({"exchange": seg, "exchange_token": tok, "ltp": f"{p:.2f}",
                            "depth": {"buy": [{"price": f"{max(0.05, p - 0.1):.2f}"}],
                                      "sell": [{"price": f"{p + 0.1:.2f}"}]}})
        return out

    def historical_data(self, neosymbol, interval, from_date, to_date):
        tok = neosymbol.split("|")[-1]
        base = 13.9 if tok == "India VIX" else next((b[0] for b in BASE.values() if b[4] == tok), None)
        if base is None:
            return {"data": {"candles": []}}
        rows, px = [], base
        for i in range(375):
            px *= 1 + random.gauss(0, 0.0006)
            h, m = divmod(9 * 60 + 15 + i, 60)
            rows.append([f"{from_date}T{h:02d}:{m:02d}:00", px, px, px, px])
        return {"data": {"candles": rows}}
