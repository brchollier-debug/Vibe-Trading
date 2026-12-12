"""Read-only offline audit of observed rounded holdings for a verified trial run.

    import replay_audit, trial
    summary = replay_audit.audit_replay(
        output_root, run_id, trial.demo_reader, runs_root,
        initial_cash="10000",
        holdings=[("AAA", "5", "400"), ("BBB", "5", "400"), ("CCC", "5", "400")])

holdings are already observed static (ticker, quantity, reference_mark) tuples,
one per selected ticker, in any order. Numbers must be int or plain base-ten
str (1-15 integer digits, optional 1-12 fraction digits, positive). Floats,
booleans, signs, exponents and whitespace are rejected. Arithmetic is exact
(Fraction), with no epsilon. Gross = sum(quantity * reference_mark), entry
values before fees. Gross must not exceed initial_cash times the configured
exposure or trial.MAX_TOTAL_EXPOSURE. Each name must not exceed
trial.MAX_SINGLE_NAME. The selection count must be 2..10.

Returns {"status": "ok", "count", "tickers", "gross", "ratio", "limit"}, with
Fraction values. An existing HALT raises trial.RunRefused before anything is
read. Any other failure (verification, digest, input, limit) persists HALT
via trial._halt and raises trial.HaltError. This is an audit only, not
authority. It never changes holdings, receipts or results, and it writes
nothing except HALT.
"""
import hashlib
import hmac
import json
import math
import re
from fractions import Fraction
from pathlib import Path

import trial

_NUM = re.compile(r"[0-9]{1,15}(?:\.[0-9]{1,12})?")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class _Breach(Exception):
    pass


def _num(value):
    if type(value) is int:
        value = str(value)
    if type(value) is not str or not _NUM.fullmatch(value):
        raise ValueError("malformed number")
    out = Fraction(value)
    if out <= 0:
        raise ValueError("non-positive number")
    return out


def _cfg(value):
    if type(value) is float and math.isfinite(value):
        value = repr(value)
    return _num(value)


def _reject(_name):
    raise ValueError("non-finite JSON constant")


def _digest_ok(raw, recorded):
    if isinstance(recorded, dict):
        recorded = recorded.get("sha256")
    if not isinstance(recorded, str):
        return False
    recorded = recorded.removeprefix("sha256:").lower()
    return hmac.compare_digest(recorded, hashlib.sha256(raw).hexdigest())


def _assess(output_root, run_id, read_run_id, runs_root, initial_cash, holdings):
    if not callable(read_run_id):
        raise ValueError("trusted reader required")
    if type(run_id) is not str or not _ID.fullmatch(run_id):
        raise ValueError("bad run id")
    receipt = trial.verify_run(output_root, run_id, read_run_id, runs_root)
    raw = (Path(output_root) / "runs" / run_id / "results.json").read_bytes()
    if not _digest_ok(raw, receipt["outputs"]["results.json"]):
        raise ValueError("results digest mismatch")
    selection = json.loads(raw.decode("utf-8"), parse_constant=_reject)["selection"]
    top_n = receipt["config"]["top_n"]
    if type(selection) is not list or type(top_n) is not int:
        raise ValueError("malformed selection")
    if not 2 <= len(selection) == top_n <= 10:
        raise ValueError("selection count out of range")
    tickers, prev = [], None
    for row in selection:
        if (type(row) is not dict or type(row.get("ticker")) is not str
                or type(row.get("rank")) is not int or "score" not in row
                or (prev is not None and row["rank"] <= prev)):
            raise ValueError("malformed selection")
        prev = row["rank"]
        tickers.append(row["ticker"])
    if len(set(tickers)) != len(tickers):
        raise ValueError("duplicate selection")
    if type(holdings) not in (list, tuple):
        raise ValueError("holdings must be a list")
    values = {}
    for row in holdings:
        if type(row) is not tuple or len(row) != 3 or type(row[0]) is not str or row[0] in values:
            raise ValueError("bad holding")
        values[row[0]] = _num(row[1]) * _num(row[2])
    if set(values) != set(tickers):
        raise ValueError("holdings do not match selection")
    cash = _num(initial_cash)
    cap = min(_cfg(receipt["config"]["exposure"]), _cfg(trial.MAX_TOTAL_EXPOSURE))
    single = _cfg(trial.MAX_SINGLE_NAME)
    gross = sum(values.values(), Fraction(0))
    if gross > cash * cap or any(v > cash * single for v in values.values()):
        raise _Breach("limit breach")
    return {"status": "ok", "count": len(tickers), "tickers": tuple(tickers),
            "gross": gross, "ratio": gross / cash, "limit": cap}


def audit_replay(output_root, run_id, read_run_id, runs_root, *, initial_cash, holdings):
    if Path(trial.halt_path(output_root)).exists():
        raise trial.RunRefused("halted")
    try:
        return _assess(output_root, run_id, read_run_id, runs_root, initial_cash, holdings)
    except trial.HaltError:
        raise
    except _Breach:
        raise trial._halt(output_root, "replay audit limit breach")
    except Exception:
        raise trial._halt(output_root, "replay audit verification failed")
