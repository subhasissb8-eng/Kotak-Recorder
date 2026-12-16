"""Engine-1 market data recorder.

Every minute during market hours it saves the option chain of each
underlying (nearest expiry) from Kotak Neo into a SQLite file, so the
paper-trading engine can later replay every recorded day.

Needs only the Kotak consumer key (no order rights, no TOTP).
"""
import json
import os
import sqlite3
import time
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

from neo_api_client import NeoAPI

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = "/opt/engine/data/market.db"
ENV_PATH = "/opt/engine/config/.env"

# (label, exchange segment, underlying, session start, session end)
WATCH = [
    ("NIFTY", "nse_fo", "NIFTY", dtime(9, 14), dtime(15, 31)),
    ("BANKNIFTY", "nse_fo", "BANKNIFTY", dtime(9, 14), dtime(15, 31)),
    ("SENSEX", "bse_fo", "SENSEX", dtime(9, 14), dtime(15, 31)),
    ("GOLDM", "mcx_fo", "GOLDM", dtime(8, 59), dtime(23, 56)),
    ("CRUDEOILM", "mcx_fo", "CRUDEOILM", dtime(8, 59), dtime(23, 56)),
]
STRIKES = 40  # strikes around ATM per chain
WIDE = {"CRUDEOILM": 200}


def load_env(path=ENV_PATH):
    env = {}
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def log(msg):
    print(f"{datetime.now(IST):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def open_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.execute(
        """CREATE TABLE IF NOT EXISTS chain_snap (
               ts TEXT NOT NULL,          -- IST, minute resolution
               label TEXT NOT NULL,
               ok INTEGER NOT NULL,
               payload TEXT NOT NULL,     -- raw JSON from Kotak
               PRIMARY KEY (ts, label))"""
    )
    db.commit()
    return db


def in_session(now, start, end):
    return now.weekday() < 5 and start <= now.time() <= end


def main():
    key = load_env().get("KOTAK_CONSUMER_KEY", "")
    if not key:
        log("KOTAK_CONSUMER_KEY missing in /opt/engine/config/.env - waiting")
        while not load_env().get("KOTAK_CONSUMER_KEY"):
            time.sleep(60)
        key = load_env()["KOTAK_CONSUMER_KEY"]

    client = NeoAPI(consumer_key=key, environment="prod")
    db = open_db()
    log("recorder started")
    last_minute = None
    fails = 0

    while True:
        now = datetime.now(IST)
        minute = now.strftime("%Y-%m-%d %H:%M")
        if minute != last_minute and now.second >= 2:
            last_minute = minute
            for label, exch, und, start, end in WATCH:
                if not in_session(now, start, end):
                    continue
                time.sleep(0.5)          # space out calls: Kotak rate-limits bursts
                try:
                    # Kotak's crude chain is not centred on the live price (16 Dec: 3250-5250 with
                    # crude at ~7000), so take a much wider chain there
                    data = client.option_chain(exchange=exch, underlying=und, count=WIDE.get(label, STRIKES))
                    ok = 0 if (isinstance(data, dict) and data.get("error")) else 1
                except Exception as e:  # network / API hiccup: record and move on
                    data, ok = {"exception": repr(e)}, 0
                fails = 0 if ok else fails + 1
                db.execute(
                    "INSERT OR REPLACE INTO chain_snap VALUES (?,?,?,?)",
                    (minute, label, ok, json.dumps(data, default=str)),
                )
                if not ok:
                    log(f"{label}: error {str(data)[:200]}")
            db.commit()
            if fails and fails % 25 == 0:
                log(f"{fails} failed calls in a row - check consumer key / network")
        time.sleep(1)


if __name__ == "__main__":
    main()
