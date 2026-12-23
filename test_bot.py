"""Offline unit tests for bot.py — no network, no credentials.

Run: python3 -m unittest -v
"""

import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import bot


def at(day, hh, mm=0):
    return datetime(2026, 12, day, hh, mm, tzinfo=timezone.utc)


class TestNonceAndTags(unittest.TestCase):
    def test_nonce_shape_and_stability(self):
        nonce = bot.bind_nonce("predicted-stocks-week-01", "acct", "agent")
        self.assertRegex(nonce, bot.NONCE_RE)
        self.assertEqual(len(nonce), 44)
        self.assertEqual(nonce, bot.bind_nonce(
            "predicted-stocks-week-01", "acct", "agent"))
        self.assertNotEqual(nonce, bot.bind_nonce(
            "predicted-stocks-week-01", "acct", "agent-2"))

    def test_tag_counter_persists_across_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "state.json"
            first = bot.WeekState("AbC123dE", path)
            self.assertEqual(first.next_tag(), "mf1.abc123de.1")
            self.assertEqual(first.next_tag(), "mf1.abc123de.2")
            resumed = bot.WeekState("abc123de", path)
            self.assertRegex(resumed.next_tag(), bot.TAG_RE)
            self.assertEqual(resumed.data["seq"], 3)

    def test_bad_commit8_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("", "xyz", "1234567", "123456789", "zzzzzzzz"):
                with self.assertRaises(ValueError):
                    bot.WeekState(bad, Path(tmp) / "s.json")

    def test_peak_equity_only_rises(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = bot.WeekState("abcd1234", Path(tmp) / "s.json")
            self.assertEqual(state.note_peak(Decimal(100000)), Decimal(100000))
            self.assertEqual(state.note_peak(Decimal(99000)), Decimal(100000))
            self.assertEqual(state.note_peak(Decimal(101000)), Decimal(101000))


class TestAllocation(unittest.TestCase):
    def test_cap_is_thirty_percent(self):
        self.assertEqual(bot.CAP, Decimal("0.30"))
        alloc = bot.target_dollars(Decimal(100000), {})
        self.assertEqual(alloc["SPY"], Decimal("11000.00"))
        self.assertEqual(alloc["NVDA"], Decimal("3000.00"))
        self.assertLessEqual(sum(alloc.values()), Decimal(30000))

    def test_hot_scales_renormalize_to_cap(self):
        scales = {s: Decimal("1.25") for s in bot.WEIGHTS}
        alloc = bot.target_dollars(Decimal(100000), scales)
        self.assertLessEqual(sum(alloc.values()), Decimal(30000) + 1)

    def test_zero_scale_drops_leg(self):
        alloc = bot.target_dollars(Decimal(100000), {"NVDA": Decimal(0)})
        self.assertNotIn("NVDA", alloc)


class TestMomentum(unittest.TestCase):
    def test_short_history_neutral(self):
        self.assertEqual(bot.momentum_scale([Decimal(100)] * 5),
                         Decimal("1.0"))

    def test_strong_uptrend(self):
        closes = [Decimal(100 + i) for i in range(30)]
        self.assertEqual(bot.momentum_scale(closes), Decimal("1.25"))

    def test_mild_uptrend(self):
        closes = [Decimal(100)] * 29 + [Decimal(101)]
        self.assertEqual(bot.momentum_scale(closes), Decimal("1.0"))

    def test_sideways_on_mean_is_neutral(self):
        closes = [Decimal(100)] * 30
        self.assertEqual(bot.momentum_scale(closes), Decimal("1.0"))

    def test_mild_downtrend_halves(self):
        closes = [Decimal(100)] * 20 + [Decimal(99)] * 10
        self.assertEqual(bot.momentum_scale(closes), Decimal("0.5"))

    def test_sharp_downtrend_skips(self):
        closes = [Decimal(200 - 3 * i) for i in range(30)]
        self.assertEqual(bot.momentum_scale(closes), Decimal("0"))


class TestCalendar(unittest.TestCase):
    def test_all_five_sessions(self):
        for day in (23, 24, 28, 29, 30):
            self.assertTrue(bot.in_session(at(day, 15)), day)
        for day in (25, 26, 27, 31):  # Christmas + weekend + after
            self.assertFalse(bot.in_session(at(day, 15)), day)

    def test_regular_hours(self):
        self.assertFalse(bot.in_session(at(23, 14, 29)))
        self.assertTrue(bot.in_session(at(23, 14, 30)))
        self.assertTrue(bot.in_session(at(23, 20, 59)))
        self.assertFalse(bot.in_session(at(23, 21, 0)))

    def test_christmas_eve_early_close(self):
        self.assertTrue(bot.in_session(at(24, 17, 59)))
        self.assertFalse(bot.in_session(at(24, 18, 0)))   # 13:00 ET close
        self.assertFalse(bot.in_session(at(24, 20, 0)))

    def test_overnight_hold_days_do_not_flatten(self):
        for day in (23, 28, 29):
            self.assertIsNone(bot.flatten_reason(
                at(day, 20, 55), Decimal(100000), Decimal(100000)), day)

    def test_christmas_gap_flatten(self):
        self.assertIsNone(bot.flatten_reason(
            at(24, 17, 44), Decimal(100000), Decimal(100000)))
        self.assertEqual(bot.flatten_reason(
            at(24, 17, 45), Decimal(100000), Decimal(100000)),
            "calendar-flatten")

    def test_final_day_flatten(self):
        self.assertIsNone(bot.flatten_reason(
            at(30, 20, 29), Decimal(100000), Decimal(100000)))
        self.assertEqual(bot.flatten_reason(
            at(30, 20, 30), Decimal(100000), Decimal(100000)),
            "calendar-flatten")

    def test_drawdown_flatten_any_session(self):
        reason = bot.flatten_reason(at(29, 16), Decimal(97400),
                                    Decimal(100000))
        self.assertIn("drawdown", reason)
        self.assertIsNone(bot.flatten_reason(
            at(29, 16), Decimal(97600), Decimal(100000)))  # -2.4% holds

    def test_race_end_override(self):
        end = at(29, 19)
        self.assertEqual(bot.flatten_reason(
            at(29, 19), Decimal(100000), Decimal(100000), end), "race-end")
        self.assertIsNone(bot.flatten_reason(
            at(29, 18), Decimal(100000), Decimal(100000), end))


class TestAdoptDiff(unittest.TestCase):
    def setUp(self):
        self.targets = bot.target_dollars(Decimal(100000), {})

    def test_from_flat_buys_every_leg(self):
        orders = bot.diff_orders(self.targets, {})
        self.assertEqual(len(orders), 5)
        self.assertTrue(all(side == "buy" for _, side, _ in orders))

    def test_restart_with_basket_buys_nothing(self):
        # Adopt existing positions: current == target -> zero orders.
        self.assertEqual(bot.diff_orders(self.targets, dict(self.targets)), [])

    def test_small_gap_inside_band_ignored(self):
        current = dict(self.targets)
        current["SPY"] -= Decimal(200)   # within $250 band
        current["NVDA"] += Decimal(100)
        self.assertEqual(bot.diff_orders(self.targets, current), [])

    def test_top_up_only_the_gap(self):
        current = dict(self.targets)
        current["SPY"] -= Decimal(1000)
        orders = bot.diff_orders(self.targets, current)
        self.assertEqual(orders, [("SPY", "buy", Decimal("1000.00"))])

    def test_overweight_leg_trimmed(self):
        current = dict(self.targets)
        current["QQQ"] += Decimal(2000)
        orders = bot.diff_orders(self.targets, current)
        self.assertEqual(orders, [("QQQ", "sell", Decimal("2000.00"))])

    def test_zeroed_leg_sold_down(self):
        targets = bot.target_dollars(Decimal(100000), {"NVDA": Decimal(0)})
        orders = bot.diff_orders(targets, dict(self.targets))
        self.assertIn(("NVDA", "sell", Decimal("3000.00")), orders)


class TestTranches(unittest.TestCase):
    def test_first_deployment_clears_fills_gate(self):
        targets = bot.target_dollars(Decimal(100000), {})
        plan = bot.tranche_split(bot.diff_orders(targets, {}), from_flat=True)
        self.assertEqual(len(plan), 15)  # 5 symbols x 3 tranches
        self.assertGreaterEqual(len(plan), 10)

    def test_tranches_sum_to_targets(self):
        targets = bot.target_dollars(Decimal(100000), {})
        plan = bot.tranche_split(bot.diff_orders(targets, {}), from_flat=True)
        for sym, amount in targets.items():
            self.assertEqual(
                sum(d for s, _, d in plan if s == sym), amount, sym)

    def test_two_legs_zeroed_still_twelve_orders(self):
        targets = bot.target_dollars(
            Decimal(100000), {"NVDA": Decimal(0), "MSFT": Decimal(0)})
        plan = bot.tranche_split(bot.diff_orders(targets, {}), from_flat=True)
        self.assertGreaterEqual(len(plan), 12)

    def test_top_ups_not_tranched(self):
        orders = [("SPY", "buy", Decimal(1000))]
        self.assertEqual(bot.tranche_split(orders, from_flat=False), orders)


class TestLegExits(unittest.TestCase):
    def test_stop_loss(self):
        self.assertEqual(bot.leg_exit(Decimal(100), Decimal(100),
                                      Decimal("98.5")), "stop-loss")

    def test_trailing_stop_after_profit(self):
        # Peak 102, back to 100.4: >1.5% off peak, still above entry.
        self.assertEqual(bot.leg_exit(Decimal(100), Decimal(102),
                                      Decimal("100.4")), "trailing-stop")

    def test_small_dip_holds(self):
        self.assertIsNone(bot.leg_exit(Decimal(100), Decimal(100),
                                       Decimal("99.2")))

    def test_bad_prices_hold(self):
        self.assertIsNone(bot.leg_exit(Decimal(0), Decimal(0), Decimal(0)))


class TestBookAndQty(unittest.TestCase):
    def test_book_value_uses_items_rows_and_skips_crypto(self):
        rows = [
            {"symbol": "SPY", "asset_class": "stock", "qty": "10",
             "mark_price": "600"},
            {"symbol": "BTC-USD", "asset_class": "crypto", "qty": "0.0001",
             "mark_price": "90000"},
            {"symbol": "QQQ", "asset_class": "stock", "qty": "0",
             "mark_price": "500"},
        ]
        dollars, qtys = bot.book_value(rows, {})
        self.assertEqual(dollars, {"SPY": Decimal(6000)})
        self.assertEqual(qtys, {"SPY": Decimal(10)})

    def test_book_value_falls_back_to_feed_price(self):
        rows = [{"symbol": "AAPL", "asset_class": "stock", "qty": "4"}]
        dollars, _ = bot.book_value(rows, {"AAPL": Decimal(250)})
        self.assertEqual(dollars["AAPL"], Decimal(1000))

    def test_shares_round_down(self):
        self.assertEqual(bot.shares_for(Decimal(1000), Decimal(333)),
                         Decimal("3.0030"))
        with self.assertRaises(ValueError):
            bot.shares_for(Decimal(100), Decimal(0))


if __name__ == "__main__":
    unittest.main()
