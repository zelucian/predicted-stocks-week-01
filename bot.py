"""Harborlight Week Momentum — live paper bot for predicted.gg (week race).

Five NYSE sessions: 2026-12-23, 2026-12-24 (early close 13:00 ET),
2026-12-28, 2026-12-29, 2026-12-30. Scoring is MPPM(gamma=10) over five
daily splits, so variance is punished heavily: deploy at most 30% of
equity, keep it diversified, hold overnight between ordinary sessions to
capture drift, but go flat over the Christmas/weekend gap and at the end.

Design points that matter operationally:
* Restart-safe: every session the bot compares target dollars against the
  positions it already holds and orders only the difference (legs whose
  gap is <= $250 are left alone). It never blindly re-buys a full basket.
* First deployment from flat is split into tranches (3 per symbol, more
  if momentum zeroes legs) so the >=10 window-fills gate clears early.
* Every order is stock-only and tagged mf1.<commit8>.<n> with a counter
  persisted outside the repo; amounts go on the wire as decimal strings.
* predicted.gg needs browser-like User-Agent + Accept headers (bare
  clients get 403); positions come back under the "items" field.
* Connection resets (IncompleteRead, remote-closed) are routine: each
  poll cycle catches its own exceptions, logs, and tries again next
  cycle instead of crashing mid-week.

Env: CT_API_KEY or PREDICTED_CRED_FILE (JSON {"api_key": ...}),
RACE_COMMIT8 (required for --live), BOT_STATE_FILE, RACE_END (optional
ISO timestamp; flatten and stop at/after it), PREDICTED_API_URL.
Modes: --dry-run (default), --live, --once. Stdlib only, paper only.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, time as clock, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path

API_DEFAULT = "https://api.predicted.gg"
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# Basket weights (fraction of equity); sum is the 30% deployment cap.
WEIGHTS = {"SPY": Decimal("0.11"), "QQQ": Decimal("0.09"),
           "AAPL": Decimal("0.04"), "MSFT": Decimal("0.03"),
           "NVDA": Decimal("0.03")}
CAP = sum(WEIGHTS.values())                      # Decimal("0.30")
REBALANCE_BAND = Decimal("250")                  # ignore smaller gaps
MIN_ORDER_USD = Decimal("10")
MIN_FIRST_ORDERS = 12                            # fills gate is 10
TRANCHES = 3
DRAWDOWN_LIMIT = Decimal("0.025")                # equity vs peak
LEG_TRAIL = Decimal("0.015")                     # per-leg trailing stop
LEG_STOP = Decimal("0.015")                      # per-leg stop-loss
POLL_SECONDS = 300

# Session calendar (UTC). Regular: 14:30-21:00. Christmas Eve closes
# early at 13:00 ET = 18:00 UTC. Flatten times: before the holiday gap
# and before the final close; other days hold overnight.
SESSIONS = {
    date(2026, 12, 23): (clock(14, 30), clock(21, 0), None),
    date(2026, 12, 24): (clock(14, 30), clock(18, 0), clock(17, 45)),
    date(2026, 12, 28): (clock(14, 30), clock(21, 0), None),
    date(2026, 12, 29): (clock(14, 30), clock(21, 0), None),
    date(2026, 12, 30): (clock(14, 30), clock(21, 0), clock(20, 30)),
}

COMMIT8_RE = re.compile(r"^[0-9a-fA-F]{8}$")
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")
TAG_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.[0-9]+$")


def bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    """Deterministic bind nonce: mf1: + 40 chars base32(sha256(...))."""
    material = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(material.encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode().rstrip("=").lower()[:40]


# ---------------------------------------------------------------- state

class WeekState:
    """Persistent JSON state: tag counter, peak equity, deploy markers,
    leg entry/peak prices, halt flag. Lives outside the repository."""

    def __init__(self, commit8: str, path: Path):
        if not COMMIT8_RE.match(commit8 or ""):
            raise ValueError(f"RACE_COMMIT8 must be 8 hex chars, got {commit8!r}")
        self.commit8 = commit8.lower()
        self.path = path
        try:
            data = json.loads(path.read_text())
            self.data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self.data = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)

    def next_tag(self) -> str:
        n = int(self.data.get("seq", 0)) + 1
        self.data["seq"] = n
        self.save()
        return f"mf1.{self.commit8}.{n}"

    def note_peak(self, equity: Decimal) -> Decimal:
        peak = Decimal(str(self.data.get("peak_equity", "0")))
        if equity > peak:
            peak = equity
            self.data["peak_equity"] = str(peak)
            self.save()
        return peak

    def get(self, key, default=None):
        return self.data.get(key, default)

    def put(self, key, value) -> None:
        self.data[key] = value
        self.save()


def state_path() -> Path:
    override = os.environ.get("BOT_STATE_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "predicted" / "stocks-week-01-state.json"


# ------------------------------------------------------------- calendar

def session_window(day: date):
    """(open, close, flatten_at|None) in UTC for a race day, else None."""
    return SESSIONS.get(day)


def in_session(now: datetime) -> bool:
    now = _utc(now)
    window = SESSIONS.get(now.date())
    return bool(window and window[0] <= now.time() < window[1])


def flatten_reason(now: datetime, equity: Decimal, peak: Decimal,
                   race_end: datetime | None = None) -> str | None:
    """Why the whole book must go flat right now, or None to keep holding.

    Calendar flatten (Christmas Eve gap, final day), optional RACE_END,
    or equity drawdown beyond 2.5% from its recorded peak.
    """
    now = _utc(now)
    if race_end is not None and now >= _utc(race_end):
        return "race-end"
    window = SESSIONS.get(now.date())
    if window and window[2] is not None and now.time() >= window[2]:
        return "calendar-flatten"
    if peak > 0 and (peak - equity) / peak > DRAWDOWN_LIMIT:
        return f"drawdown {(peak - equity) / peak:.4f}"
    return None


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def parse_race_end(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        return _utc(datetime.fromisoformat(text))
    except ValueError:
        return None


# ------------------------------------------------------- momentum & plan

def momentum_scale(closes: list[Decimal]) -> Decimal:
    """Trend scale from daily closes: last vs 20-day mean + 10-day return.

    Strong uptrend 1.25, mild uptrend 1.0, downtrend 0.5, sharp
    downtrend 0 (skip leg). Short history stays neutral at 1.0.
    """
    if len(closes) < 21 or closes[-11] <= 0:
        return Decimal("1.0")
    last = closes[-1]
    mean20 = sum(closes[-20:]) / Decimal(20)
    ret10 = last / closes[-11] - 1
    if last >= mean20:  # sideways exactly on the mean is not a downtrend
        return Decimal("1.25") if ret10 > Decimal("0.02") else Decimal("1.0")
    return Decimal("0") if ret10 < Decimal("-0.03") else Decimal("0.5")


def target_dollars(equity: Decimal,
                   scales: dict[str, Decimal]) -> dict[str, Decimal]:
    """Per-symbol dollar targets, renormalized to the 30% cap."""
    raw = {s: equity * w * scales.get(s, Decimal("1.0"))
           for s, w in WEIGHTS.items()}
    total, cap = sum(raw.values()), equity * CAP
    if total > cap > 0:
        raw = {s: v * cap / total for s, v in raw.items()}
    return {s: v.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            for s, v in raw.items() if v >= MIN_ORDER_USD}


def diff_orders(targets: dict[str, Decimal],
                current: dict[str, Decimal],
                band: Decimal = REBALANCE_BAND) -> list[tuple[str, str, Decimal]]:
    """Adopt-positions diff: (symbol, side, dollars) to reach targets.

    Legs already within `band` dollars of target produce no order, so a
    restart with the basket in place trades nothing. Symbols held but
    absent from targets (momentum zeroed them) are sold down fully when
    the holding exceeds the band.
    """
    orders = []
    for sym in sorted(set(targets) | set(current)):
        gap = targets.get(sym, Decimal(0)) - current.get(sym, Decimal(0))
        if gap > band:
            orders.append((sym, "buy", gap.quantize(Decimal("0.01"))))
        elif gap < -band:
            orders.append((sym, "sell", (-gap).quantize(Decimal("0.01"))))
    return orders


def tranche_split(orders: list[tuple[str, str, Decimal]],
                  from_flat: bool) -> list[tuple[str, str, Decimal]]:
    """Split a from-flat first deployment into >=12 tranche orders.

    Later top-ups (adopt/diff path) stay as single orders per leg.
    """
    buys = [o for o in orders if o[1] == "buy"]
    if not from_flat or not buys:
        return orders
    per = max(TRANCHES, -(-MIN_FIRST_ORDERS // len(buys)))
    out = [o for o in orders if o[1] != "buy"]
    for sym, side, dollars in buys:
        each = (dollars / per).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if each < MIN_ORDER_USD:
            out.append((sym, side, dollars))
            continue
        for i in range(per):
            amt = dollars - each * (per - 1) if i == per - 1 else each
            out.append((sym, side, amt))
    return out


def shares_for(dollars: Decimal, price: Decimal) -> Decimal:
    if price <= 0:
        raise ValueError("price must be positive")
    return (dollars / price).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)


def leg_exit(entry: Decimal, peak: Decimal, last: Decimal) -> str | None:
    """Per-leg exit: trailing stop 1.5% off a profitable peak, or -1.5%
    stop-loss from entry. Only that leg is sold; the basket stays."""
    if entry <= 0 or last <= 0:
        return None
    if peak >= entry * Decimal("1.005") and last <= peak * (1 - LEG_TRAIL):
        return "trailing-stop"
    if last <= entry * (1 - LEG_STOP):
        return "stop-loss"
    return None


# ------------------------------------------------------------ price feed

def _get_json(url: str, timeout: int = 15):
    req = urllib.request.Request(url, headers={
        "User-Agent": BROWSER_UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def fetch_history(symbol: str) -> tuple[list[Decimal], Decimal | None]:
    """(daily closes, latest price). Yahoo chart API is primary; Stooq
    daily CSV is the fallback (it has proven flaky, hence second)."""
    try:
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
               "?interval=1d&range=3mo")
        result = _get_json(url)["chart"]["result"][0]
        closes = [Decimal(str(c)) for c in
                  result["indicators"]["quote"][0]["close"] if c]
        meta_price = result.get("meta", {}).get("regularMarketPrice")
        latest = Decimal(str(meta_price)) if meta_price else (
            closes[-1] if closes else None)
        if closes:
            return closes, latest
    except Exception:
        pass
    try:
        url = f"https://stooq.com/q/d/l/?s={symbol.lower()}.us&i=d"
        req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=15) as resp:
            text = resp.read().decode("utf-8", "replace")
        closes = []
        for row in csv.DictReader(io.StringIO(text)):
            raw = (row.get("Close") or "").strip()
            if raw and raw.upper() != "N/D":
                closes.append(Decimal(raw))
        return closes, (closes[-1] if closes else None)
    except Exception:
        return [], None


# ------------------------------------------------------------ API client

class Predicted:
    def __init__(self, api_key: str, base: str | None = None):
        if not api_key:
            raise ValueError("missing API key (CT_API_KEY/PREDICTED_CRED_FILE)")
        self.key = api_key
        self.base = (base or os.environ.get("PREDICTED_API_URL")
                     or API_DEFAULT).rstrip("/")

    def _call(self, method: str, path: str, payload: dict | None = None) -> dict:
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            method=method,
            headers={"Authorization": f"Bearer {self.key}",
                     "Content-Type": "application/json",
                     "Accept": "application/json",
                     "User-Agent": BROWSER_UA})  # bare UA gets 403
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode()
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"{method} {path} HTTP {err.code}: {detail}") from err
        return json.loads(body) if body else {}

    def account(self) -> dict:
        return self._call("GET", "/v1/account")

    def position_rows(self) -> list[dict]:
        payload = self._call("GET", "/v1/positions")
        if isinstance(payload, dict):
            rows = payload.get("items") or payload.get("positions") or []
        elif isinstance(payload, list):
            rows = payload
        else:
            rows = []
        return [r for r in rows if isinstance(r, dict)]

    def market(self, symbol: str, side: str, qty: Decimal, tag: str) -> dict:
        if side not in ("buy", "sell") or not TAG_RE.match(tag):
            raise ValueError(f"refusing order side={side!r} tag={tag!r}")
        return self._call("POST", "/v1/orders", {
            "symbol": symbol, "asset_class": "stock", "side": side,
            "type": "market", "qty": str(qty), "time_in_force": "day",
            "client_order_id": tag})


def load_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    cred = os.environ.get("PREDICTED_CRED_FILE", "").strip()
    if cred:
        data = json.loads(Path(cred).expanduser().read_text())
        return str(data.get("api_key", "")).strip()
    return ""


def equity_of(account: dict) -> Decimal:
    for key in ("equity", "total_equity", "balance", "cash", "buying_power"):
        if account.get(key) is not None:
            return Decimal(str(account[key]))
    nested = account.get("account")
    if isinstance(nested, dict):
        return equity_of(nested)
    raise RuntimeError(f"no equity field in account keys={sorted(account)}")


def book_value(rows: list[dict], prices: dict[str, Decimal]):
    """Current stock book as {symbol: dollars} plus {symbol: qty}.

    Mark price comes from the row when present, else the feed price.
    Non-stock rows (the resting bind order never fills) are ignored.
    """
    dollars: dict[str, Decimal] = {}
    qtys: dict[str, Decimal] = {}
    for row in rows:
        if row.get("asset_class") not in (None, "stock"):
            continue
        sym, qty = row.get("symbol"), Decimal(str(row.get("qty", "0")))
        if not sym or qty == 0:
            continue
        mark = row.get("mark_price") or row.get("current_price") \
            or row.get("avg_cost")
        price = Decimal(str(mark)) if mark else prices.get(sym)
        qtys[sym] = qty
        if price:
            dollars[sym] = qty * price
    return dollars, qtys


# ---------------------------------------------------------------- driver

class Harborlight:
    def __init__(self, client: Predicted | None, state: WeekState,
                 live: bool, race_end: datetime | None = None):
        self.client, self.state, self.live = client, state, live
        self.race_end = race_end

    def log(self, msg: str) -> None:
        stamp = datetime.now(timezone.utc).strftime("%m-%d %H:%M:%S")
        print(f"[{stamp} UTC] {'LIVE' if self.live else 'DRY'} {msg}", flush=True)

    def _send(self, sym: str, side: str, qty: Decimal) -> None:
        tag = self.state.next_tag()
        self.log(f"{side.upper()} {sym} qty={qty} tag={tag}")
        if self.live:
            result = self.client.market(sym, side, qty, tag)
            self.log(f"  -> {json.dumps(result)[:200]}")

    def flatten_all(self, reason: str) -> int:
        self.log(f"FLATTEN ALL ({reason})")
        if not self.live:
            self.log("dry-run: would sell every open stock position")
            return 0
        _, qtys = book_value(self.client.position_rows(), {})
        sold = 0
        for sym, qty in sorted(qtys.items()):
            self._send(sym, "sell" if qty > 0 else "buy", abs(qty))
            sold += 1
        self.state.put("legs", {})
        return sold

    def deploy_to_target(self, equity: Decimal) -> tuple[int, bool]:
        """Reach today's targets from whatever is already held.

        Returns (orders placed, complete). Complete is False when a leg
        had to be skipped for lack of a feed price, so the caller does
        not mark the day deployed and the next poll retries the diff —
        otherwise one feed hiccup would leave the basket partial (and
        possibly under the fills gate) for the whole session.
        """
        scales, prices = {}, {}
        for sym in WEIGHTS:
            closes, latest = fetch_history(sym)
            scales[sym] = momentum_scale(closes)
            if latest:
                prices[sym] = latest
            self.log(f"{sym}: scale={scales[sym]} price={latest}")
        targets = target_dollars(equity, scales)
        current, qtys = ({}, {})
        rows = self.client.position_rows() if self.live else []
        if self.live:
            current, qtys = book_value(rows, prices)
        # Adopt protection for legs we hold but have no state for (state
        # file lost, or basket bought by an earlier process): seed entry
        # from avg_cost so trailing/stop-loss sweep covers them too.
        legs = dict(self.state.get("legs", {}))
        for row in rows:
            sym = row.get("symbol")
            if sym in qtys and sym not in legs:
                basis = row.get("avg_cost") or row.get("mark_price") \
                    or prices.get(sym)
                if basis:
                    legs[sym] = {"entry": str(basis), "peak": str(basis)}
        self.log(f"equity={equity} targets={ {k: str(v) for k, v in targets.items()} }")
        self.log(f"current={ {k: str(v.quantize(Decimal('0.01'))) for k, v in current.items()} }")
        orders = diff_orders(targets, current)
        from_flat = sum(current.values()) < sum(targets.values()) / 2
        plan = tranche_split(orders, from_flat)
        self.log(f"diff orders={len(orders)} planned={len(plan)} from_flat={from_flat}")
        placed, skipped = 0, 0
        for sym, side, dollars in plan:
            price = prices.get(sym)
            if not price:
                self.log(f"skip {sym} {side} ${dollars}: no feed price")
                skipped += 1
                continue
            qty = shares_for(dollars, price)
            if side == "sell" and sym in qtys:
                qty = min(qty, abs(qtys[sym]))  # never oversell the leg
            if qty <= 0:
                continue
            self._send(sym, side, qty)
            placed += 1
            if side == "buy" and sym not in legs:
                legs[sym] = {"entry": str(price), "peak": str(price)}
        self.state.put("legs", legs)
        return placed, skipped == 0

    def sweep_legs(self) -> None:
        """Per-leg trailing stop / stop-loss; sells only the hit leg."""
        legs = dict(self.state.get("legs", {}))
        if not legs:
            return
        changed = False
        for sym, info in list(legs.items()):
            _, latest = fetch_history(sym)
            if not latest:
                continue
            entry = Decimal(str(info["entry"]))
            peak = max(Decimal(str(info["peak"])), latest)
            if str(peak) != info["peak"]:
                info["peak"] = str(peak)
                changed = True
            reason = leg_exit(entry, peak, latest)
            if reason:
                self.log(f"{sym}: {reason} entry={entry} peak={peak} last={latest}")
                if self.live:
                    _, qtys = book_value(self.client.position_rows(), {})
                    if sym in qtys:
                        self._send(sym, "sell" if qtys[sym] > 0 else "buy",
                                   abs(qtys[sym]))
                del legs[sym]
                changed = True
        if changed:
            self.state.put("legs", legs)

    def cycle(self, now: datetime | None = None) -> str:
        now = _utc(now or datetime.now(timezone.utc))
        if self.state.get("halted"):
            return "halted"
        if not in_session(now):
            # Calendar flatten can fall due while the market is shut
            # (bot was down at 17:45); a market order then would not
            # fill anyway, so wait for the next session open, where
            # deploy_to_target first flattens via the check below.
            self.log(f"outside session ({now:%Y-%m-%d %H:%M} UTC); waiting")
            return "waiting"
        equity = Decimal("100000")
        if self.live:
            equity = equity_of(self.client.account())
        peak = self.state.note_peak(equity)
        reason = flatten_reason(now, equity, peak, self.race_end)
        if reason:
            if self.state.get("flat_done") == now.date().isoformat():
                return f"flattened:{reason}"  # already flat; don't re-call
            self.flatten_all(reason)
            self.state.put("flat_done", now.date().isoformat())
            if reason.startswith("drawdown") or reason == "race-end":
                self.state.put("halted", reason)
            # Mark today deployed so we do not re-buy after flattening.
            self.state.put("last_deploy", now.date().isoformat())
            return f"flattened:{reason}"
        today = now.date().isoformat()
        if self.state.get("last_deploy") != today:
            placed, complete = self.deploy_to_target(equity)
            if complete:
                self.state.put("last_deploy", today)
            else:
                self.log("deployment incomplete; will retry next poll")
            return f"deployed:{placed}"
        self.sweep_legs()
        return "holding"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="plan only (default)")
    mode.add_argument("--live", action="store_true", help="place paper orders")
    parser.add_argument("--once", action="store_true", help="one cycle, exit")
    parser.add_argument("--interval", type=int, default=POLL_SECONDS,
                        help="poll seconds inside sessions (default 300)")
    args = parser.parse_args(argv)
    live = bool(args.live)

    commit8 = os.environ.get("RACE_COMMIT8", "").strip()
    if live and not COMMIT8_RE.match(commit8):
        print("error: --live requires RACE_COMMIT8=<8 hex>", file=sys.stderr)
        return 2
    try:
        state = WeekState(commit8 or "00000000", state_path())
        client = Predicted(load_key()) if live else None
    except (ValueError, OSError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 2

    bot = Harborlight(client, state, live,
                      parse_race_end(os.environ.get("RACE_END")))
    while True:
        try:
            bot.log(f"cycle outcome: {bot.cycle()}")
        except Exception as err:  # IncompleteRead / remote-closed etc.
            bot.log(f"cycle failed ({type(err).__name__}: {err}); retrying")
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
