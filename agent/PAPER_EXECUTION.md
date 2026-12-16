Alpaca PAPER execution boundary
===============================

agent/src/trading/paper_execution.py turns one upstream, already risk-approved
intent into at most one Alpaca PAPER order. It is deterministic, standard
library only, and loads the existing connector and alpaca-py lazily. It needs
no AI, agent, GitHub or network access to import or test. It does not change
the existing operator, service, profiles or connector.

Safety posture
--------------
- Disarmed by default (armed=False). Nothing starts on import; there is no
  CLI, scheduler or background loop.
- PAPER only: the config must have is_paper exactly True, checked before the
  connector's _trading_client(cfg) is called, and the client must report the
  paper endpoint. Otherwise LiveRefused plus a durable HALT. No live fallback.
- The only order transport is client.submit_order with order_data set to a
  real alpaca-py LimitOrderRequest. The other client calls are read-only:
  get_account, get_all_positions, get_orders, get_order_by_client_id and
  get_order_by_id.
- The caller supplies explicit fresh Quote and Session snapshots and now_utc.
  Stale, future, wrong-session, wide-spread or out-of-band prices are rejected.

Supported orders
----------------
1. BracketEntry: a long limit buy, GTC, order_class bracket, with take_profit
   and stop_loss, stop < limit < take profit, regular session only.
   Checks: qty bounds, risk to stop, notional, gross exposure (positions plus
   open limit buys), buying power, no existing position or open order in
   the symbol.
2. ExtendedExit: one share, limit sell, DAY, extended_hours=True, extended
   session only, gated as its own intent type. It needs a long position with
   at least one available share and no open order in the symbol (no oversell).
   An extended-hours buy cannot be expressed, because every new entry must be
   bracket-protected.

Lifecycle and durability
------------------------
SQLite stores the immutable intent JSON, its digest and client_order_id
(pe- plus intent_id) as PREPARED and commits before submission. Triggers
block edits and deletes of intents and events. States: PREPARED, UNCERTAIN,
SUBMITTED, PROTECTION_PENDING, then PROTECTED, EXITED_FLAT, EXITED_HELD or
ENDED_UNFILLED.

A known intent_id is never resubmitted. The same terms only reconcile; different
terms halt (ConflictingIntent). An exception during submission records UNCERTAIN.
reconcile() looks orders up by exact client_order_id, including after restart.
While any intent is PREPARED, UNCERTAIN, SUBMITTED or PROTECTION_PENDING,
nothing new is sent.

Success requires the actual broker record: a filled bracket needs the full
quantity at or inside the limit and a stable broker id. If the client-id
lookup has no legs, the order is read once more by broker id with
nested=True and its identity and terms are revalidated. It then needs exactly
two GTC sell legs in the symbol at the approved prices, none filled,
canceled or replaced, and a matching long position. PROTECTED requires both
legs to report status new; a held, accepted or pending_new leg gives
PROTECTION_PENDING, which is not verified protection and blocks new orders.
A filled exit needs one share at or above the limit, then fresh reads of
positions and open orders: EXITED_FLAT only when no position and no open
order remain in the symbol, EXITED_HELD when a long position remains.
Account mismatch, a changed broker id, conflicting intent, missing or different
protection, overfill, partial fill then cancel, an unrecognized status or
malformed data each write a durable HALT. Only a human clears it, after review.

Usage
-----
    ex = PaperExecutor(db_path, paper_cfg, expected_account_id, limits, armed=True)
    outcome = ex.submit(intent, quote, session, now_utc)
    ex.reconcile()

Tests
-----
    python -m unittest agent/tests/test_paper_execution.py -v

Fake clients and synthetic data only; socket creation is blocked in one test.
The real alpaca-py model test runs only when alpaca-py is installed and makes
no network call.

Limitations
-----------
- Not exercised against Alpaca. It assumes alpaca-py exposes client._base_url,
  Order.type, Order.legs and leg filled_qty, and that get_order_by_id with
  nested=True returns bracket legs. If any differs, it fails closed by
  refusing or halting. Verify
  in a separately authorized PAPER session.
- One in-flight order per database. A pending or uncertain order blocks every
  new submission. There is no cancel, replace, close or archive path.
- An order with no broker record stays UNCERTAIN forever. A human decides.
- A bracket leg that fills before reconcile causes a halt for review.
- Alpaca may report the stop leg as held while the take-profit leg works.
  Such an entry stays PROTECTION_PENDING and blocks new orders until a human
  reviews it; it is never reported as verified protection.
- A failed nested lookup raises OrderUncertain and changes nothing. A later
  explicit reconcile() reads again; no order is ever resent.
- Shares held by open bracket legs are unavailable, so ExtendedExit refuses
  them. Session hours, holidays and quotes come from the caller.
- It does not recompute upstream strategy or risk approval. It enforces only
  its own limits, and it makes no profitability or equivalence claim.
- One process per SQLite file. Keep the file local and out of version control.
