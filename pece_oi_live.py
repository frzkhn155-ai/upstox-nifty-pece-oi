import csv
import os
import time
from datetime import datetime, timedelta, timezone

import requests

# =====================================================================
# 1. EDIT YOUR SETTINGS HERE (ONLY CHANGE THESE LINES)
# =====================================================================
# Token is read from the UPSTOX_TOKEN env var, or from a local
# upstox_token.txt beside this script (gitignored). Never paste it here.

OPTION_EXPIRY = os.getenv("OPTION_EXPIRY") or "current_week"    # "current_week", "next_week", "current_month", "next_month", or "YYYY-MM-DD"
FUTURE_EXPIRY = os.getenv("FUTURE_EXPIRY") or "current_month"   # "current_month" or "next_month"
FUTURE_KEY_OVERRIDE = ""          # Optional manual instrument_key (leave "" to auto-find)

POLL_INTERVAL_SEC = 60            # Refresh every 60 seconds
LOT_SIZE = 65                     # Current Nifty 50 lot size

# Peak Alert settings
ENABLE_PEAK_ALERTS = True
PEAK_OI_MIN_STEP = 50_000         # Min step (0.5L) to trigger a new OI peak alert (0 = every tick)
SHOW_PEAKS_EVERY_POLL = True      # Print compact peak summary line each minute

# Strategy rules
ENTRY_START = "09:30"             # Skip noisy 09:15–09:29 open
LAST_ENTRY = "14:45"              # No fresh entries after 14:45
FORCE_EXIT = "15:18"              # Hard intraday square-off
REGULAR_CLOSE = "15:30"           # Stop script after 15:30

CONSEC_BARS = 3                   # Consecutive 1-min PE-CE bars
OI_SUM_WINDOW = 3                 # Rolling window for Put/Call quality check
SWING_ENTRY_LB = 5                # Swing breakout lookback (bars)
SWING_SL_LB = 8                   # Initial & trailing SL lookback (bars)
REV_PRICE_LB = 3                  # Price break lookback for OI reversal exit

MIN_PECE_BAR_ABS = 100_000        # Ignore tiny 1-min PE-CE noise
SL_BUFFER_PTS = 5.0
MIN_SL_PTS = 15.0
MAX_SL_PTS = 45.0
PARTIAL_BOOK_R = 1.5              # Book 50% at 1.5R, move SL to breakeven
MAX_TRADES_PER_DAY = 3
MAX_CONSEC_LOSSES = 2
# =====================================================================

IST = timezone(timedelta(hours=5, minutes=30))
BASE_URL = "https://api.upstox.com"
NIFTY_INDEX_KEY = "NSE_INDEX|Nifty 50"

CSV_COLUMNS = [
    "Time",
    "Put OI Change (Day)",
    "Put OI Change",
    "Call OI Change (Day)",
    "Call OI Change",
    "PE-CE OI Change (Day)",
    "PE-CE OI Change",
    "PE-CE Bar Change (Day)",
    "PE-CE Bar Change",
    "PCR Total",
    "Future LTP",
    "Future OI Change (Day)",
]


def to_hm(hhmm):
    h, m = hhmm.strip().split(":")[:2]
    return int(h), int(m)


def clamp(val, lo, hi):
    return max(lo, min(hi, val))


def fmt_oi(val):
    """Compact Indian OI formatting: Cr if >= 1 Cr, else L."""
    if abs(val) >= 10_000_000:
        return f"{val / 10_000_000:+.2f}Cr"
    return f"{val / 100_000:+.1f}L"


def get_script_dir():
    try:
        return os.path.dirname(os.path.abspath(__file__))
    except NameError:
        return os.getcwd()


# ---------------------------------------------------------------------
# Peak Tracker Helpers (Put OI Chg, PE-CE High/Low, PCR High/Low)
# ---------------------------------------------------------------------
def _make_peak(val, t_str, ltp):
    return {"val": float(val), "time": t_str, "ltp": float(ltp)}


def init_peaks(rows):
    """Rebuild intraday peaks from existing CSV rows (None if empty)."""
    if not rows:
        return None
    r0 = rows[0]
    peaks = {
        "put_high": _make_peak(r0["Put OI Change (Day)"], r0["Time"], r0["Future LTP"]),
        "pece_high": _make_peak(r0["PE-CE OI Change (Day)"], r0["Time"], r0["Future LTP"]),
        "pece_low": _make_peak(r0["PE-CE OI Change (Day)"], r0["Time"], r0["Future LTP"]),
        "pcr_high": _make_peak(r0["PCR Total"], r0["Time"], r0["Future LTP"]),
        "pcr_low": _make_peak(r0["PCR Total"], r0["Time"], r0["Future LTP"]),
    }
    for r in rows[1:]:
        update_and_check_peaks(peaks, r, collect_alerts=False)
    return peaks


def update_and_check_peaks(peaks, row, collect_alerts=True):
    """Compare new row against session peaks, update, and return alert messages."""
    alerts = []
    t = row["Time"]
    ltp = float(row["Future LTP"])
    put_day = float(row["Put OI Change (Day)"])
    pece_day = float(row["PE-CE OI Change (Day)"])
    pcr = float(row["PCR Total"])

    # 1. Peak Put OI Chg (Day)
    prev = peaks["put_high"]["val"]
    if put_day > prev + (PEAK_OI_MIN_STEP if collect_alerts else 0.0):
        peaks["put_high"] = _make_peak(put_day, t, ltp)
        if collect_alerts:
            alerts.append(
                f"NEW PEAK PUT OI CHG (Day): {fmt_oi(put_day)} "
                f"(prev {fmt_oi(prev)}) | Fut {ltp:.1f}"
            )

    # 2. Peak PE-CE High (Bullish Extreme)
    prev = peaks["pece_high"]["val"]
    if pece_day > prev + (PEAK_OI_MIN_STEP if collect_alerts else 0.0):
        peaks["pece_high"] = _make_peak(pece_day, t, ltp)
        if collect_alerts:
            alerts.append(
                f"NEW PEAK PE-CE HIGH: {fmt_oi(pece_day)} "
                f"(prev {fmt_oi(prev)}) | Fut {ltp:.1f}"
            )

    # 3. Peak PE-CE Low (Bearish Extreme)
    prev = peaks["pece_low"]["val"]
    if pece_day < prev - (PEAK_OI_MIN_STEP if collect_alerts else 0.0):
        peaks["pece_low"] = _make_peak(pece_day, t, ltp)
        if collect_alerts:
            alerts.append(
                f"NEW PEAK PE-CE LOW : {fmt_oi(pece_day)} "
                f"(prev {fmt_oi(prev)}) | Fut {ltp:.1f}"
            )

    # 4. Peak PCR High
    prev = peaks["pcr_high"]["val"]
    if pcr > prev:
        peaks["pcr_high"] = _make_peak(pcr, t, ltp)
        if collect_alerts:
            alerts.append(
                f"NEW PEAK PCR HIGH  : {pcr:.2f} "
                f"(prev {prev:.2f}) | Fut {ltp:.1f}"
            )

    # 5. Peak PCR Low
    prev = peaks["pcr_low"]["val"]
    if pcr < prev:
        peaks["pcr_low"] = _make_peak(pcr, t, ltp)
        if collect_alerts:
            alerts.append(
                f"NEW PEAK PCR LOW   : {pcr:.2f} "
                f"(prev {prev:.2f}) | Fut {ltp:.1f}"
            )

    return alerts


def print_peaks_summary(peaks, title="DAY PEAKS"):
    if not peaks:
        return
    ph = peaks["put_high"]
    eh = peaks["pece_high"]
    el = peaks["pece_low"]
    ch = peaks["pcr_high"]
    cl = peaks["pcr_low"]
    print(f"  [{title}]")
    print(f"   Put High : {fmt_oi(ph['val'])} @{ph['time']} (Fut {ph['ltp']:.1f})")
    print(f"   PE-CE Hi : {fmt_oi(eh['val'])} @{eh['time']} (Fut {eh['ltp']:.1f})")
    print(f"   PE-CE Lo : {fmt_oi(el['val'])} @{el['time']} (Fut {el['ltp']:.1f})")
    print(
        f"   PCR Hi/Lo: {ch['val']:.2f}@{ch['time']} / {cl['val']:.2f}@{cl['time']}"
    )


def load_token():
    token = os.getenv("UPSTOX_TOKEN", "").strip()
    if token:
        return token
    path = os.path.join(get_script_dir(), "upstox_token.txt")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


# ---------------------------------------------------------------------
# Upstox API Helpers
# ---------------------------------------------------------------------
class UpstoxClient:
    def __init__(self, token, timeout=12):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json",
                "Authorization": f"Bearer {token.strip()}",
            }
        )
        self.timeout = timeout

    def _get(self, path, params):
        resp = self.session.get(
            f"{BASE_URL}{path}", params=params, timeout=self.timeout
        )
        if resp.status_code == 401:
            raise RuntimeError("401 Unauthorized: Access token expired/invalid.")
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("status") != "success":
            raise RuntimeError(f"API error on {path}: {payload}")
        return payload

    def find_nifty_future(self, expiry="current_month"):
        payload = self._get(
            "/v2/instruments/search",
            {
                "query": "NIFTY",
                "exchanges": "NSE",
                "segments": "FO",
                "instrument_types": "FUT",
                "expiry": expiry,
                "page_number": 1,
                "records": 20,
            },
        )
        items = payload.get("data") or []
        candidates = []
        for item in items:
            sym = str(item.get("trading_symbol", "")).upper()
            und = str(item.get("underlying_symbol", item.get("name", ""))).upper()
            itype = str(item.get("instrument_type", "")).upper()
            if itype != "FUT":
                continue
            if und == "NIFTY" or (
                sym.startswith("NIFTY ")
                and not any(b in sym for b in ("BANK", "FIN", "MID", "NXT"))
            ):
                candidates.append(item)

        if not candidates:
            raise RuntimeError(
                f"NIFTY FUT not found for '{expiry}'. Set FUTURE_KEY_OVERRIDE."
            )
        candidates.sort(key=lambda x: str(x.get("expiry", "")))
        chosen = candidates[0]
        return chosen["instrument_key"], chosen.get(
            "trading_symbol", chosen["instrument_key"]
        )

    def resolve_option_expiry(self, expiry_setting="current_week"):
        """Always resolve exact YYYY-MM-DD expiry (fixes monthly expiry weeks)."""
        if (
            len(expiry_setting) == 10
            and expiry_setting[4] == "-"
            and expiry_setting[7] == "-"
        ):
            return expiry_setting

        payload = self._get(
            "/v2/option/contract",
            {"instrument_key": NIFTY_INDEX_KEY},
        )
        items = payload.get("data") or []
        today = datetime.now(IST).strftime("%Y-%m-%d")
        active = sorted(
            {
                str(x["expiry"])[:10]
                for x in items
                if x.get("expiry") and str(x["expiry"])[:10] >= today
            }
        )
        if not active:
            raise RuntimeError("No active NIFTY option expiries returned by Upstox.")

        if expiry_setting in ("current_week", "current_month"):
            return active[0]
        if expiry_setting == "next_week":
            return active[1] if len(active) >= 2 else active[0]
        if expiry_setting == "next_month":
            cur_ym = active[0][:7]
            later = [e for e in active if e[:7] > cur_ym]
            if later:
                next_ym = later[0][:7]
                next_m_exps = [e for e in later if e[:7] == next_ym]
                return next_m_exps[-1]
            return active[-1]
        return expiry_setting

    def fetch_option_chain_agg(self, expiry_date):
        payload = self._get(
            "/v2/option/chain",
            {"instrument_key": NIFTY_INDEX_KEY, "expiry_date": expiry_date},
        )
        chain = payload.get("data") or []
        if not chain:
            raise RuntimeError(f"Empty option chain for expiry='{expiry_date}'.")

        total_put_oi = 0.0
        total_put_prev = 0.0
        total_call_oi = 0.0
        total_call_prev = 0.0
        resolved_expiry = chain[0].get("expiry", expiry_date)

        for row in chain:
            ce_md = (row.get("call_options") or {}).get("market_data") or {}
            pe_md = (row.get("put_options") or {}).get("market_data") or {}
            total_call_oi += float(ce_md.get("oi") or 0.0)
            total_call_prev += float(ce_md.get("prev_oi") or 0.0)
            total_put_oi += float(pe_md.get("oi") or 0.0)
            total_put_prev += float(pe_md.get("prev_oi") or 0.0)

        put_day = total_put_oi - total_put_prev
        call_day = total_call_oi - total_call_prev
        pece_day = put_day - call_day
        pcr = round(total_put_oi / total_call_oi, 2) if total_call_oi > 0 else 0.0

        return {
            "expiry": resolved_expiry,
            "put_day": put_day,
            "call_day": call_day,
            "pece_day": pece_day,
            "pcr": pcr,
        }

    def fetch_future_quote(self, future_key):
        payload = self._get(
            "/v3/market-quote/quotes", {"instrument_key": future_key}
        )
        data = payload.get("data") or {}
        if not data:
            raise RuntimeError(f"Empty quote for {future_key}")
        q = next(iter(data.values()))
        return float(q.get("last_price") or 0.0), float(q.get("oi") or 0.0)


# ---------------------------------------------------------------------
# CSV Persistence (Pure Python)
# ---------------------------------------------------------------------
def load_csv_rows(path):
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for r in reader:
            t_str = str(r.get("Time", "")).strip()
            if not t_str or t_str.lower() == "prev day":
                continue
            try:
                rows.append(
                    {
                        "Time": t_str,
                        "Put OI Change (Day)": float(r["Put OI Change (Day)"]),
                        "Put OI Change": float(r["Put OI Change"]),
                        "Call OI Change (Day)": float(r["Call OI Change (Day)"]),
                        "Call OI Change": float(r["Call OI Change"]),
                        "PE-CE OI Change (Day)": float(r["PE-CE OI Change (Day)"]),
                        "PE-CE OI Change": float(r["PE-CE OI Change"]),
                        "PE-CE Bar Change (Day)": float(r["PE-CE Bar Change (Day)"]),
                        "PE-CE Bar Change": float(r["PE-CE Bar Change"]),
                        "PCR Total": float(r["PCR Total"]),
                        "Future LTP": float(r["Future LTP"]),
                        "Future OI Change (Day)": float(r["Future OI Change (Day)"]),
                    }
                )
            except (KeyError, ValueError):
                continue
    rows.sort(key=lambda x: to_hm(x["Time"]))
    return rows


def save_csv_rows(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for r in rows:
            writer.writerow(
                {
                    "Time": r["Time"],
                    "Put OI Change (Day)": int(round(r["Put OI Change (Day)"])),
                    "Put OI Change": int(round(r["Put OI Change"])),
                    "Call OI Change (Day)": int(round(r["Call OI Change (Day)"])),
                    "Call OI Change": int(round(r["Call OI Change"])),
                    "PE-CE OI Change (Day)": int(round(r["PE-CE OI Change (Day)"])),
                    "PE-CE OI Change": int(round(r["PE-CE OI Change"])),
                    "PE-CE Bar Change (Day)": int(round(r["PE-CE Bar Change (Day)"])),
                    "PE-CE Bar Change": int(round(r["PE-CE Bar Change"])),
                    "PCR Total": round(r["PCR Total"], 2),
                    "Future LTP": round(r["Future LTP"], 2),
                    "Future OI Change (Day)": int(round(r["Future OI Change (Day)"])),
                }
            )


# ---------------------------------------------------------------------
# Pure-Python Signal & Position Engine (No Look-Ahead)
# ---------------------------------------------------------------------
def evaluate_session(rows):
    entry_start_hm = to_hm(ENTRY_START)
    last_entry_hm = to_hm(LAST_ENTRY)
    force_exit_hm = to_hm(FORCE_EXIT)

    trades = []
    pos = None
    trades_taken = 0
    consec_losses = 0

    for i, r in enumerate(rows):
        t_hm = to_hm(r["Time"])
        ltp = r["Future LTP"]

        has_oi_win = i + 1 >= max(CONSEC_BARS, OI_SUM_WINDOW)
        has_pcr_diff = i >= OI_SUM_WINDOW
        has_entry_lb = i >= SWING_ENTRY_LB
        has_sl_lb = i >= SWING_SL_LB
        has_rev_lb = i >= REV_PRICE_LB

        pece_neg_streak = False
        pece_pos_streak = False
        bear_oi_ok = False
        bull_oi_ok = False
        pcr_diff = 0.0

        if has_oi_win:
            c_slice = rows[i + 1 - CONSEC_BARS : i + 1]
            w_slice = rows[i + 1 - OI_SUM_WINDOW : i + 1]

            pece_neg_streak = all(x["PE-CE OI Change"] < 0 for x in c_slice)
            pece_pos_streak = all(x["PE-CE OI Change"] > 0 for x in c_slice)

            put_sum = sum(x["Put OI Change"] for x in w_slice)
            call_sum = sum(x["Call OI Change"] for x in w_slice)
            pece_sum = sum(x["PE-CE OI Change"] for x in w_slice)

            bear_oi_ok = (
                call_sum > 0
                and put_sum <= 0
                and pece_sum <= -MIN_PECE_BAR_ABS * OI_SUM_WINDOW
            )
            bull_oi_ok = (
                put_sum > 0
                and call_sum <= 0
                and pece_sum >= MIN_PECE_BAR_ABS * OI_SUM_WINDOW
            )

        if has_pcr_diff:
            pcr_diff = r["PCR Total"] - rows[i - OI_SUM_WINDOW]["PCR Total"]

        prev_entry_low = (
            min(x["Future LTP"] for x in rows[i - SWING_ENTRY_LB : i])
            if has_entry_lb
            else None
        )
        prev_entry_high = (
            max(x["Future LTP"] for x in rows[i - SWING_ENTRY_LB : i])
            if has_entry_lb
            else None
        )
        prev_sl_high = (
            max(x["Future LTP"] for x in rows[i - SWING_SL_LB : i])
            if has_sl_lb
            else None
        )
        prev_sl_low = (
            min(x["Future LTP"] for x in rows[i - SWING_SL_LB : i])
            if has_sl_lb
            else None
        )
        prev_rev_high = (
            max(x["Future LTP"] for x in rows[i - REV_PRICE_LB : i])
            if has_rev_lb
            else None
        )
        prev_rev_low = (
            min(x["Future LTP"] for x in rows[i - REV_PRICE_LB : i])
            if has_rev_lb
            else None
        )

        short_sig = (
            has_entry_lb
            and has_sl_lb
            and has_pcr_diff
            and r["PE-CE OI Change (Day)"] < 0
            and pece_neg_streak
            and bear_oi_ok
            and pcr_diff <= 0
            and ltp < prev_entry_low
        )
        long_sig = (
            has_entry_lb
            and has_sl_lb
            and has_pcr_diff
            and r["PE-CE OI Change (Day)"] > 0
            and pece_pos_streak
            and bull_oi_ok
            and pcr_diff >= 0
            and ltp > prev_entry_high
        )
        short_rev_exit = (
            has_rev_lb and pece_pos_streak and bull_oi_ok and ltp > prev_rev_high
        )
        long_rev_exit = (
            has_rev_lb and pece_neg_streak and bear_oi_ok and ltp < prev_rev_low
        )

        # ---------------- Manage Open Position ----------------
        if pos is not None:
            d = pos["dir"]
            mult = 1.0 if d == "LONG" else -1.0
            hit_sl = (ltp <= pos["sl"]) if d == "LONG" else (ltp >= pos["sl"])

            if not hit_sl and not pos["partial_done"]:
                hit_t1 = (ltp >= pos["t1"]) if d == "LONG" else (ltp <= pos["t1"])
                if hit_t1:
                    pos["realized_pts"] += (ltp - pos["entry"]) * mult * 0.5
                    pos["remaining"] = 0.5
                    pos["partial_done"] = True
                    pos["sl"] = pos["entry"]

            if pos["partial_done"] and not hit_sl:
                if d == "SHORT" and prev_sl_high is not None:
                    pos["sl"] = min(pos["sl"], prev_sl_high + SL_BUFFER_PTS)
                elif d == "LONG" and prev_sl_low is not None:
                    pos["sl"] = max(pos["sl"], prev_sl_low - SL_BUFFER_PTS)

            reason = None
            if hit_sl:
                reason = "TRAIL_SL" if pos["partial_done"] else "INIT_SL"
            elif t_hm >= force_exit_hm:
                reason = "TIME_EXIT"
            elif d == "SHORT" and short_rev_exit:
                reason = "OI_REV"
            elif d == "LONG" and long_rev_exit:
                reason = "OI_REV"

            if reason is not None:
                total_pts = (
                    pos["realized_pts"] + (ltp - pos["entry"]) * mult * pos["remaining"]
                )
                trades.append(
                    {
                        "dir": d,
                        "entry_time": pos["entry_time"],
                        "entry": pos["entry"],
                        "exit_time": r["Time"],
                        "exit": ltp,
                        "reason": reason,
                        "pts": round(total_pts, 2),
                        "inr": round(total_pts * LOT_SIZE, 0),
                    }
                )
                consec_losses = consec_losses + 1 if total_pts < 0 else 0
                pos = None
                continue

        # ---------------- Look for New Entry ----------------
        if (
            pos is None
            and entry_start_hm <= t_hm <= last_entry_hm
            and trades_taken < MAX_TRADES_PER_DAY
            and consec_losses < MAX_CONSEC_LOSSES
        ):
            if short_sig:
                raw_sl = prev_sl_high + SL_BUFFER_PTS
                risk = clamp(raw_sl - ltp, MIN_SL_PTS, MAX_SL_PTS)
                pos = {
                    "dir": "SHORT",
                    "entry_time": r["Time"],
                    "entry": ltp,
                    "sl": ltp + risk,
                    "t1": ltp - PARTIAL_BOOK_R * risk,
                    "remaining": 1.0,
                    "realized_pts": 0.0,
                    "partial_done": False,
                }
                trades_taken += 1
            elif long_sig:
                raw_sl = prev_sl_low - SL_BUFFER_PTS
                risk = clamp(ltp - raw_sl, MIN_SL_PTS, MAX_SL_PTS)
                pos = {
                    "dir": "LONG",
                    "entry_time": r["Time"],
                    "entry": ltp,
                    "sl": ltp - risk,
                    "t1": ltp + PARTIAL_BOOK_R * risk,
                    "remaining": 1.0,
                    "realized_pts": 0.0,
                    "partial_done": False,
                }
                trades_taken += 1

    return trades, pos


def print_status(rows, trades, pos, peaks, peak_alerts):
    last = rows[-1]
    t = last["Time"]
    print(f"\n[{t} IST] Fut: {last['Future LTP']:.1f} | PCR: {last['PCR Total']:.2f}")
    print(
        f"  Day Put: {fmt_oi(last['Put OI Change (Day)'])} | "
        f"Call: {fmt_oi(last['Call OI Change (Day)'])}"
    )
    print(
        f"  Day PE-CE: {fmt_oi(last['PE-CE OI Change (Day)'])} "
        f"(1m: {fmt_oi(last['PE-CE OI Change'])})"
    )
    print(
        f"  1m Put: {fmt_oi(last['Put OI Change'])} | "
        f"Call: {fmt_oi(last['Call OI Change'])}"
    )

    # Peak Alerts banner (high visibility on phone)
    if ENABLE_PEAK_ALERTS and peak_alerts:
        print("  " + "!" * 38)
        for msg in peak_alerts:
            print(f"  *** {msg}")
        print("  " + "!" * 38)

    if SHOW_PEAKS_EVERY_POLL and peaks:
        print_peaks_summary(peaks, title="PEAKS")

    if len(rows) <= SWING_SL_LB:
        print(f"  [WARMUP] {len(rows)}/{SWING_SL_LB + 1} bars collected")
        return

    if trades and trades[-1]["exit_time"] == t:
        tr = trades[-1]
        print(
            f"  >> EXIT {tr['dir']} ({tr['reason']}) @ {tr['exit']:.1f} | "
            f"{tr['pts']:+.1f} pts (INR {tr['inr']:+,.0f})"
        )

    if pos is not None:
        mult = 1.0 if pos["dir"] == "LONG" else -1.0
        unrl = (last["Future LTP"] - pos["entry"]) * mult
        tag = "NEW ENTRY" if pos["entry_time"] == t else "HOLDING"
        print(
            f"  >> {tag} {pos['dir']} @ {pos['entry']:.1f} | "
            f"SL: {pos['sl']:.1f} | T1: {pos['t1']:.1f}"
        )
        print(f"  >> Unrl: {unrl:+.1f} pts | Partial Done: {pos['partial_done']}")
    else:
        bias = "BEAR" if last["PE-CE OI Change (Day)"] < 0 else "BULL"
        print(f"  [WAIT] Flat | Bias: {bias}")


# ---------------------------------------------------------------------
# Main Run Loop
# ---------------------------------------------------------------------
def main():
    token = load_token()
    if not token:
        print("ERROR: Set UPSTOX_TOKEN or put the token in upstox_token.txt.")
        return

    client = UpstoxClient(token)

    if FUTURE_KEY_OVERRIDE.strip():
        future_key = FUTURE_KEY_OVERRIDE.strip()
        future_sym = future_key
    else:
        try:
            future_key, future_sym = client.find_nifty_future(FUTURE_EXPIRY)
        except RuntimeError:
            # After monthly expiry, "current_month" has no future left.
            if FUTURE_EXPIRY != "current_month":
                raise
            future_key, future_sym = client.find_nifty_future("next_month")

    resolved_opt_expiry = client.resolve_option_expiry(OPTION_EXPIRY)

    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    csv_path = os.path.join(get_script_dir(), f"live_pe_ce_{today_str}.csv")
    rows = load_csv_rows(csv_path)
    peaks = init_peaks(rows)

    print("=" * 42)
    print(f"UPSTOX LIVE PE-CE | {today_str} IST")
    print(f"Opt Exp : {resolved_opt_expiry} ('{OPTION_EXPIRY}')")
    print(f"Future  : {future_sym}")
    print(f"Key     : {future_key}")
    print(f"CSV     : {os.path.basename(csv_path)}")
    print(f"Alerts  : Put Peak | PE-CE Hi/Lo | PCR Hi/Lo")
    if rows:
        print(f"Resumed : {len(rows)} rows")
        print_peaks_summary(peaks, title="RESUMED PEAKS")
    print("=" * 42)

    open_hm = to_hm("09:15")
    close_hm = to_hm(REGULAR_CLOSE)
    fut_oi_baseline = None

    try:
        while True:
            now_ist = datetime.now(IST)
            cur_hm = (now_ist.hour, now_ist.minute)
            hhmm = now_ist.strftime("%H:%M")

            if cur_hm < open_hm:
                print(f"[{hhmm}] Market opens 09:15 IST. Waiting...")
                time.sleep(30)
                continue

            if cur_hm > close_hm:
                print(f"[{hhmm}] Past {REGULAR_CLOSE} IST. Done.")
                break

            try:
                oc = client.fetch_option_chain_agg(resolved_opt_expiry)
                fut_ltp, fut_oi = client.fetch_future_quote(future_key)

                if fut_oi_baseline is None:
                    fut_oi_baseline = fut_oi

                # Pick true previous bar (avoid self-delta if same HH:MM)
                if rows and rows[-1]["Time"] == hhmm:
                    prev = rows[-2] if len(rows) >= 2 else None
                else:
                    prev = rows[-1] if rows else None

                if prev is not None:
                    put_1m = oc["put_day"] - prev["Put OI Change (Day)"]
                    call_1m = oc["call_day"] - prev["Call OI Change (Day)"]
                    pece_1m = oc["pece_day"] - prev["PE-CE OI Change (Day)"]
                else:
                    put_1m = call_1m = pece_1m = 0.0

                new_row = {
                    "Time": hhmm,
                    "Put OI Change (Day)": oc["put_day"],
                    "Put OI Change": put_1m,
                    "Call OI Change (Day)": oc["call_day"],
                    "Call OI Change": call_1m,
                    "PE-CE OI Change (Day)": oc["pece_day"],
                    "PE-CE OI Change": pece_1m,
                    "PE-CE Bar Change (Day)": oc["pece_day"],
                    "PE-CE Bar Change": pece_1m,
                    "PCR Total": oc["pcr"],
                    "Future LTP": fut_ltp,
                    "Future OI Change (Day)": fut_oi - fut_oi_baseline,
                }

                if rows and rows[-1]["Time"] == hhmm:
                    rows[-1] = new_row
                else:
                    rows.append(new_row)

                # Update peaks (silent on very first bar of the day)
                if peaks is None:
                    peaks = init_peaks(rows)
                    peak_alerts = []
                else:
                    peak_alerts = update_and_check_peaks(
                        peaks, new_row, collect_alerts=True
                    )

                save_csv_rows(csv_path, rows)
                trades, pos = evaluate_session(rows)
                print_status(rows, trades, pos, peaks, peak_alerts)

            except RuntimeError as e:
                print(f"[{hhmm}] API ERROR: {e}")
                if "401" in str(e):
                    break
            except Exception as e:
                print(f"[{hhmm}] ERROR: {e}")

            sleep_s = max(
                5, POLL_INTERVAL_SEC - (datetime.now(IST).second % POLL_INTERVAL_SEC)
            )
            time.sleep(sleep_s)

    except KeyboardInterrupt:
        print("\nStopped by user.")

    # End-of-session summary
    if rows:
        trades, _ = evaluate_session(rows)
        print("\n" + "=" * 42)
        print(f"Saved {len(rows)} rows -> {csv_path}")
        print_peaks_summary(peaks, title="FINAL DAY PEAKS")
        if trades:
            total = sum(tr["pts"] for tr in trades)
            for tr in trades:
                print(
                    f"  {tr['dir']} {tr['entry_time']}->{tr['exit_time']} "
                    f"({tr['reason']}): {tr['pts']:+.1f} pts"
                )
            print(f"Total Gross: {total:+.1f} pts (INR {total * LOT_SIZE:+,.0f})")
        else:
            print("No trades triggered today.")
        print("=" * 42)


if __name__ == "__main__":
    main()
