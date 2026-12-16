"""Offline tests for the PAPER execution boundary. Fake clients and synthetic data only."""
from __future__ import annotations

import importlib.util
import re
import socket
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src" / "trading" / "paper_execution.py"
_spec = importlib.util.spec_from_file_location("paper_execution_under_test", SRC)
pe = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = pe
_spec.loader.exec_module(pe)

NOW = datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc)
SEC, HOUR = timedelta(seconds=1), timedelta(hours=1)
ACCOUNT = "synthetic-paper-account"
LIMITS = pe.Limits(max_qty=10, max_notional=2000.0, max_risk_usd=50.0, max_gross_exposure=5000.0)
QUOTE = pe.Quote("AAA", 99.95, 100.0, NOW - SEC)
REGULAR = pe.Session("regular", NOW - HOUR, NOW + 5 * HOUR, NOW - SEC)
EXTENDED = pe.Session("extended", NOW - HOUR, NOW + 2 * HOUR, NOW - SEC)


def entry(**kw):
    terms = {"intent_id": "entry-0001", "symbol": "AAA", "qty": 10, "limit_price": 100.0,
             "take_profit": 104.0, "stop_loss": 97.0}
    terms.update(kw)
    return pe.BracketEntry(**terms)


def exit_(**kw):
    terms = {"intent_id": "exit-00001", "symbol": "AAA", "limit_price": 99.9}
    terms.update(kw)
    return pe.ExtendedExit(**terms)


def rec(**kw):
    return SimpleNamespace(**kw)


FAKE_SDK = SimpleNamespace(
    LimitOrderRequest=rec, TakeProfitRequest=rec, StopLossRequest=rec, GetOrdersRequest=rec,
    GetOrderByIdRequest=rec,
    OrderSide=SimpleNamespace(BUY="buy", SELL="sell"), TimeInForce=SimpleNamespace(GTC="gtc", DAY="day"),
    OrderClass=SimpleNamespace(BRACKET="bracket"), QueryOrderStatus=SimpleNamespace(OPEN="open"))


def position(qty="5", avail="5", side="long", symbol="AAA", value="500"):
    return SimpleNamespace(symbol=symbol, qty=qty, qty_available=avail, side=side, market_value=value)


class Crash(BaseException):
    pass


class FakeClient:
    def __init__(self, base_url=pe.PAPER_URL):
        self._base_url = base_url
        self.account = SimpleNamespace(id=ACCOUNT, status="ACTIVE", trading_blocked=False,
                                       account_blocked=False, buying_power="10000")
        self.positions, self.open_orders, self.orders, self.submitted = [], [], {}, []
        self.submit_error = self.lookup_error = self.on_submit = self.nested_error = self.nested_override = None
        self.flat_lookup, self.nested_calls = False, []

    def get_account(self):
        return self.account

    def get_all_positions(self):
        return list(self.positions)

    def get_orders(self, filter=None):
        return list(self.open_orders)

    def submit_order(self, order_data):
        self.submitted.append(order_data)
        if self.on_submit:
            self.on_submit(order_data)
        r = order_data
        order = SimpleNamespace(
            id=f"ord-{len(self.submitted)}", client_order_id=r.client_order_id, symbol=r.symbol, side=r.side,
            qty=str(r.qty), limit_price=str(r.limit_price), time_in_force=r.time_in_force,
            order_class=getattr(r, "order_class", "simple"), extended_hours=r.extended_hours,
            status="accepted", filled_qty="0", filled_avg_price=None, legs=None, request=r)
        self.orders[r.client_order_id] = order
        if self.submit_error:
            raise self.submit_error
        return order

    def get_order_by_client_id(self, client_id):
        if self.lookup_error:
            raise self.lookup_error
        o = self.orders[client_id]
        return SimpleNamespace(**{**vars(o), "legs": None}) if self.flat_lookup else o

    def get_order_by_id(self, order_id, filter=None):
        self.nested_calls.append((order_id, filter))
        if self.nested_error:
            raise self.nested_error
        return self.nested_override or next(o for o in self.orders.values() if o.id == order_id)


def fill(client, cid):
    o = client.orders[cid]
    r = o.request
    o.status, o.filled_qty, o.filled_avg_price = "filled", o.qty, o.limit_price
    if o.side == "buy":
        client.positions = [position(qty=o.qty, avail="0")]
        leg = {"side": "sell", "qty": o.qty, "time_in_force": "gtc", "symbol": o.symbol, "filled_qty": "0",
               "status": "new"}
        o.legs = [SimpleNamespace(type="limit", limit_price=str(r.take_profit.limit_price), stop_price=None, **leg),
                  SimpleNamespace(type="stop", stop_price=str(r.stop_loss.stop_price), limit_price=None, **leg)]
    return o


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.n = Path(tmp.name), 0

    def make(self, client=None, db=None, sdk=FAKE_SDK):
        self.n += 1
        self.db = db or self.dir / f"x{self.n}.sqlite"
        self.client = client or FakeClient()
        ex = pe.PaperExecutor(self.db, {"is_paper": True}, ACCOUNT, LIMITS, armed=True,
                              client_factory=lambda cfg: self.client, sdk=sdk)
        self.addCleanup(ex.close)
        return ex

    def restart(self):
        return self.make(client=self.client, db=self.db)

    def go(self, ex, intent=None, quote=QUOTE, session=REGULAR, now=NOW):
        return ex.submit(intent or entry(), quote, session, now)


class LiveRefusalTests(Base):
    def test_non_paper_config_refused_before_client(self):
        cfgs = ({}, {"is_paper": False}, {"is_paper": "true"}, {"is_paper": 1}, SimpleNamespace(is_paper=None), None)
        for n, cfg in enumerate(cfgs):
            calls = []
            with self.subTest(n=n), self.assertRaises(pe.LiveRefused):
                pe.PaperExecutor(self.dir / f"l{n}.sqlite", cfg, ACCOUNT, LIMITS, armed=True,
                                 client_factory=calls.append, sdk=FAKE_SDK)
            self.assertEqual(calls, [])
        self.assertIsNotNone(self.make(db=self.dir / "l0.sqlite").halt_reason())

    def test_live_or_unknown_endpoint_refused(self):
        for url in ("https://api.alpaca.markets", None):
            with self.subTest(url=url), self.assertRaises(pe.LiveRefused):
                self.make(client=FakeClient(url))

    def test_disarmed_by_default(self):
        client = FakeClient()
        ex = pe.PaperExecutor(self.dir / "d.sqlite", {"is_paper": True}, ACCOUNT, LIMITS,
                              client_factory=lambda cfg: client, sdk=FAKE_SDK)
        self.addCleanup(ex.close)
        with self.assertRaises(pe.Disarmed):
            self.go(ex)
        self.assertEqual(client.submitted, [])


class EntryTests(Base):
    def test_persisted_before_submit_then_protected(self):
        ex, seen = self.make(), []

        def check(_req):
            with closing(sqlite3.connect(self.db)) as db:
                seen.append(db.execute("SELECT state, client_order_id FROM intents").fetchall())

        self.client.on_submit = check
        self.assertEqual(self.go(ex).state, "SUBMITTED")
        self.assertEqual(seen, [[("PREPARED", "pe-entry-0001")]])
        r = self.client.submitted[0]
        self.assertEqual((r.side, r.time_in_force, r.order_class, r.extended_hours, r.qty), ("buy", "gtc", "bracket", False, 10))
        self.assertEqual((r.take_profit.limit_price, r.stop_loss.stop_price, r.client_order_id), (104.0, 97.0, "pe-entry-0001"))
        fill(self.client, "pe-entry-0001")
        self.assertEqual([o.state for o in ex.reconcile()], ["PROTECTED"])
        self.assertIsNone(ex.halt_reason())

    def test_duplicate_never_resubmits(self):
        ex = self.make()
        self.go(ex)
        self.go(ex)
        fill(self.client, "pe-entry-0001")
        self.assertEqual(self.go(ex).state, "PROTECTED")
        self.assertEqual(len(self.client.submitted), 1)

    def test_conflicting_intent_halts(self):
        ex = self.make()
        self.go(ex)
        with self.assertRaises(pe.ConflictingIntent):
            self.go(ex, entry(qty=5))
        with self.assertRaises(pe.Halted):
            self.go(ex, entry(intent_id="entry-0002", symbol="BBB"))
        self.assertEqual(len(self.client.submitted), 1)

    def test_stale_or_wrong_session_rejected(self):
        ex = self.make()
        cases = [{"quote": pe.Quote("AAA", 99.95, 100.0, NOW - 6 * SEC)},
                 {"quote": pe.Quote("AAA", 99.95, 100.0, NOW + SEC)},
                 {"quote": pe.Quote("BBB", 99.95, 100.0, NOW - SEC)},
                 {"quote": pe.Quote("AAA", 0.0, 100.0, NOW - SEC)},
                 {"quote": pe.Quote("AAA", 95.0, 100.0, NOW - SEC)},
                 {"quote": None}, {"session": EXTENDED},
                 {"session": pe.Session("regular", NOW - HOUR, NOW + 30 * SEC, NOW - SEC)},
                 {"session": pe.Session("regular", NOW + SEC, NOW + HOUR, NOW - SEC)},
                 {"session": pe.Session("regular", NOW - HOUR, NOW + HOUR, NOW - 10 * SEC)},
                 {"now": NOW.replace(tzinfo=None)}]
        for n, kw in enumerate(cases):
            with self.subTest(n=n), self.assertRaises(pe.Rejected):
                self.go(ex, **kw)
        self.assertEqual(self.client.submitted, [])
        self.assertIsNone(ex.halt_reason())

    def test_terms_and_bounds_rejected(self):
        ex = self.make()
        bad = [entry(qty=11), entry(qty=0), entry(qty=2.0), entry(stop_loss=94.0), entry(stop_loss=100.0),
               entry(take_profit=99.0), entry(limit_price=100.005), entry(limit_price=100.5, take_profit=105.0),
               entry(intent_id="BAD"), entry(symbol="aaa"), "not an intent"]
        for n, intent in enumerate(bad):
            with self.subTest(n=n), self.assertRaises(pe.Rejected):
                self.go(ex, intent)
        self.assertEqual(self.client.submitted, [])

    def test_broker_state_rejected(self):
        cases = {
            "exposure": lambda c: setattr(c, "positions", [position(symbol="BBB", value="4500")]),
            "buying_power": lambda c: setattr(c.account, "buying_power", "500"),
            "held": lambda c: setattr(c, "positions", [position()]),
            "open_order": lambda c: setattr(c, "open_orders", [rec(symbol="AAA", side="sell", qty="1", limit_price="99")]),
            "market_buy": lambda c: setattr(c, "open_orders", [rec(symbol="BBB", side="buy", qty="1", limit_price=None)]),
            "blocked": lambda c: setattr(c.account, "trading_blocked", True),
            "inactive": lambda c: setattr(c.account, "status", "ACCOUNT_CLOSED")}
        for name, change in cases.items():
            with self.subTest(name):
                ex = self.make()
                change(self.client)
                with self.assertRaises(pe.Rejected):
                    self.go(ex)
                self.assertEqual(self.client.submitted, [])
                self.assertIsNone(ex.halt_reason())
                self.assertIsNone(ex.status("entry-0001"))

    def test_account_mismatch_halts(self):
        ex = self.make()
        self.client.account.id = "other-synthetic-account"
        with self.assertRaises(pe.Halted):
            self.go(ex)
        self.assertIsNotNone(ex.halt_reason())
        self.assertEqual(self.client.submitted, [])


class UncertainTests(Base):
    def test_lost_response_resolved_by_identity_after_restart(self):
        ex = self.make()
        self.client.submit_error = TimeoutError("synthetic")
        with self.assertRaises(pe.OrderUncertain):
            self.go(ex)
        self.assertEqual(ex.status("entry-0001").state, "UNCERTAIN")
        self.client.submit_error, self.client.lookup_error = None, RuntimeError("synthetic")
        with self.assertRaises(pe.OrderUncertain):
            self.go(ex, entry(intent_id="entry-0002", symbol="BBB"))
        ex2 = self.restart()
        self.client.lookup_error = None
        self.assertEqual(self.go(ex2).state, "SUBMITTED")
        self.assertEqual(len(self.client.submitted), 1)

    def test_interrupted_submission_never_resubmitted(self):
        ex = self.make()

        def crash(_req):
            raise Crash()

        self.client.on_submit = crash
        with self.assertRaises(Crash):
            self.go(ex)
        ex2 = self.restart()
        self.client.on_submit = None
        with self.assertRaises(pe.OrderUncertain):
            self.go(ex2, entry(intent_id="entry-0002"))
        self.assertEqual(self.go(ex2).state, "UNCERTAIN")
        self.assertEqual(len(self.client.submitted), 1)

    def test_partial_fill_blocks_then_partial_end_halts(self):
        ex = self.make()
        self.go(ex)
        o = self.client.orders["pe-entry-0001"]
        o.status, o.filled_qty = "partially_filled", "4"
        with self.assertRaises(pe.OrderUncertain):
            self.go(ex, entry(intent_id="entry-0002", symbol="BBB"))
        self.assertEqual(ex.status("entry-0001").state, "SUBMITTED")
        o.status = "canceled"
        with self.assertRaises(pe.Halted):
            ex.reconcile()
        self.assertEqual(len(self.client.submitted), 1)

    def test_unfilled_end_frees_lane(self):
        ex = self.make()
        self.go(ex)
        self.client.orders["pe-entry-0001"].status = "expired"
        self.assertEqual(ex.reconcile()[0].state, "ENDED_UNFILLED")
        self.assertEqual(self.go(ex, entry(intent_id="entry-0002")).state, "SUBMITTED")
        self.assertEqual(len(self.client.submitted), 2)


class ProtectionTests(Base):
    def test_missing_or_wrong_protection_halts(self):
        cases = {
            "no_legs": lambda c, o: setattr(o, "legs", None),
            "stop_canceled": lambda c, o: setattr(o.legs[1], "status", "canceled"),
            "stop_moved": lambda c, o: setattr(o.legs[1], "stop_price", "96.00"),
            "tp_qty": lambda c, o: setattr(o.legs[0], "qty", "5"),
            "day_leg": lambda c, o: setattr(o.legs[0], "time_in_force", "day"),
            "extra_leg": lambda c, o: o.legs.append(o.legs[0]),
            "position": lambda c, o: setattr(c, "positions", []),
            "fill_price": lambda c, o: setattr(o, "filled_avg_price", "100.01"),
            "overfill": lambda c, o: setattr(o, "filled_qty", "11"),
            "replaced": lambda c, o: setattr(o, "status", "replaced"),
            "identity": lambda c, o: setattr(o, "symbol", "BBB"),
            "non_numeric": lambda c, o: setattr(o, "filled_qty", "n/a"),
            "leg_symbol": lambda c, o: setattr(o.legs[0], "symbol", "BBB"),
            "leg_partial": lambda c, o: setattr(o.legs[1], "filled_qty", "1"),
            "leg_replaced": lambda c, o: setattr(o.legs[0], "status", "replaced"),
            "short_position": lambda c, o: setattr(c.positions[0], "side", "short"),
            "broker_id_changed": lambda c, o: setattr(o, "id", "ord-9")}
        for name, change in cases.items():
            with self.subTest(name):
                ex = self.make()
                self.go(ex)
                change(self.client, fill(self.client, "pe-entry-0001"))
                with self.assertRaises(pe.Halted):
                    ex.reconcile()
                self.assertIsNotNone(ex.halt_reason())
                self.assertNotEqual(ex.status("entry-0001").state, "PROTECTED")


class NestedAndPendingTests(Base):
    def test_held_or_pending_leg_is_not_protection(self):
        ex = self.make()
        self.go(ex)
        o = fill(self.client, "pe-entry-0001")
        for status in ("held", "accepted", "pending_new"):
            o.legs[1].status = status
            with self.subTest(status=status):
                self.assertEqual(ex.reconcile()[0].state, "PROTECTION_PENDING")
                with self.assertRaises(pe.OrderUncertain):
                    self.go(ex, entry(intent_id="entry-0002", symbol="BBB"))
        o.legs[1].status = "new"
        self.assertEqual(ex.reconcile()[0].state, "PROTECTED")
        self.assertIsNone(ex.halt_reason())
        self.assertEqual(len(self.client.submitted), 1)

    def test_nested_lookup_recovers_legs(self):
        ex = self.make()
        self.client.flat_lookup = True
        self.go(ex)
        fill(self.client, "pe-entry-0001")
        self.assertEqual(ex.reconcile()[0].state, "PROTECTED")
        (order_id, flt), = self.client.nested_calls
        self.assertEqual((order_id, flt.nested), ("ord-1", True))

    def test_nested_lookup_mismatch_halts(self):
        cases = {"other_id": {"id": "ord-9"}, "other_symbol": {"symbol": "BBB"}, "no_legs": {"legs": None}}
        for name, change in cases.items():
            with self.subTest(name):
                ex = self.make()
                self.client.flat_lookup = True
                self.go(ex)
                o = fill(self.client, "pe-entry-0001")
                self.client.nested_override = SimpleNamespace(**{**vars(o), **change})
                with self.assertRaises(pe.Halted):
                    ex.reconcile()
                self.assertNotEqual(ex.status("entry-0001").state, "PROTECTED")

    def test_nested_lookup_failure_changes_nothing(self):
        ex = self.make()
        self.client.flat_lookup, self.client.nested_error = True, RuntimeError("synthetic")
        self.go(ex)
        fill(self.client, "pe-entry-0001")
        with self.assertRaises(pe.OrderUncertain):
            ex.reconcile()
        self.assertEqual(ex.status("entry-0001").state, "SUBMITTED")
        self.assertIsNone(ex.halt_reason())
        self.client.nested_error = None
        self.assertEqual(ex.reconcile()[0].state, "PROTECTED")
        self.assertEqual(len(self.client.submitted), 1)


class ExtendedExitTests(Base):
    def test_one_share_extended_day_sell(self):
        ex = self.make()
        self.client.positions = [position()]
        self.go(ex, exit_(), session=EXTENDED)
        r = self.client.submitted[0]
        self.assertEqual((r.side, r.qty, r.time_in_force, r.extended_hours), ("sell", 1, "day", True))
        self.assertFalse(hasattr(r, "order_class") or hasattr(r, "take_profit"))
        fill(self.client, "pe-exit-00001")
        self.assertEqual(ex.reconcile()[0].state, "EXITED_HELD")

    def test_exit_flat_only_after_independent_reads(self):
        ex = self.make()
        self.client.positions = [position(qty="1", avail="1")]
        self.go(ex, exit_(), session=EXTENDED)
        fill(self.client, "pe-exit-00001")
        self.client.positions = []
        self.assertEqual(ex.reconcile()[0].state, "EXITED_FLAT")

    def test_exit_fill_with_unexpected_state_halts(self):
        cases = {"open_order": lambda c: setattr(c, "open_orders", [rec(symbol="AAA", side="sell", qty="1",
                                                                        limit_price="99")]),
                 "short": lambda c: setattr(c, "positions", [position(qty="-1", avail="-1", side="short")])}
        for name, change in cases.items():
            with self.subTest(name):
                ex = self.make()
                self.client.positions = [position()]
                self.go(ex, exit_(), session=EXTENDED)
                fill(self.client, "pe-exit-00001")
                change(self.client)
                with self.assertRaises(pe.Halted):
                    ex.reconcile()
                self.assertFalse(ex.status("exit-00001").state.startswith("EXITED"))

    def test_exit_refusals(self):
        held = [position()]
        cases = [([], [], {}), ([position(avail="0")], [], {}),
                 ([position(qty="-5", avail="-5", side="short")], [], {}),
                 (held, [rec(symbol="AAA", side="sell", qty="5", limit_price="104")], {}),
                 (held, [], {"session": REGULAR}), (held, [], {"intent": exit_(qty=2)})]
        for n, (positions, orders, kw) in enumerate(cases):
            with self.subTest(n=n):
                ex = self.make()
                self.client.positions, self.client.open_orders = positions, orders
                args = {"intent": exit_(), "session": EXTENDED}
                args.update(kw)
                with self.assertRaises(pe.Rejected):
                    self.go(ex, **args)
                self.assertEqual(self.client.submitted, [])


class StoreAndIsolationTests(Base):
    def test_intent_rows_immutable_and_kept(self):
        self.go(self.make())
        with closing(sqlite3.connect(self.db)) as db:
            for sql in ("UPDATE intents SET intent_json = '{}'", "UPDATE intents SET client_order_id = 'x'",
                        "DELETE FROM intents", "DELETE FROM events", "UPDATE events SET note = 'x'"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.DatabaseError):
                    db.execute(sql)

    def test_no_network_and_single_transport(self):
        blocked = AssertionError("network attempt")
        with mock.patch.object(socket, "socket", side_effect=blocked), \
                mock.patch.object(socket, "create_connection", side_effect=blocked):
            ex = self.make()
            self.go(ex)
            fill(self.client, "pe-entry-0001")
            self.assertEqual(ex.reconcile()[0].state, "PROTECTED")
        source = SRC.read_text(encoding="utf-8")
        for banned in ("place_order", "urllib", "http.client", "subprocess", "environ", "import socket"):
            self.assertNotIn(banned, source)
        calls = set(re.findall(r"_?client\.(\w+)\(", source))
        self.assertEqual(calls, {"get_account", "get_all_positions", "get_orders", "submit_order",
                                 "get_order_by_client_id", "get_order_by_id"})


@unittest.skipUnless(importlib.util.find_spec("alpaca") is not None, "alpaca-py not installed")
class RealSdkModelTests(Base):
    def test_real_request_models(self):
        reqs = importlib.import_module("alpaca.trading.requests")
        enums = importlib.import_module("alpaca.trading.enums")
        self.go(self.make(sdk=None))
        r = self.client.submitted[0]
        self.assertIsInstance(r, reqs.LimitOrderRequest)
        self.assertEqual((r.order_class, r.time_in_force), (enums.OrderClass.BRACKET, enums.TimeInForce.GTC))
        self.assertEqual((r.take_profit.limit_price, r.stop_loss.stop_price), (104.0, 97.0))
        ex = self.make(sdk=None)
        self.client.positions = [position()]
        self.go(ex, exit_(), session=EXTENDED)
        r = self.client.submitted[0]
        self.assertEqual((r.extended_hours, r.time_in_force, r.side), (True, enums.TimeInForce.DAY, enums.OrderSide.SELL))
        self.assertIs(reqs.GetOrderByIdRequest(nested=True).nested, True)


if __name__ == "__main__":
    unittest.main()
