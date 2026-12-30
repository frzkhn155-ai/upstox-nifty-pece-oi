# Upstox NIFTY PE-CE OI Live Strategy

Polls Upstox option-chain + NIFTY futures, builds a 1-minute PE−CE OI series, and evaluates long/short signals in pure Python (no look-ahead).

## What it does

| Piece | Detail |
|-------|--------|
| Data | Put/Call day OI change, 1m deltas, PCR, NIFTY future LTP + OI |
| Bias | Rising PE−CE → bullish; falling → bearish |
| Entry | Swing breakout + consecutive PE−CE bars + put/call quality window |
| Risk | Swing SL (clamped), partial book at 1.5R → BE, trail, OI reversal exit |
| Session | Entry 09:30–14:45 IST · force exit 15:18 · stop 15:30 |

Does **not** place broker orders — signals and P&L are logged (paper-style accounting with `LOT_SIZE`).

## Token

```bash
export UPSTOX_TOKEN="your_token_here"   # expires daily ~03:30 IST
```

On Android (Pydroid3) you can instead put the token alone in `upstox_token.txt` beside the script.

Never commit a real token. Same secret name as the LuxAlgo multi-TF / commodity repos.

## Run

```bash
pip install -r requirements.txt
export UPSTOX_TOKEN=...
python pece_oi_live.py
```

CSV for the day is written next to the script: `live_pe_ce_YYYY-MM-DD.csv` (resumes after restart).

### Tunables (top of script)

- `OPTION_EXPIRY` — `current_week` / `next_week` / `current_month` / `next_month` / `YYYY-MM-DD`
- `ENABLE_PEAK_ALERTS`, `PEAK_OI_MIN_STEP`, `SHOW_PEAKS_EVERY_POLL` — day peaks for Put OI change, PE-CE and PCR
- `FUTURE_EXPIRY` — `current_month` / `next_month`
- `POLL_INTERVAL_SEC`, `LOT_SIZE`, consecutive-bar / swing lookbacks, SL clamps, max trades/day

## GitHub Actions

Workflow **PE-CE OI Live** (manual): paper-style run during market hours using secret `UPSTOX_TOKEN`. Optional `UPSTOX_PROXY_URL` for geo/IP. Start it around 09:25–09:30 IST: the run stops after 350 minutes, and the forced exit is at 15:18.

## Commodity (MCX)

`pece_oi_commodity.py` runs the same rules on CRUDEOIL (workflow **PE-CE OI Commodity**, or `python pece_oi_commodity.py`).

- Entry 09:15-22:45 IST, force exit 23:15, stop 23:30.
- Upstox has no MCX option chain, so OI is summed from per-strike quotes.
- Stops are a % of price (0.15-0.45%, buffer 0.03%) and are **not backtested**.
- A GitHub run lasts at most about 6 hours: a 09:00 start ends near 15:00, so start a second run for the evening.

## Disclaimer

Experimental software. Options and futures trading involve substantial risk of loss. Use at your own risk.
