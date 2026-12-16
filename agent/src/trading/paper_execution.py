"""Alpaca PAPER execution boundary: one validated intent, at most one order.

Default disarmed; nothing starts automatically. Accepts only an explicit
PAPER config (is_paper is True) and a client bound to the paper endpoint.
No live fallback and no transport other than client.submit_order. Standard
library plus the existing connector and alpaca-py, both loaded lazily.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import math
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace

PAPER_URL = "https://paper-api.alpaca.markets"
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{7,63}")
SYMBOL_RE = re.compile(r"[A-Z]{1,5}(\.[A-Z])?")
PENDING = {"new", "accepted", "pending_new", "accepted_for_bidding", "partially_filled", "held"}
ENDED = {"canceled", "expired", "rejected", "done_for_day"}
LEG_LIVE = {"new"}
LEG_WAIT = {"accepted", "pending_new", "held"}
ACTIVE = ("PREPARED", "UNCERTAIN", "SUBMITTED", "PROTECTION_PENDING")
MAX_ORDERS_SCAN = 500
SCHEMA = """
CREATE TABLE IF NOT EXISTS intents(intent_id TEXT PRIMARY KEY, client_order_id TEXT NOT NULL UNIQUE,
  intent_json TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL, broker_order_id TEXT);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, intent_id TEXT,
  state TEXT NOT NULL, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS halt(id INTEGER PRIMARY KEY CHECK (id = 1), reason TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS intents_fixed BEFORE UPDATE OF intent_id, client_order_id, intent_json, digest
  ON intents BEGIN SELECT RAISE(ABORT, 'intent is immutable'); END;
CREATE TRIGGER IF NOT EXISTS intents_kept BEFORE DELETE ON intents BEGIN SELECT RAISE(ABORT, 'history kept'); END;
CREATE TRIGGER IF NOT EXISTS events_fixed BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'history kept'); END;
CREATE TRIGGER IF NOT EXISTS events_kept BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'history kept'); END;
"""


class ExecutionError(Exception):
    """Base class. Nothing is retried."""


class Disarmed(ExecutionError):
    """Executor not armed; nothing was read or sent."""


class Rejected(ExecutionError):
    """A pre-submit check failed; nothing was persisted or sent."""


class OrderUncertain(ExecutionError):
    """An earlier order is unresolved or pending; nothing new is sent."""


class Halted(ExecutionError):
    """Durable halt; cleared only by a human after review."""


class LiveRefused(Halted):
    """Configuration or client is not verifiably PAPER."""


class ConflictingIntent(Halted):
    """Same intent id with different terms."""


class BrokerMismatch(Halted):
    """Broker data is malformed or unrecognized."""


@dataclass(frozen=True)
class Limits:
    max_qty: int
    max_notional: float
    max_risk_usd: float
    max_gross_exposure: float
    max_quote_age_s: float = 5.0
    max_spread_bps: float = 50.0
    max_slippage_bps: float = 20.0
    close_buffer_s: float = 60.0


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: float
    ask: float
    as_of_utc: datetime


@dataclass(frozen=True)
class Session:
    kind: str
    opens_utc: datetime
    closes_utc: datetime
    as_of_utc: datetime


@dataclass(frozen=True)
class BracketEntry:
    intent_id: str
    symbol: str
    qty: int
    limit_price: float
    take_profit: float
    stop_loss: float


@dataclass(frozen=True)
class ExtendedExit:
    intent_id: str
    symbol: str
    limit_price: float
    qty: int = 1


@dataclass(frozen=True)
class Outcome:
    intent_id: str
    client_order_id: str
    state: str


def _val(x) -> str:
    x = getattr(x, "value", x)
    return "" if x is None else str(x).lower()


def _num(x) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        raise BrokerMismatch("broker returned a non-numeric field") from None
    if not math.isfinite(v):
        raise BrokerMismatch("broker returned a non-finite number")
    return v


def _real(x) -> bool:
    return type(x) in (int, float) and math.isfinite(x)


def _price(x, name: str) -> float:
    if not _real(x) or x < 1 or round(x, 2) != x:
        raise Rejected(f"{name} must be >= 1.00 with at most 2 decimals")
    return float(x)


def _utc(t, name: str) -> datetime:
    if not isinstance(t, datetime) or t.utcoffset() != timedelta(0):
        raise Rejected(f"{name} must be an aware UTC datetime")
    return t


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_paper_config(cfg) -> bool:
    flag = cfg.get("is_paper") if isinstance(cfg, Mapping) else getattr(cfg, "is_paper", None)
    return flag is True


def load_sdk():
    req = importlib.import_module("alpaca.trading.requests")
    enums = importlib.import_module("alpaca.trading.enums")
    return SimpleNamespace(
        LimitOrderRequest=req.LimitOrderRequest, TakeProfitRequest=req.TakeProfitRequest,
        StopLossRequest=req.StopLossRequest, GetOrdersRequest=req.GetOrdersRequest,
        GetOrderByIdRequest=req.GetOrderByIdRequest,
        OrderSide=enums.OrderSide, TimeInForce=enums.TimeInForce, OrderClass=enums.OrderClass,
        QueryOrderStatus=enums.QueryOrderStatus)


def connector_client_factory(cfg):
    """The existing connector's client; called only after the PAPER config check."""
    module = importlib.import_module(".connectors.alpaca.sdk", __package__)
    return module._trading_client(cfg)


def _check_limits(lim):
    if not isinstance(lim, Limits) or type(lim.max_qty) is not int or lim.max_qty < 1:
        raise Rejected("limits invalid")
    for name in ("max_notional", "max_risk_usd", "max_gross_exposure", "max_quote_age_s",
                 "max_spread_bps", "max_slippage_bps", "close_buffer_s"):
        if not _real(getattr(lim, name)) or getattr(lim, name) <= 0:
            raise Rejected(f"{name} must be positive")
    if lim.max_quote_age_s > 60 or lim.max_slippage_bps > 100:
        raise Rejected("freshness or slippage bound too loose")
    return lim


class PaperExecutor:
    """One evaluator per SQLite file. Construct, then call submit or reconcile explicitly."""

    def __init__(self, db_path, cfg, expected_account_id, limits, *, armed=False,
                 client_factory=None, sdk=None):
        self.armed = armed is True
        self.limits = _check_limits(limits)
        if not isinstance(expected_account_id, str) or not expected_account_id:
            raise Rejected("expected_account_id is required")
        self._account, self._sdk = expected_account_id, sdk
        self._db = sqlite3.connect(str(db_path))
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(SCHEMA)
        if not is_paper_config(cfg):
            self._refuse("config is not explicitly is_paper=True")
        self._client = (client_factory or connector_client_factory)(cfg)
        if _val(getattr(self._client, "_base_url", None)).rstrip("/") != PAPER_URL:
            self._refuse("client is not bound to the paper endpoint")

    def _refuse(self, reason):
        err = self._halt(reason, LiveRefused)
        self._db.close()
        raise err

    @property
    def sdk(self):
        if self._sdk is None:
            self._sdk = load_sdk()
        return self._sdk

    def close(self):
        self._db.close()

    def _row(self, intent_id):
        return self._db.execute("SELECT * FROM intents WHERE intent_id = ?", (intent_id,)).fetchone()

    def _log(self, intent_id, state, note):
        self._db.execute("INSERT INTO events(intent_id, state, note) VALUES (?, ?, ?)", (intent_id, state, note))

    def _set(self, intent_id, state, note, broker_id=None):
        with self._db:
            self._db.execute("UPDATE intents SET state = ?, broker_order_id = COALESCE(?, broker_order_id) "
                             "WHERE intent_id = ?", (state, broker_id, intent_id))
            self._log(intent_id, state, note)

    def _halt(self, reason, exc=Halted):
        with self._db:
            self._db.execute("INSERT OR IGNORE INTO halt(id, reason) VALUES (1, ?)", (reason,))
            self._log(None, "HALT", reason)
        return exc(reason)

    def halt_reason(self):
        row = self._db.execute("SELECT reason FROM halt WHERE id = 1").fetchone()
        return None if row is None else row[0]

    def status(self, intent_id):
        row = self._row(intent_id)
        return None if row is None else Outcome(row["intent_id"], row["client_order_id"], row["state"])

    def submit(self, intent, quote, session, now_utc) -> Outcome:
        """Check, persist, then send at most once. A known intent is never resubmitted."""
        if not self.armed:
            raise Disarmed("executor is disarmed")
        if self.halt_reason() is not None:
            raise Halted(self.halt_reason())
        text = json.dumps(self._normalize(intent), sort_keys=True, separators=(",", ":"))
        row = self._row(intent.intent_id)
        if row is not None:
            if row["digest"] != _sha(text):
                raise self._halt(f"conflicting terms for {intent.intent_id}", ConflictingIntent)
            return self._reconcile_one(intent.intent_id)
        self.reconcile()
        if self._db.execute("SELECT 1 FROM intents WHERE state IN (?, ?, ?, ?)", ACTIVE).fetchone():
            raise OrderUncertain("an earlier order is unresolved or pending")
        self._check_market(intent, quote, session, now_utc)
        cid = "pe-" + intent.intent_id
        try:
            request = self._broker_checks(intent, cid)
        except BrokerMismatch as exc:
            raise self._halt(str(exc), BrokerMismatch) from None
        with self._db:
            self._db.execute("INSERT INTO intents(intent_id, client_order_id, intent_json, digest, state) "
                             "VALUES (?, ?, ?, ?, 'PREPARED')", (intent.intent_id, cid, text, _sha(text)))
            self._log(intent.intent_id, "PREPARED", "persisted before submission")
        try:
            order = self._client.submit_order(order_data=request)
        except Exception as exc:
            self._set(intent.intent_id, "UNCERTAIN", f"submit raised {type(exc).__name__}")
            raise OrderUncertain("submission outcome unknown; resolve by client_order_id") from None
        if getattr(order, "client_order_id", None) != cid or not getattr(order, "id", None):
            self._set(intent.intent_id, "UNCERTAIN", "unrecognized submit response")
            raise self._halt("unrecognized submit response")
        self._set(intent.intent_id, "SUBMITTED", "broker accepted the request", str(order.id))
        return self.status(intent.intent_id)

    def _normalize(self, intent) -> dict:
        if isinstance(intent, BracketEntry):
            kind = "bracket"
        elif isinstance(intent, ExtendedExit):
            kind = "extended_exit"
        else:
            raise Rejected("unsupported intent type")
        if not isinstance(intent.intent_id, str) or not ID_RE.fullmatch(intent.intent_id):
            raise Rejected("intent_id must be 8-64 lower-case letters, digits or hyphens")
        if not isinstance(intent.symbol, str) or not SYMBOL_RE.fullmatch(intent.symbol):
            raise Rejected("symbol must be a simple upper-case US equity symbol")
        limit = _price(intent.limit_price, "limit_price")
        if type(intent.qty) is not int or not 1 <= intent.qty <= self.limits.max_qty:
            raise Rejected("qty out of bounds")
        terms = asdict(intent)
        if kind == "bracket":
            stop, take = _price(intent.stop_loss, "stop_loss"), _price(intent.take_profit, "take_profit")
            if not stop < limit < take:
                raise Rejected("require stop_loss < limit_price < take_profit")
            if intent.qty * (limit - stop) > self.limits.max_risk_usd + 1e-9:
                raise Rejected("risk to stop above limit")
            terms.update(stop_loss=stop, take_profit=take)
        elif intent.qty != 1:
            raise Rejected("extended exits are exactly one share")
        terms.update(limit_price=limit, kind=kind, account_sha256=_sha(self._account))
        return terms

    def _check_market(self, intent, quote, session, now_utc):
        lim = self.limits
        if not isinstance(quote, Quote) or not isinstance(session, Session):
            raise Rejected("explicit quote and session required")
        now = _utc(now_utc, "now_utc")
        want = "regular" if isinstance(intent, BracketEntry) else "extended"
        if session.kind != want:
            raise Rejected(f"requires a {want} session")
        for name, t in (("session", session.as_of_utc), ("quote", quote.as_of_utc)):
            if not timedelta(0) <= now - _utc(t, name) <= timedelta(seconds=lim.max_quote_age_s):
                raise Rejected(f"{name} snapshot stale or in the future")
        closes = _utc(session.closes_utc, "closes_utc") - timedelta(seconds=lim.close_buffer_s)
        if not _utc(session.opens_utc, "opens_utc") <= now <= closes:
            raise Rejected("outside the session window")
        bid, ask = quote.bid, quote.ask
        if quote.symbol != intent.symbol or not (_real(bid) and _real(ask) and 0 < bid <= ask):
            raise Rejected("quote invalid or for another symbol")
        if (ask - bid) / ((ask + bid) / 2) * 1e4 > lim.max_spread_bps:
            raise Rejected("spread too wide")
        slip = lim.max_slippage_bps / 1e4
        if not bid * (1 - slip) <= intent.limit_price <= ask * (1 + slip):
            raise Rejected("limit price outside the quote band")

    def _broker_checks(self, intent, cid):
        client, lim, sdk = self._client, self.limits, self.sdk
        acct = client.get_account()
        if str(getattr(acct, "id", "")) != self._account:
            raise self._halt("broker account does not match the expected paper account")
        if (_val(getattr(acct, "status", None)) != "active" or getattr(acct, "trading_blocked", None) is not False
                or getattr(acct, "account_blocked", None) is not False):
            raise Rejected("account inactive or blocked")
        positions = list(client.get_all_positions())
        orders = list(client.get_orders(filter=sdk.GetOrdersRequest(
            status=sdk.QueryOrderStatus.OPEN, limit=MAX_ORDERS_SCAN, nested=False)))
        if len(orders) >= MAX_ORDERS_SCAN:
            raise Rejected("open-order scan may be truncated")
        if any(o.symbol == intent.symbol for o in orders):
            raise Rejected("open order exists for the symbol")
        held = [p for p in positions if p.symbol == intent.symbol]
        if isinstance(intent, ExtendedExit):
            p = held[0] if len(held) == 1 else None
            if (p is None or _val(p.side) != "long" or _num(p.qty) < 1
                    or _num(getattr(p, "qty_available", None)) < 1):
                raise Rejected("no available long share to sell (no oversell)")
            return sdk.LimitOrderRequest(
                symbol=intent.symbol, qty=1, side=sdk.OrderSide.SELL, time_in_force=sdk.TimeInForce.DAY,
                limit_price=intent.limit_price, extended_hours=True, client_order_id=cid)
        if held:
            raise Rejected("position already exists for the symbol")
        gross = sum(abs(_num(p.market_value)) for p in positions)
        for o in orders:
            if _val(o.side) == "buy":
                if getattr(o, "limit_price", None) is None:
                    raise Rejected("open buy order without a limit price")
                gross += _num(o.qty) * _num(o.limit_price)
        notional = intent.qty * intent.limit_price
        if notional > lim.max_notional or gross + notional > lim.max_gross_exposure:
            raise Rejected("notional or gross exposure above limit")
        if _num(getattr(acct, "buying_power", None)) < notional:
            raise Rejected("insufficient buying power")
        return sdk.LimitOrderRequest(
            symbol=intent.symbol, qty=intent.qty, side=sdk.OrderSide.BUY, time_in_force=sdk.TimeInForce.GTC,
            limit_price=intent.limit_price, order_class=sdk.OrderClass.BRACKET,
            take_profit=sdk.TakeProfitRequest(limit_price=intent.take_profit),
            stop_loss=sdk.StopLossRequest(stop_price=intent.stop_loss),
            extended_hours=False, client_order_id=cid)

    def reconcile(self) -> list:
        """Read-only lookup of every unresolved intent by its exact client_order_id."""
        ids = [r[0] for r in self._db.execute(
            "SELECT intent_id FROM intents WHERE state IN (?, ?, ?, ?) ORDER BY rowid", ACTIVE)]
        return [self._reconcile_one(i) for i in ids]

    def _reconcile_one(self, intent_id) -> Outcome:
        row = self._row(intent_id)
        if row["state"] in ACTIVE:
            try:
                order = self._client.get_order_by_client_id(row["client_order_id"])
            except Exception:
                order = None
            if order is None:
                if row["state"] == "PREPARED":
                    self._set(intent_id, "UNCERTAIN", "no broker record after an interrupted submission")
            else:
                try:
                    state = self._judge(json.loads(row["intent_json"]), row["client_order_id"], order,
                                        row["broker_order_id"])
                except BrokerMismatch as exc:
                    raise self._halt(str(exc), BrokerMismatch) from None
                if state != row["state"]:
                    self._set(intent_id, state, f"broker status {_val(order.status)}", str(order.id))
        return self.status(intent_id)

    def _judge(self, intent, cid, order, stored_id, nested=False) -> str:
        bracket = intent["kind"] == "bracket"
        qty, limit = intent["qty"], intent["limit_price"]
        same = (getattr(order, "client_order_id", None) == cid
                and getattr(order, "symbol", None) == intent["symbol"]
                and _val(order.side) == ("buy" if bracket else "sell")
                and _num(order.qty) == qty and _num(order.limit_price) == limit
                and _val(order.time_in_force) == ("gtc" if bracket else "day")
                and (_val(getattr(order, "order_class", None)) == "bracket") is bracket
                and (getattr(order, "extended_hours", None) is True) is not bracket)
        oid = str(getattr(order, "id", None) or "")
        if not same or not oid or (stored_id is not None and oid != stored_id):
            raise self._halt("broker order differs from the persisted intent or stored broker id")
        status, filled = _val(order.status), _num(order.filled_qty)
        if filled > qty:
            raise self._halt("order overfilled")
        if status in PENDING:
            return "SUBMITTED"
        if status in ENDED:
            if filled == 0:
                return "ENDED_UNFILLED"
            raise self._halt(f"order {status} after a partial fill; protection unverified")
        if status != "filled" or filled != qty:
            raise self._halt(f"unrecognized order state {status}")
        avg = _num(order.filled_avg_price)
        if (avg > limit) if bracket else (avg < limit):
            raise self._halt("fill price outside the limit")
        if not bracket:
            return self._confirm_exit(intent)
        if not getattr(order, "legs", None) and not nested:
            try:
                full = self._client.get_order_by_id(order.id, filter=self.sdk.GetOrderByIdRequest(nested=True))
            except Exception:
                raise OrderUncertain("nested order lookup failed; state unchanged, nothing sent") from None
            return self._judge(intent, cid, full, oid, nested=True)
        return self._verify_protection(intent, order)

    def _verify_protection(self, intent, order) -> str:
        qty, symbol, legs = intent["qty"], intent["symbol"], list(getattr(order, "legs", None) or [])
        if len(legs) != 2 or any(
                getattr(x, "symbol", None) != symbol or _val(x.side) != "sell" or _num(x.qty) != qty
                or _val(x.time_in_force) != "gtc" for x in legs):
            raise self._halt("bracket protection missing or different")

        def match(kind, field, price):
            return [x for x in legs if _val(getattr(x, "type", None)) == kind
                    and _num(getattr(x, field, None)) == price]

        if (len(match("limit", "limit_price", intent["take_profit"])) != 1
                or len(match("stop", "stop_price", intent["stop_loss"])) != 1):
            raise self._halt("bracket protection at different prices")
        if any(_num(x.filled_qty) != 0 or _val(x.status) not in LEG_LIVE | LEG_WAIT for x in legs):
            return self._native_close(intent, order, legs)
        held = [p for p in self._client.get_all_positions() if p.symbol == symbol]
        if len(held) != 1 or _val(held[0].side) != "long" or _num(held[0].qty) != qty:
            raise self._halt("position does not match the filled entry")
        return "PROTECTED" if all(_val(x.status) in LEG_LIVE for x in legs) else "PROTECTION_PENDING"

    def _native_close(self, intent, order, legs) -> str:
        """Narrow case: one exact leg filled natively, sibling ended unfilled, account flat.

        Returns NATIVE_CLOSED (terminal, never PROTECTED), or PROTECTION_PENDING while the
        unfilled sibling is still pending. Read-only; everything else halts.
        """
        qty, parent = intent["qty"], str(getattr(order, "id", None) or "")
        done = [x for x in legs if _val(x.status) == "filled"]
        if qty != 1 or len(done) != 1:
            raise self._halt("bracket leg filled, canceled or replaced outside a native close")
        leg = done[0]
        other = legs[1] if legs[0] is leg else legs[0]
        ids = [str(getattr(x, "id", None) or "") for x in legs]
        price = _num(leg.filled_avg_price)
        target = _val(getattr(leg, "type", None)) == "limit"
        if (not parent or not all(ids) or len({parent, *ids}) != 3
                or any(str(getattr(x, "parent_order_id", None) or parent) != parent for x in legs)
                or any(getattr(x, k, None) for x in [order, *legs] for k in ("replaced_by", "replaces"))
                or _num(leg.filled_qty) != qty or _num(other.filled_qty) != 0
                or not (price >= intent["take_profit"] if target else price > 0)):
            raise self._halt("native close evidence differs from the original bracket")
        if _val(other.status) in LEG_LIVE | LEG_WAIT | {"pending_cancel"}:
            return "PROTECTION_PENDING"
        if _val(other.status) not in ("canceled", "expired"):
            raise self._halt("sibling leg not ended unfilled after a native fill")
        sdk = self.sdk
        if str(getattr(self._client.get_account(), "id", "")) != self._account:
            raise self._halt("broker account does not match the expected paper account")
        positions = list(self._client.get_all_positions())
        orders = list(self._client.get_orders(filter=sdk.GetOrdersRequest(
            status=sdk.QueryOrderStatus.OPEN, limit=MAX_ORDERS_SCAN, nested=False)))
        if positions or orders:
            raise self._halt("account not flat or open orders remain after a native close")
        return "NATIVE_CLOSED"

    def _confirm_exit(self, intent) -> str:
        """Independent reads after the sell fill; flat is reported only when confirmed."""
        symbol, sdk = intent["symbol"], self.sdk
        held = [p for p in self._client.get_all_positions() if p.symbol == symbol]
        orders = list(self._client.get_orders(filter=sdk.GetOrdersRequest(
            status=sdk.QueryOrderStatus.OPEN, limit=MAX_ORDERS_SCAN, nested=False)))
        if (len(orders) >= MAX_ORDERS_SCAN or any(o.symbol == symbol for o in orders) or len(held) > 1
                or (held and (_val(held[0].side) != "long" or _num(held[0].qty) < 1))):
            raise self._halt("position or open orders after the exit fill are unexpected")
        return "EXITED_HELD" if held else "EXITED_FLAT"
