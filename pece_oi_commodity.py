"""MCX commodity (default CRUDEOIL) version of the PE-CE OI engine. Signals only, no orders.

Upstox has no option chain for MCX, so the chain totals are built here from the
MCX instrument master plus full quotes (oi, previous_oi) for every strike.
Signal and exit rules are reused from pece_oi_live.py.
"""
import gzip
import json
import os
import time
from datetime import datetime

import requests

import pece_oi_live as core

COMMODITY = (os.getenv("COMMODITY") or "CRUDEOIL").strip().upper()
OPTION_EXPIRY = os.getenv("OPTION_EXPIRY") or "current"   # "current", "next" or YYYY-MM-DD
MASTER_URL = "https://assets.upstox.com/market-quote/instruments/exchange/MCX.json.gz"

# Session (IST)
core.ENTRY_START, core.LAST_ENTRY = "09:15", "22:45"
core.FORCE_EXIT, core.REGULAR_CLOSE = "23:15", "23:30"

# Starting values, NOT backtested. Stops are a % of the future's price.
SL_BUFFER_PCT, MIN_SL_PCT, MAX_SL_PCT = 0.03, 0.15, 0.45
MIN_PECE_FRAC = 0.0002   # ignore 1-min PE-CE moves below this share of total option OI

# Rupees per 1.0 price move for one main-contract lot.
MULTIPLIER = {"CRUDEOIL": 100, "NATURALGAS": 1250, "GOLD": 100, "SILVER": 30, "COPPER": 2500}


def expiry_date(item):
    return datetime.fromtimestamp(item["expiry"] / 1000, core.IST).strftime("%Y-%m-%d")


def select_contracts(master, today):
    """Return (option_expiry, option rows, future row) for COMMODITY."""
    mine = [
        x for x in master
        if str(x.get("underlying_symbol") or x.get("asset_symbol") or x.get("name") or "")
        .upper().replace(" ", "") == COMMODITY and x.get("expiry")
    ]
    opts = [x for x in mine if x.get("instrument_type") in ("CE", "PE") and expiry_date(x) >= today]
    expiries = sorted({expiry_date(x) for x in opts})
    if not expiries:
        raise RuntimeError(f"No active {COMMODITY} options in the MCX master.")
    if OPTION_EXPIRY == "current":
        expiry = expiries[0]
    elif OPTION_EXPIRY == "next":
        expiry = expiries[min(1, len(expiries) - 1)]
    else:
        expiry = OPTION_EXPIRY
    opts = [x for x in opts if expiry_date(x) == expiry]
    futs = sorted(
        (x for x in mine if x.get("instrument_type") == "FUT" and expiry_date(x) >= expiry),
        key=expiry_date,
    )
    if not opts or not futs:
        raise RuntimeError(f"No options or underlying future for expiry {expiry}.")
    return expiry, opts, futs[0]


def fetch_chain(client, opts):
    """Sum current and previous-session OI over all strikes."""
    side = {x["instrument_key"]: x["instrument_type"] for x in opts}
    keys = list(side)
    oi = {"CE": 0.0, "PE": 0.0}
    prev = {"CE": 0.0, "PE": 0.0}
    seen = 0
    for i in range(0, len(keys), 500):
        data = client._get(
            "/v3/market-quote/quotes", {"instrument_key": ",".join(keys[i : i + 500])}
        ).get("data") or {}
        for q in data.values():
            kind = side.get(q.get("instrument_token"))
            if kind:
                oi[kind] += float(q.get("oi") or 0)
                prev[kind] += float(q.get("previous_oi") or 0)
                seen += 1
    # A partial or empty reply would look like a huge OI move, so reject it.
    if seen < 0.9 * len(keys):
        raise RuntimeError(f"Only {seen}/{len(keys)} strikes returned.")
    if prev["CE"] <= 0 or prev["PE"] <= 0:
        raise RuntimeError("previous_oi is empty; cannot compute day OI change.")
    put_day = oi["PE"] - prev["PE"]
    call_day = oi["CE"] - prev["CE"]
    return {
        "put_day": put_day,
        "call_day": call_day,
        "pece_day": put_day - call_day,
        "pcr": round(oi["PE"] / oi["CE"], 2) if oi["CE"] else 0.0,
        "prev_total": prev["PE"] + prev["CE"],
    }


def set_scale(first_price, prev_total_oi):
    """Fix stop sizes and the OI noise floor. Uses values that survive a restart."""
    core.SL_BUFFER_PTS = first_price * SL_BUFFER_PCT / 100
    core.MIN_SL_PTS = first_price * MIN_SL_PCT / 100
    core.MAX_SL_PTS = first_price * MAX_SL_PCT / 100
    core.MIN_PECE_BAR_ABS = prev_total_oi * MIN_PECE_FRAC


# MCX option OI is far smaller than NIFTY's, so show plain numbers.
core.fmt_oi = lambda v: f"{v:+,.0f}"


def main():
    token = core.load_token()
    if not token:
        print("ERROR: Set UPSTOX_TOKEN or put the token in upstox_token.txt.")
        return
    client = core.UpstoxClient(token)
    today = datetime.now(core.IST).strftime("%Y-%m-%d")

    try:
        r = requests.get(MASTER_URL, timeout=30)
        r.raise_for_status()
        expiry, opts, fut = select_contracts(json.loads(gzip.decompress(r.content)), today)
    except Exception as e:
        print(f"ERROR: Could not load {COMMODITY} contracts: {e}")
        raise SystemExit(1)

    core.LOT_SIZE = MULTIPLIER.get(COMMODITY) or int(float(fut.get("lot_size") or 1))
    path = os.path.join(core.get_script_dir(), f"live_pe_ce_{COMMODITY.lower()}_{today}.csv")
    rows = core.load_csv_rows(path)
    print("=" * 42)
    print(f"UPSTOX MCX PE-CE | {COMMODITY} | {today} IST")
    print(f"Opt Exp : {expiry} ({len(opts)} contracts)")
    print(f"Future  : {fut.get('trading_symbol')} | lot {core.LOT_SIZE}")
    print(f"CSV     : {os.path.basename(path)} | resumed {len(rows)} rows")
    print("=" * 42)

    baseline = None
    try:
        while True:
            now = datetime.now(core.IST)
            hhmm = now.strftime("%H:%M")
            if hhmm < "09:00":
                time.sleep(30)
                continue
            if hhmm > core.REGULAR_CLOSE:
                break
            try:
                oc = fetch_chain(client, opts)
                ltp, fut_oi = client.fetch_future_quote(fut["instrument_key"])
                if ltp <= 0:
                    raise RuntimeError("Future price is zero.")
                baseline = fut_oi if baseline is None else baseline
                same = bool(rows) and rows[-1]["Time"] == hhmm
                earlier = rows[:-1] if same else rows
                p = earlier[-1] if earlier else None
                put_1m = oc["put_day"] - p["Put OI Change (Day)"] if p else 0.0
                call_1m = oc["call_day"] - p["Call OI Change (Day)"] if p else 0.0
                pece_1m = oc["pece_day"] - p["PE-CE OI Change (Day)"] if p else 0.0
                rows = earlier + [{
                    "Time": hhmm,
                    "Put OI Change (Day)": oc["put_day"], "Put OI Change": put_1m,
                    "Call OI Change (Day)": oc["call_day"], "Call OI Change": call_1m,
                    "PE-CE OI Change (Day)": oc["pece_day"], "PE-CE OI Change": pece_1m,
                    "PE-CE Bar Change (Day)": oc["pece_day"], "PE-CE Bar Change": pece_1m,
                    "PCR Total": oc["pcr"], "Future LTP": ltp,
                    "Future OI Change (Day)": fut_oi - baseline,
                }]
                core.save_csv_rows(path, rows)
                set_scale(rows[0]["Future LTP"], oc["prev_total"])
                core.print_status(rows, *core.evaluate_session(rows), None, [])
            except Exception as e:
                print(f"[{hhmm}] ERROR: {e}")
                if "401" in str(e):
                    break
            time.sleep(max(5, 60 - datetime.now(core.IST).second))
    except KeyboardInterrupt:
        print("\nStopped by user.")

    if rows:
        trades, _ = core.evaluate_session(rows)
        print("\n" + "=" * 42)
        print(f"Saved {len(rows)} rows -> {path}")
        for t in trades:
            print(f"  {t['dir']} {t['entry_time']}->{t['exit_time']} ({t['reason']}): {t['pts']:+.1f} pts")
        total = sum(t["pts"] for t in trades)
        print(f"Total Gross: {total:+.1f} pts (INR {total * core.LOT_SIZE:+,.0f} per lot)")
        print("=" * 42)


if __name__ == "__main__":
    main()
