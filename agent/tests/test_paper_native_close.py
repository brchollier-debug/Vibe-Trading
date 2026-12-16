"""Offline tests for native bracket close recognition. Fake clients and synthetic data only."""
from __future__ import annotations

import importlib.util
import inspect
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

SRC = Path(__file__).resolve().parents[1] / "src" / "trading" / "paper_execution.py"
_spec = importlib.util.spec_from_file_location("paper_native_close_under_test", SRC)
pe = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = pe
_spec.loader.exec_module(pe)

ACCOUNT = "synthetic-paper-account"
INTENT = {"kind": "bracket", "symbol": "AAA", "qty": 1, "limit_price": 100.0,
          "take_profit": 104.0, "stop_loss": 97.0}
NOW = datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc)
SEC, HOUR = timedelta(seconds=1), timedelta(hours=1)


def rec(**kw):
    return SimpleNamespace(**kw)


FAKE_SDK = SimpleNamespace(
    LimitOrderRequest=rec, TakeProfitRequest=rec, StopLossRequest=rec, GetOrdersRequest=rec,
    GetOrderByIdRequest=rec, OrderSide=SimpleNamespace(BUY="buy", SELL="sell"),
    TimeInForce=SimpleNamespace(GTC="gtc", DAY="day"), OrderClass=SimpleNamespace(BRACKET="bracket"),
    QueryOrderStatus=SimpleNamespace(OPEN="open"))


def leg(kind, status="new", filled="0", avg=None, qty="1", **kw):
    terms = {"id": f"leg-{kind}", "symbol": "AAA", "side": "sell", "qty": qty, "time_in_force": "gtc",
             "type": kind, "limit_price": "104.00" if kind == "limit" else None,
             "stop_price": "97.00" if kind == "stop" else None, "status": status, "filled_qty": filled,
             "filled_avg_price": avg, "replaced_by": None, "replaces": None}
    terms.update(kw)
    return SimpleNamespace(**terms)


def parent(legs, **kw):
    terms = {"id": "parent-1", "legs": legs, "replaced_by": None, "replaces": None}
    terms.update(kw)
    return SimpleNamespace(**terms)


def closed(fill="stop", avg="96.80", sibling="canceled", fill_kw=None, sib_kw=None, **kw):
    other = "limit" if fill == "stop" else "stop"
    return parent([leg(fill, "filled", "1", avg, **(fill_kw or {})), leg(other, sibling, **(sib_kw or {}))], **kw)


class ReadOnlyClient:
    """Read methods only; any write attempt fails with AttributeError."""

    def __init__(self):
        self.account = SimpleNamespace(id=ACCOUNT)
        self.positions, self.open_orders = [], []

    def get_account(self):
        return self.account

    def get_all_positions(self):
        return list(self.positions)

    def get_orders(self, filter=None):
        return list(self.open_orders)


class FakeSelf:
    _verify_protection = pe.PaperExecutor._verify_protection
    _native_close = pe.PaperExecutor._native_close

    def __init__(self):
        self._client, self._account, self.sdk, self.halts = ReadOnlyClient(), ACCOUNT, FAKE_SDK, []

    def _halt(self, reason, exc=pe.Halted):
        self.halts.append(reason)
        return exc(reason)


def held_position(qty="1"):
    return SimpleNamespace(symbol="AAA", side="long", qty=qty)


class NativeCloseTests(unittest.TestCase):
    def verify(self, order, intent=INTENT, setup=None):
        fake = FakeSelf()
        if setup:
            setup(fake._client)
        return fake, fake._verify_protection(dict(intent), order)

    def test_stop_or_target_fill_with_flat_account_closes(self):
        cases = [closed(), closed(sibling="expired"), closed(avg="0.01"),
                 closed("limit", "104.00"), closed("limit", "104.25"),
                 closed(fill_kw={"parent_order_id": "parent-1"}, sib_kw={"parent_order_id": "parent-1"})]
        for n, order in enumerate(cases):
            with self.subTest(n=n):
                fake, state = self.verify(order)
                self.assertEqual(state, "NATIVE_CLOSED")
                self.assertEqual(fake.halts, [])

    def test_pending_sibling_stays_pending(self):
        for status in ("new", "held", "accepted", "pending_new", "pending_cancel"):
            with self.subTest(status=status):
                fake, state = self.verify(closed(sibling=status))
                self.assertEqual(state, "PROTECTION_PENDING")
                self.assertEqual(fake.halts, [])

    def test_open_bracket_unchanged(self):
        setup = lambda c: setattr(c, "positions", [held_position()])
        self.assertEqual(self.verify(parent([leg("limit"), leg("stop")]), setup=setup)[1], "PROTECTED")
        self.assertEqual(self.verify(parent([leg("limit"), leg("stop", "held")]), setup=setup)[1],
                         "PROTECTION_PENDING")

    def test_everything_else_halts(self):
        two = dict(INTENT, qty=2)
        cases = {
            "target_below_limit": (closed("limit", "103.99"), None, INTENT),
            "stop_zero_price": (closed(avg="0"), None, INTENT),
            "missing_fill_price": (closed(avg=None), None, INTENT),
            "partial_leg": (closed(fill_kw={"filled_qty": "0.5"}), None, INTENT),
            "sibling_partial": (closed(sib_kw={"filled_qty": "1"}), None, INTENT),
            "both_filled": (parent([leg("limit", "filled", "1", "104"), leg("stop", "filled", "1", "97")]),
                            None, INTENT),
            "both_canceled": (parent([leg("limit", "canceled"), leg("stop", "canceled")]), None, INTENT),
            "canceled_protection": (parent([leg("limit"), leg("stop", "canceled")]), None, INTENT),
            "sibling_replaced": (closed(sibling="replaced"), None, INTENT),
            "sibling_rejected": (closed(sibling="rejected"), None, INTENT),
            "leg_replaced_by": (closed(sib_kw={"replaced_by": "leg-new"}), None, INTENT),
            "parent_replaces": (closed(replaces="parent-0"), None, INTENT),
            "same_leg_ids": (closed(fill_kw={"id": "leg-x"}, sib_kw={"id": "leg-x"}), None, INTENT),
            "empty_leg_id": (closed(fill_kw={"id": ""}), None, INTENT),
            "leg_id_is_parent": (closed(sib_kw={"id": "parent-1"}), None, INTENT),
            "other_parent": (closed(sib_kw={"parent_order_id": "parent-9"}), None, INTENT),
            "leg_symbol": (closed(sib_kw={"symbol": "BBB"}), None, INTENT),
            "leg_price": (closed(fill_kw={"stop_price": "96.00"}), None, INTENT),
            "one_leg": (parent([leg("stop", "filled", "1", "96.80")]), None, INTENT),
            "two_shares": (closed(fill_kw={"qty": "2", "filled_qty": "2"}, sib_kw={"qty": "2"}), None, two),
            "position_left": (closed(), lambda c: setattr(c, "positions", [held_position()]), INTENT),
            "other_position": (closed(), lambda c: setattr(c, "positions", [rec(symbol="BBB")]), INTENT),
            "open_order": (closed(), lambda c: setattr(c, "open_orders", [rec(symbol="BBB")]), INTENT),
            "account": (closed(), lambda c: setattr(c.account, "id", "other-synthetic-account"), INTENT)}
        for name, (order, setup, intent) in cases.items():
            with self.subTest(name), self.assertRaises(pe.Halted):
                self.verify(order, intent, setup)

    def test_terminal_and_read_only(self):
        self.assertNotIn("NATIVE_CLOSED", pe.ACTIVE)
        self.assertIn("PROTECTION_PENDING", pe.ACTIVE)
        self.assertNotIn("submit_order", inspect.getsource(pe.PaperExecutor._native_close))


class Client(ReadOnlyClient):
    def __init__(self):
        super().__init__()
        self._base_url = pe.PAPER_URL
        self.account = SimpleNamespace(id=ACCOUNT, status="ACTIVE", trading_blocked=False,
                                       account_blocked=False, buying_power="10000")
        self.orders, self.submitted = {}, []

    def submit_order(self, order_data):
        r = order_data
        self.submitted.append(r)
        order = SimpleNamespace(
            id="parent-1", client_order_id=r.client_order_id, symbol=r.symbol, side=r.side, qty=str(r.qty),
            limit_price=str(r.limit_price), time_in_force=r.time_in_force, order_class=r.order_class,
            extended_hours=r.extended_hours, status="accepted", filled_qty="0", filled_avg_price=None,
            legs=None, replaced_by=None, replaces=None)
        self.orders[r.client_order_id] = order
        return order

    def get_order_by_client_id(self, client_id):
        return self.orders[client_id]


class ExecutorFlowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db, self.client = Path(tmp.name) / "x.sqlite", Client()

    def make(self):
        limits = pe.Limits(max_qty=1, max_notional=2000.0, max_risk_usd=50.0, max_gross_exposure=5000.0)
        ex = pe.PaperExecutor(self.db, {"is_paper": True}, ACCOUNT, limits, armed=True,
                              client_factory=lambda cfg: self.client, sdk=FAKE_SDK)
        self.addCleanup(ex.close)
        return ex

    def submit(self, ex):
        intent = pe.BracketEntry("native-0001", "AAA", 1, 100.0, 104.0, 97.0)
        quote = pe.Quote("AAA", 99.95, 100.0, NOW - SEC)
        session = pe.Session("regular", NOW - HOUR, NOW + 5 * HOUR, NOW - SEC)
        return ex.submit(intent, quote, session, NOW)

    def held_then_stop_fill(self, ex):
        self.submit(ex)
        o = self.client.orders["pe-native-0001"]
        o.status, o.filled_qty, o.filled_avg_price = "filled", "1", "100.00"
        o.legs = [leg("limit"), leg("stop", "held")]
        self.client.positions = [held_position()]
        self.assertEqual(ex.reconcile()[0].state, "PROTECTION_PENDING")
        o.legs = [leg("limit", "canceled"), leg("stop", "filled", "1", "96.90")]
        self.client.positions = []
        return o

    def test_held_stop_then_native_fill_closes_once(self):
        ex = self.make()
        self.held_then_stop_fill(ex)
        self.assertEqual(ex.reconcile()[0].state, "NATIVE_CLOSED")
        self.assertIsNone(ex.halt_reason())
        self.assertEqual(self.submit(ex).state, "NATIVE_CLOSED")
        self.assertEqual(ex.reconcile(), [])
        self.assertEqual(self.make().status("native-0001").state, "NATIVE_CLOSED")
        self.assertEqual(len(self.client.submitted), 1)

    def test_native_fill_not_flat_halts(self):
        ex = self.make()
        self.held_then_stop_fill(ex)
        self.client.positions = [held_position()]
        with self.assertRaises(pe.Halted):
            ex.reconcile()
        self.assertIsNotNone(ex.halt_reason())
        self.assertEqual(ex.status("native-0001").state, "PROTECTION_PENDING")
        self.assertEqual(len(self.client.submitted), 1)


if __name__ == "__main__":
    unittest.main()
