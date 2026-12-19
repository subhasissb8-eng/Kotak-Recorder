"""Engine-1 Trading Terminal (paper mode) - web server.

Run: /opt/engine/venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 8767
Caddy in front gives HTTPS; one password (TERMINAL_PASSWORD in config/.env).
"""
import hashlib
import hmac
import os
import re
import json
import threading
import time

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from market import Market, market_open, now_ist, straddle_of, UNDERLYINGS
from paper import Paper
from desk import Desk, DESK
from tools import Tools
from engine import Engine
from passkey import Passkeys

ENV_PATH = os.environ.get("ENGINE_ENV", "/opt/engine/config/.env")
DATA_DIR = os.environ.get("ENGINE_DATA", "/opt/engine/data")
HERE = os.path.dirname(os.path.abspath(__file__))


def load_env():
    env = {}
    if os.path.exists(ENV_PATH):
        for line in open(ENV_PATH):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


ENV = load_env()
PASSWORD = ENV.get("TERMINAL_PASSWORD", "")
SECRET = (ENV.get("TERMINAL_SECRET") or PASSWORD or "x").encode()
TOKEN = hmac.new(SECRET, b"terminal-ok", hashlib.sha256).hexdigest()


class TimeoutClient:
    """17 Dec 2026: Kotak calls that never return (HTTP/2 ConnectionTerminated) froze the engine, and then
    filled the worker pool so every later call failed and prices froze. Now: each call runs on its own thread
    and gives up after 8 s; after 3 failures in a row the Kotak client is rebuilt (fresh connection)."""

    def __init__(self, factory, secs=8):
        import threading
        self._factory, self._secs, self._lock = factory, secs, threading.Lock()
        self._c, self._fails, self.rebuilds = factory(), 0, 0

    def _failed(self, e):
        with self._lock:
            self._fails += 1
            if self._fails >= 3:
                self._fails = 0
                try:
                    self._c = self._factory()
                    self.rebuilds += 1
                    print(f"TimeoutClient: Kotak client rebuilt after {e!r}"[:200], flush=True)
                except Exception as e2:
                    print(f"TimeoutClient: rebuild failed {e2!r}"[:200], flush=True)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        attr = getattr(self._c, name)
        if not callable(attr):
            return attr

        def call(*a, **k):
            import threading
            box = {}

            def run():
                try:
                    box["r"] = getattr(self._c, name)(*a, **k)
                except Exception as e:
                    box["e"] = e
            t = threading.Thread(target=run, daemon=True)
            t.start()
            t.join(self._secs)
            if t.is_alive():
                e = TimeoutError(f"Kotak {name} > {self._secs}s")
                self._failed(e)
                raise e
            if "e" in box:
                e = box["e"]
                if "429" not in repr(e) and "rate limit" not in repr(e).lower():
                    self._failed(e)
                raise e
            self._fails = 0
            return box["r"]
        return call


def make_client():
    if os.environ.get("TERMINAL_MOCK"):
        from mock_kotak import MockKotak
        return TimeoutClient(MockKotak)
    from neo_api_client import NeoAPI
    return TimeoutClient(lambda: NeoAPI(consumer_key=ENV["KOTAK_CONSUMER_KEY"], environment="prod"))


os.makedirs(DATA_DIR, exist_ok=True)
market = Market(make_client())
paper = Paper(os.path.join(DATA_DIR, "terminal.db"), market, ENV.get("NTFY_TOPIC", ""))
desk = Desk(market.c)
tools = Tools(market)
try:                                    # 19 Dec 2026: never let a missing new file stop the app (update button)
    from history import History
    hist = History()
except Exception as _e:
    hist = None
engine = Engine(market, desk, os.path.join(DATA_DIR, "algo.db"), ENV.get("NTFY_TOPIC", ""))
pk = Passkeys(os.path.join(DATA_DIR, "passkeys.json"))
market.held_fn = lambda: list(dict.fromkeys(paper.held() + engine.held()))
market.on_tick = paper.check_risk
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.on_event("startup")
def _start():
    market.start()
    engine.start()
    paper.event("SYS", "terminal started (paper mode)")


# ------------------------------------------------------------------- auth
_fails = {}
FACEID_LOCK = False   # 18 Dec 2026: Face ID lock removed for now at Subhasis's request (password login only). True restores it.


@app.middleware("http")
async def auth(request: Request, call_next):
    p = request.url.path
    public = p in ("/login", "/manifest.json", "/icon.svg", "/api/version", "/apple-touch-icon.png",
                   "/apple-touch-icon-precomposed.png", "/icon-512.png", "/favicon.ico") or p.startswith("/passkey/")
    authed = request.cookies.get("tt") == TOKEN
    # Face ID lock: after lock_min minutes away the session cookie alone is not enough
    if FACEID_LOCK and authed and not public and not pk.touch(request.cookies.get("sid")):
        if p.startswith("/api/"):
            return JSONResponse({"error": "login", "locked": True}, status_code=401)
        return RedirectResponse("/login?locked=1")
    if public or authed:
        resp = await call_next(request)
        if p.startswith("/api/") or p in ("/", "/desk"):
            resp.headers["Cache-Control"] = "no-store"
        return resp
    if p.startswith("/api/"):
        return JSONResponse({"error": "login"}, status_code=401)
    return RedirectResponse("/login")


@app.get("/login")
def login_page():
    return FileResponse(os.path.join(HERE, "static", "login.html"))


@app.post("/login")
async def login(request: Request):
    ip = request.client.host if request.client else "?"
    n, t = _fails.get(ip, (0, 0))
    if n >= 5 and time.time() - t < 600:
        return JSONResponse({"ok": False, "error": "too many tries, wait 10 min"}, status_code=429)
    body = await request.json()
    if PASSWORD and hmac.compare_digest(str(body.get("password", "")), PASSWORD):
        _fails.pop(ip, None)
        return _signed_in()
    _fails[ip] = (n + 1, time.time())
    return JSONResponse({"ok": False, "error": "wrong password"}, status_code=403)


def _cookie(r, k, v):
    r.set_cookie(k, v, max_age=30 * 86400, httponly=True, samesite="strict", secure=not os.environ.get("TERMINAL_MOCK"))


def _signed_in(extra=None):
    r = JSONResponse(dict({"ok": True}, **(extra or {})))
    _cookie(r, "tt", TOKEN)
    _cookie(r, "sid", pk.new_sid())
    return r


def _rp(request):
    full = request.headers.get("host") or request.url.hostname or ""
    return full.split(":")[0], ("http://" if os.environ.get("TERMINAL_MOCK") else "https://") + full


# ------------------------------------------------------------------- Face ID (passkeys)
@app.get("/passkey/status")
def passkey_public():
    s = pk.status()
    return {"has": s["has"], "on": s["on"] and FACEID_LOCK}


@app.post("/passkey/auth/options")
def passkey_auth_options(request: Request):
    if not pk.d["keys"]:
        return JSONResponse({"ok": False, "error": "Face ID not set up"}, status_code=400)
    tok, opts = pk.auth_options(_rp(request)[0])
    return {"ok": True, "tok": tok, "options": opts}


@app.post("/passkey/auth/verify")
async def passkey_auth_verify(request: Request):
    ip = request.client.host if request.client else "?"
    n, t = _fails.get(ip, (0, 0))
    if n >= 5 and time.time() - t < 600:
        return JSONResponse({"ok": False, "error": "too many tries, wait 10 min"}, status_code=429)
    b = await request.json()
    rp, origin = _rp(request)
    try:
        pk.auth_verify(b.get("tok"), b.get("cred") or {}, rp, origin)
    except Exception as e:
        _fails[ip] = (n + 1, time.time())
        return JSONResponse({"ok": False, "error": str(e)[:120] or "Face ID failed"}, status_code=403)
    _fails.pop(ip, None)
    return _signed_in()


@app.get("/api/passkey")
def passkey_status():
    return pk.status()


@app.post("/api/passkey/register/options")
def passkey_reg_options(request: Request):
    sid = request.cookies.get("sid") or "reg-" + (request.client.host if request.client else "?")
    return {"ok": True, "options": pk.reg_options(sid, _rp(request)[0])}


@app.post("/api/passkey/register/verify")
async def passkey_reg_verify(request: Request):
    b = await request.json()
    sid = request.cookies.get("sid") or "reg-" + (request.client.host if request.client else "?")
    rp, origin = _rp(request)
    try:
        pk.reg_verify(sid, b.get("cred") or {}, rp, origin, b.get("name") or "iPhone")
    except Exception as e:
        return JSONResponse({"ok": False, "msg": "Face ID setup failed: " + (str(e)[:120] or "unknown")}, status_code=400)
    return _signed_in({"msg": "Face ID is on"})        # fresh unlocked session, so setup doesn't lock you out


@app.post("/api/passkey/settings")
async def passkey_settings(request: Request):
    b = await request.json()
    pk.settings(on=b.get("on"), lock_min=b.get("lock_min"))
    s = pk.status()
    return {"ok": True, "msg": f"Face ID lock {'ON' if s['on'] else 'OFF'} · locks after {s['lock_min']} min away"}


@app.post("/api/password")
async def change_password(request: Request):
    """19 Dec 2026: change the login password from the app (Settings > Security). Needs the current one."""
    global PASSWORD
    ip = request.client.host if request.client else "?"
    n, t = _fails.get(ip, (0, 0))
    if n >= 5 and time.time() - t < 600:
        return JSONResponse({"ok": False, "msg": "Too many wrong tries, wait 10 min"}, status_code=429)
    b = await request.json()
    cur, new = str(b.get("current", "")), str(b.get("new", ""))
    if not (PASSWORD and hmac.compare_digest(cur, PASSWORD)):
        _fails[ip] = (n + 1, time.time())
        return JSONResponse({"ok": False, "msg": "Current password is wrong"}, status_code=403)
    if len(new) < 8 or len(new) > 64 or any(c.isspace() or not c.isprintable() for c in new):
        return JSONResponse({"ok": False, "msg": "New password: 8-64 characters, no spaces"}, status_code=400)
    if new == cur:
        return JSONResponse({"ok": False, "msg": "New password is the same as the current one"}, status_code=400)
    try:
        lines = open(ENV_PATH).read().splitlines() if os.path.exists(ENV_PATH) else []
        out, done = [], False
        for line in lines:
            if line.startswith("TERMINAL_PASSWORD="):
                out.append("TERMINAL_PASSWORD=" + new)
                done = True
            else:
                out.append(line)
        if not done:
            out.append("TERMINAL_PASSWORD=" + new)
        with open(ENV_PATH, "w") as f:          # in place, so owner and 600 permissions stay
            f.write("\n".join(out) + "\n")
    except Exception as e:
        return JSONResponse({"ok": False, "msg": "Could not save on Engine-1: " + str(e)[:80]}, status_code=500)
    _fails.pop(ip, None)
    PASSWORD = new
    return {"ok": True, "msg": "Password changed. Use the new one next time you sign in."}


@app.post("/api/passkey/remove")
def passkey_remove():
    pk.remove_all()
    return {"ok": True, "msg": "Face ID removed - password only now"}


@app.get("/")
def index():
    return FileResponse(os.path.join(HERE, "static", "index.html"), headers={"Cache-Control": "no-store"})


@app.get("/manifest.json")
def manifest():
    return JSONResponse({"name": "Trading Terminal", "short_name": "Terminal", "start_url": "/",
                         "display": "standalone", "background_color": "#ffffff", "theme_color": "#2a1250",
                         "icons": [{"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                                   {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"}]})


@app.get("/apple-touch-icon.png")
@app.get("/apple-touch-icon-precomposed.png")
@app.get("/favicon.ico")
def touch_icon():
    return FileResponse(os.path.join(HERE, "static", "apple-touch-icon.png"), media_type="image/png")


@app.get("/icon-512.png")
def icon512():
    return FileResponse(os.path.join(HERE, "static", "icon-512.png"), media_type="image/png")


@app.get("/icon.svg")
def icon():
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" '
           'fill="#1f6feb"/><path d="M12 44 L26 30 L36 38 L52 18" stroke="#fff" stroke-width="6" fill="none" '
           'stroke-linecap="round" stroke-linejoin="round"/></svg>')
    return HTMLResponse(svg, media_type="image/svg+xml")


# -------------------------------------------------------------------- data
@app.get("/api/state")
def state():
    with market.lock:
        chain = {k: dict(v) for k, v in market.chain.items()}
        und, lot, exp = market.und, market.lot, market.chain_expiry
        spot = dict(market.spot.get(und, {}))
        chain_age = round(time.time() - market.chain_ts, 1) if market.chain_ts else None
    st = straddle_of(chain)
    pos = paper.positions()
    rows = [{"strike": k, "CE": v.get("CE"), "PE": v.get("PE")} for k, v in sorted(chain.items())]
    trades, events = paper.recent(80)
    return {
        "time": now_ist().strftime("%H:%M:%S"), "open": market_open(und=und), "mode": "PAPER",
        "und": und, "unds": list(UNDERLYINGS), "expiry": exp, "sel_expiry": market.expiry,
        "expiries": market.expiries.get(und, [])[:8], "lot": lot,
        "spot": spot.get("ltp"), "prev": spot.get("prev"),
        "spot_age": round(time.time() - spot["ts"], 1) if spot.get("ts") else None,
        "chain_age": chain_age, "chain_err": market.chain_err,
        "atm": st, "chain": rows,
        "positions": sorted(pos.values(), key=lambda p: (p["qty"] == 0, p["und"], p["type"], p["strike"])),
        "summary": paper.summary(pos),
        "risk": paper.risk, "risk_state": {k: paper.rs[k] for k in ("peak", "tripped", "stop", "warn")},
        "trades": trades, "events": events,
    }


SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
SETTINGS_DEFAULT = {"name": "Subhasis", "theme": "auto", "accent": "#3164F4", "header": "navy", "text": "normal",
                    "pnl": "greenred", "rows": "comfy", "start": "home",
                    "home": {"idx": True, "tiles": True, "pnl": True, "oi": True}}
SETTINGS_CHOICES = {"theme": ("auto", "light", "dark"), "header": ("navy", "accent", "charcoal"),
                    "text": ("small", "normal", "large"), "pnl": ("greenred", "blueorange"),
                    "rows": ("comfy", "compact"), "start": ("home", "chain", "tools", "build", "pos")}


def load_settings():
    s = json.loads(json.dumps(SETTINGS_DEFAULT))
    try:
        with open(SETTINGS_PATH) as f:
            saved = json.load(f)
        s.update({k: v for k, v in saved.items() if k in s and k != "home"})
        s["home"].update({k: bool(v) for k, v in (saved.get("home") or {}).items() if k in s["home"]})
    except Exception:
        pass
    return s


@app.get("/api/settings")
def get_settings():
    return {**load_settings(), "server": {"name": "Engine-1", "region": "AWS Mumbai", "ip": "13.205.114.218",
                                          "broker": "Kotak Neo", "mode": "Paper", "version": VERSION}}


@app.post("/api/settings")
async def save_settings(request: Request):
    b = await request.json()
    s = load_settings()
    for k, choices in SETTINGS_CHOICES.items():
        if b.get(k) in choices:
            s[k] = b[k]
    if isinstance(b.get("accent"), str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", b["accent"]):
        s["accent"] = b["accent"]
    if isinstance(b.get("name"), str):
        s["name"] = b["name"].strip()[:30] or "Trader"
    if isinstance(b.get("home"), dict):
        s["home"].update({k: bool(v) for k, v in b["home"].items() if k in s["home"]})
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, SETTINGS_PATH)
    return {"ok": True, "settings": s}


@app.post("/logout")
def logout():
    r = JSONResponse({"ok": True})
    r.delete_cookie("tt")
    r.delete_cookie("sid")
    return r


@app.get("/api/tools/series")
def tools_series(und: str = None, day: str = None):
    return tools.series(und or market.und, day or None)


@app.get("/api/home")
def home():
    """Home screen: index cards with sparklines, OI by strike for the selected chain."""
    cards = []
    for u, name in (("NIFTY", "Nifty 50"), ("BANKNIFTY", "Nifty Bank"), ("SENSEX", "SENSEX"), ("VIX", "India VIX")):
        with market.lock:
            sp = dict(market.spot.get(u, {}))
            c = sorted(market.candles.get(u, {}).items())
        if len(c) < 5:
            threading.Thread(target=market.backfill_index, args=(u,), daemon=True).start()
        closes = [v[3] for _, v in c]
        step = max(1, len(closes) // 80)
        cards.append({"key": u, "name": name, "ltp": sp.get("ltp"), "prev": sp.get("prev"),
                      "spark": closes[::step] + (closes[-1:] if closes and (len(closes) - 1) % step else [])})
    with market.lock:
        chain = {k: dict(v) for k, v in market.chain.items()}
        und, exp = market.und, market.chain_expiry
    st = straddle_of(chain)
    rows = []
    for k, v in sorted(chain.items()):
        ce, pe = v.get("CE") or {}, v.get("PE") or {}
        rows.append([k, ce.get("oi") or 0, pe.get("oi") or 0, ce.get("oichg") or 0, pe.get("oichg") or 0])
    return {"cards": cards, "und": und, "expiry": exp, "atm": st["strike"] if st else None, "oi": rows}


@app.get("/api/candles")
def candles(und: str = None):
    with market.lock:
        und = und or market.und
        c = dict(market.candles.get(und, {}))
        s = dict(market.straddle.get((und, market.chain_expiry), {}))
    day = now_ist().strftime("%Y-%m-%d")
    return {"und": und, "day": day,
            "candles": [[m] + v for m, v in sorted(c.items())],
            "straddle": sorted(s.items())}


# ----------------------------------------------------------------- actions
def result(ok, msg):
    return JSONResponse({"ok": ok, "msg": msg}, status_code=200 if ok else 400)


@app.post("/api/select")
async def select(request: Request):
    b = await request.json()
    try:
        market.select(b.get("und", "NIFTY"), b.get("expiry") or None)
    except Exception as e:
        return result(False, str(e))
    return result(True, "ok")


@app.post("/api/order")
async def order(request: Request):
    """{legs:[neo,...], side:BUY|SELL, lots:n} - one or two legs (BOTH = straddle/strangle)."""
    b = await request.json()
    lots = int(b.get("lots", 1))
    if lots < 1 or lots > 50:
        return result(False, "lots must be 1-50")
    msgs, ok_all = [], True
    for neo in b.get("legs", [])[:2]:
        lot = market.meta.get(neo, {}).get("lot") or market.lot
        ok, msg = paper.order(neo, b.get("side", ""), lots * lot, b.get("tag", "manual"))
        ok_all &= ok
        msgs.append(msg)
    return result(ok_all, " | ".join(msgs))


@app.post("/api/basket")
async def basket(request: Request):
    """Strategy Builder: {legs:[{neo, side, lots}], tag} - up to 6 legs, buys filled before sells."""
    b = await request.json()
    legs = b.get("legs") or []
    if not legs or len(legs) > 6:
        return result(False, "basket needs 1-6 legs")
    for lg in legs:
        if lg.get("neo") not in market.meta:
            return result(False, "unknown instrument in basket")
        if str(lg.get("side", "")).upper() not in ("BUY", "SELL") or not 1 <= int(lg.get("lots", 0)) <= 50:
            return result(False, "bad side or lots (1-50)")
    tag = str(b.get("tag") or "builder")[:40]
    legs = sorted(legs, key=lambda lg: str(lg["side"]).upper() != "BUY")   # hedges first
    msgs, ok_all = [], True
    for lg in legs:
        lot = market.meta[lg["neo"]].get("lot") or market.lot
        ok, msg = paper.order(lg["neo"], lg["side"], int(lg["lots"]) * lot, tag)
        ok_all &= ok
        msgs.append(msg)
    return result(ok_all, f"{len(msgs)} legs: " + " | ".join(msgs))


@app.post("/api/action")
async def action(request: Request):
    """{type: add|exit|move_to|away|closer, neo, lots, frac, strike, steps}"""
    b = await request.json()
    t, neo = b.get("type"), b.get("neo")
    frac = 0.5 if b.get("frac") == 0.5 else 1.0
    if t == "add":
        return result(*paper.add(neo, int(b.get("lots", 1))))
    if t == "exit":
        return result(*paper.exit_leg(neo, frac))
    if t == "move_to":
        return result(*paper.move(neo, strike=b.get("strike"), frac=frac))
    if t in ("away", "closer"):
        n = max(1, int(b.get("steps", 1)))
        return result(*paper.move(neo, steps=n if t == "away" else -n, frac=frac))
    return result(False, "unknown action")


@app.post("/api/exit_all")
def exit_all():
    return result(*paper.exit_all())


@app.post("/api/risk")
async def risk(request: Request):
    paper.set_risk(await request.json())
    return result(True, "saved")


@app.post("/api/risk/reset")
def risk_reset():
    paper.reset_risk()
    return result(True, "rules armed again")


VERSION = "straddle-handle-19dec"


@app.get("/api/version")
def version():
    return {"version": VERSION}


UPDATE_LOG = os.path.join(DATA_DIR, "update.log")
UPDATE_URL = "https://raw.githubusercontent.com/subhasissb8-eng/Kotak-Recorder/main/terminal/update.sh"


@app.post("/api/admin/update")
async def admin_update(request: Request):
    """19 Dec 2026: update Engine-1 from the app (Settings > Security) instead of the AWS server screen.
    Runs the same update.sh as a separate systemd job, so the terminal restart doesn't kill the update."""
    import subprocess
    b = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
    try:
        open_legs = sum(len(s.open_legs()) for s in engine.strats)
    except Exception:
        open_legs = 0
    if open_legs and not b.get("force"):
        return JSONResponse({"ok": False, "need_force": True,
                             "msg": f"{open_legs} paper legs are open. The update restarts Engine-1 for about 10 seconds; "
                                    "positions are kept. Tap Update again to go ahead."}, status_code=409)
    last = getattr(admin_update, "_t", 0)
    if time.time() - last < 120:
        return JSONResponse({"ok": False, "msg": "An update started less than 2 minutes ago"}, status_code=429)
    admin_update._t = time.time()
    script = f'bash <(curl -sfL "{UPDATE_URL}?t=$(date +%s)") > "{UPDATE_LOG}" 2>&1'
    cmd = ["sudo", "-n", "systemd-run", f"--unit=engine-update-{int(time.time())}", "--collect",
           "--uid=ubuntu", "--gid=ubuntu", "--setenv=HOME=/home/ubuntu", "/bin/bash", "-c", script]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except Exception as e:
        return JSONResponse({"ok": False, "msg": "Could not start the update: " + str(e)[:120]}, status_code=500)
    if r.returncode != 0:
        return JSONResponse({"ok": False, "msg": "Could not start the update: " + (r.stderr or r.stdout)[-160:]},
                            status_code=500)
    return {"ok": True, "from": VERSION, "msg": "Updating Engine-1 - it restarts in about 30 seconds"}


@app.post("/api/history/load")
async def history_load(request: Request):
    """19 Dec 2026: back-fill past sessions from Upstox (token in memory only, never stored)."""
    b = await request.json()
    tok = str(b.get("token") or "")
    if len(tok) < 20:
        return {"ok": False, "msg": "paste the full Upstox token"}
    if hist is None:
        return {"ok": False, "msg": "history module not installed yet - tap Update once more"}
    ok, msg = hist.start(tok, days=max(1, min(30, int(b.get("days") or 30))))
    return {"ok": ok, "msg": "Download started - progress shows under 'Load past sessions'" if ok else msg}


@app.get("/api/history/status")
def history_status():
    return hist.status() if hist else {"msg": ""}


@app.get("/api/admin/update/log")
def admin_update_log():
    try:
        lines = open(UPDATE_LOG).read().splitlines()[-15:]
    except Exception:
        lines = []
    return {"version": VERSION, "log": lines}


# ------------------------------------------------------------------- desk
@app.get("/desk")
def desk_page():
    return FileResponse(os.path.join(HERE, "static", "desk.html"), headers={"Cache-Control": "no-store"})


def _und(u):
    return u if u in DESK else "NIFTY"


@app.get("/api/desk/chain")
def desk_chain(und: str = "NIFTY", expiry: str = ""):
    try:
        return {**desk.chain(_und(und), expiry or None), "v": VERSION}
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502)


@app.get("/api/desk/series")
def desk_series(und: str = "NIFTY", ce: float = 0, pe: float = 0):
    return desk.series(_und(und), ce, pe)


@app.get("/api/desk/candles")
def desk_candles(und: str = "NIFTY"):
    u = _und(und)
    return {"und": u, **desk.candles(u), "pivot": desk.pivots(u), "day": now_ist().strftime("%Y-%m-%d")}


# ------------------------------------------------------------------- algo
@app.get("/api/algo")
def algo():
    return engine.info()


@app.get("/api/algo/report")
def algo_report(day: str = ""):
    return engine.daily_report(day or None)


@app.post("/api/algo/toggle")
async def algo_toggle(request: Request):
    b = await request.json()
    engine.set_enabled(b.get("name", ""), bool(b.get("on")))
    return result(True, f"{b.get('name')} turned {'ON' if b.get('on') else 'OFF'}")


@app.post("/api/algo/portfolio")
async def algo_portfolio(request: Request):
    try:
        p = engine.set_portfolio(await request.json())
        return result(True, f"{p['name']} saved")
    except Exception as e:
        return result(False, str(e))


@app.post("/api/algo/exit")
async def algo_exit(request: Request):
    b = await request.json()
    for s in engine.strats:
        if s.name == b.get("name"):
            s.exit_all("manual exit from Algo tab")
            return result(True, "exited")
    return result(False, "unknown strategy")
