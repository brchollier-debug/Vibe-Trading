Native bracket close recognition
================================

A filled one-share bracket entry can end when the broker fills its target
or stop leg and cancels the other leg. Earlier, _verify_protection halted
permanently in that valid case. Now a filled entry whose legs are no longer
both open is checked by _native_close, which only reads.

NATIVE_CLOSED (terminal, not in ACTIVE, never reported as PROTECTED) requires
all of:
- an original one-share bracket with exactly two legs, both in the symbol,
  sell, GTC, the original quantity and the exact target and stop prices;
- non-empty leg ids, distinct from each other and from the parent id; any
  parent_order_id equal to the parent; no replaced_by or replaces link on
  the parent or either leg;
- exactly one leg filled for the full quantity: the target at or above its
  limit, or the stop at a positive price;
- the other leg canceled or expired with zero filled;
- the broker account equal to the expected paper account, and the whole
  account holding zero positions and zero open orders.

If the filled leg passes these checks but the unfilled sibling is still new,
held, accepted, pending_new or pending_cancel, the state stays
PROTECTION_PENDING. It still blocks new orders, and a later explicit
reconcile() decides. Everything else halts as before, including canceled
protection that never filled, both legs filled, a partial leg, a
replacement, a fill price out of range, a remaining position or open order,
and an account mismatch.

The parent's identity, terms, stored broker id and fill are checked first, as
before. There is no new broker write, no cancel, close or retry, and the same
intent is never resent. Recognising NATIVE_CLOSED downstream is the caller's
job.

Limitations: not exercised against the broker. Field names follow the
existing alpaca-py assumptions; a missing or different field refuses or
halts. Any unrelated activity in the same paper account halts the close
check.
