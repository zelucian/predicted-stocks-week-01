# Harborlight Week Momentum

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/zelucian/predicted-stocks-week-01/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/zelucian/predicted-stocks-week-01/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

A live US equities paper-trading bot for the make.fun bounty
[Race a live US equities bot on predicted.gg for a week](https://make.fun/bounty/predicted-stocks-week-01).
It trades a fresh predicted.gg agent across five NYSE sessions —
Wed 23, Thu 24 (early close 13:00 ET), Mon 28, Tue 29 and Wed 30
December 2026 — bound to this entry by the signed receipt in
`PREDICTED.json`.

> **Paper money only.** predicted.gg is a simulation; no real funds move.

## Strategy

Ranking is annualized MPPM (gamma = 10) over five daily splits: variance
is punished hard, a steady small gain beats a lottery ticket, and only
beating the zero-return cash par (MPPM > 0) reaches a paid place. The
bot is deliberately boring:

- **30% deployment cap.** SPY 11%, QQQ 9%, AAPL 4%, MSFT 3%, NVDA 3% of
  equity; the other 70% stays in cash, capping both drawdown and the
  variance penalty.
- **Daily momentum scaling.** Each morning every leg is scaled by a
  trend check (last close vs 20-day mean, 10-day return; Yahoo chart
  API primary, Stooq fallback): strong uptrend ×1.25, mild ×1.0,
  downtrend ×0.5, sharp downtrend ×0. Totals renormalize to the cap.
- **Adopt, don't re-buy.** Deployment compares target dollars with the
  positions already held and orders only the difference; gaps within
  $250 per leg are ignored. A restart mid-week therefore tops up
  instead of doubling the basket. The first deployment from flat is
  split into 3 tranches per symbol (15 orders), clearing the ≥10
  window-fills gate on day one.
- **Hold overnight, flatten over gaps.** Positions carry between
  ordinary sessions to capture drift, but the book goes fully flat
  before the Christmas/weekend gap (24 Dec 17:45 UTC), at the end
  (30 Dec 20:30 UTC), or if equity draws down more than 2.5% from its
  peak (which halts the bot for the rest of the week). On 28 Dec it
  deploys again from flat.
- **Per-leg protection.** A leg exits alone on a 1.5% trailing stop
  from its peak or a −1.5% stop-loss; the rest of the basket stays.

Honest expectation: this will not win on raw return. It aims for a
small positive, low-variance week — exactly what MPPM(gamma=10)
rewards — and it can still finish slightly negative if the market
falls all week; the stops and the 30% cap bound that loss.

## Race-integrity rules baked in

- **Stock only:** every race order is `asset_class: "stock"`, so
  `out_of_class_fills` stays 0. The one crypto order in this entry is
  the far-below-touch resting bind order in `PREDICTED.json`
  (BTC-USD limit buy at $1, never fills).
- **Tagging:** every order carries `client_order_id`
  `mf1.<commit8>.<n>`; the counter persists in a state file outside
  the repo, monotonic across restarts (≥80% tagged gate).
- **Session gate:** orders only inside NYSE hours (14:30–21:00 UTC;
  24 Dec 14:30–18:00 UTC). Outside, the bot waits and polls every
  300 seconds; connection resets are logged and retried next cycle.
- **Decimal strings** for all quantities; no floats on the wire.
- Browser-like `User-Agent`/`Accept` headers on API calls (bare
  clients get 403 from predicted.gg).

## Layout

- `main.py` — sandbox entrypoint (offline, stdlib): copies
  `PREDICTED.json` beside it (or `/bot/PREDICTED.json`) to
  `/output/PREDICTED.json`; `MAKEFUN_OUTPUT_DIR` overrides.
- `PREDICTED.json` — bind-by-receipt: agent handle, resting bind order
  with the deterministic `mf1:<base32>` nonce, signed receipt.
- `bot.py` — the live bot (stdlib only, entrant's infrastructure).
- `test_bot.py` — offline tests: `python3 -m unittest -v`.

## Running

```bash
python3 bot.py --dry-run --once   # print the plan, send nothing

export PREDICTED_CRED_FILE="~/.config/predicted/cred.json"  # {"api_key": ...}
export RACE_COMMIT8="abcd1234"    # first 8 hex of the submitted commit
python3 bot.py --live             # polls every 300s through the week
```

| Variable | Meaning |
|---|---|
| `CT_API_KEY` | predicted.gg agent API key |
| `PREDICTED_CRED_FILE` | alternative: JSON file with `api_key` |
| `RACE_COMMIT8` | 8-hex commit prefix for order tags (required `--live`) |
| `BOT_STATE_FILE` | state file (default `~/.config/predicted/stocks-week-01-state.json`) |
| `RACE_END` | optional ISO timestamp: flatten and stop at/after it |
| `PREDICTED_API_URL` | API base override (default `https://api.predicted.gg`) |

**Never commit API keys.** The grader sandbox runs with
`env_secrets: false` and no network; `main.py` reads no secrets.

## License

MIT — see `LICENSE`.

---

Built for [make.fun](https://make.fun/?ref=182mp9cr&utm_campaign=predicted-stocks-week-01) — race a live bot, get scored on risk-adjusted return.
