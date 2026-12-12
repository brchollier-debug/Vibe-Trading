"""Offline synthetic integration check. Python 3.11+ standard library only.

Validates a ranking record from a trusted caller-supplied reader, selects a
top N and compares rank-weighted and equal-weight static allocations on the
same seeded synthetic paths. Not trading engines, not forecasts. No network,
sockets, subprocesses, environment, secrets, brokers, orders, market data,
paid services or application imports.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import runpy
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

UPSTREAM_PIN = "c7cd7c46a82762206e60f6db00f437e9456f9cdd"
TRIAL_PATH = Path(__file__).resolve()
HELPER_PATH = TRIAL_PATH.parent.parent / "agent" / "src" / "projects" / "evidence_models.py"
HELPER_SHA256 = "3633c0909ede3698addd7200a94b580b481f3207a42c692dacaaac1bd6d5f9c6"
SCHEMA = "offline-trial-receipt/1"
LABEL = "synthetic integration check; not trading engines; not forecasts"
MIN_N, MAX_N = 2, 10
MAX_TOTAL_EXPOSURE = 0.60
MAX_SINGLE_NAME = 0.40
COST_BPS_PER_SIDE = 5.0
MAX_AGE = timedelta(hours=24)
MAX_STEPS = 2520
EPS = 1e-12
SYMBOL_RE = re.compile(r"[A-Z]{1,5}(\.[A-Z])?")
SCORE_RE = re.compile(r"[0-9]{1,3}(\.[0-9]{1,12})?")


class TrialError(Exception):
    """Run refused. Nothing is retried or resumed."""


class InputRejected(TrialError):
    """Input failed validation; a claimed run id stays consumed."""


class RunRefused(TrialError):
    """HALT present or run id already claimed."""


class LimitBreach(TrialError):
    """A fixed cap was breached."""


class VerificationFailed(TrialError):
    """An integrity check failed."""


class HaltError(TrialError):
    """A durable HALT marker exists; clear it by hand after review."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canon(obj) -> bytes:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return (text + "\n").encode("ascii")


def _r(value) -> float:
    return round(float(value), 10) + 0.0


def _fsync_dir(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_new(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _write_once(path: Path, data: bytes) -> None:
    """Exclusive temp file, fsync, then hard link; never overwrites."""
    tmp = path.with_name(path.name + ".partial")
    _write_new(tmp, data)
    os.link(tmp, path)
    os.unlink(tmp)
    _fsync_dir(path.parent)


def halt_path(output_root) -> Path:
    return Path(output_root) / "HALT"


def _halt(output_root, reason: str) -> HaltError:
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    try:
        _write_new(halt_path(root), (reason + "\n").encode("utf-8", "replace"))
        _fsync_dir(root)
    except FileExistsError:
        pass
    return HaltError(reason)


def load_helper(path=None, expected=None):
    """Load breakeven_fee_bps by fixed path after a sha256 check; no package import."""
    path = Path(HELPER_PATH if path is None else path)
    expected = HELPER_SHA256 if expected is None else expected

    def digest() -> str:
        try:
            return _sha256(path.read_bytes())
        except OSError as exc:
            raise TrialError(f"helper unreadable: {type(exc).__name__}") from None

    if digest() != expected:
        raise TrialError("helper digest drift")
    namespace = runpy.run_path(str(path), run_name="offline_trial_upstream_helper")
    if digest() != expected:
        raise TrialError("helper changed while loading")
    func = namespace.get("breakeven_fee_bps")
    if not callable(func):
        raise TrialError("helper function missing")
    return func


def _check_run_id(run_id) -> str:
    try:
        ok = isinstance(run_id, str) and str(uuid.UUID(run_id)) == run_id and uuid.UUID(run_id).version == 4
    except ValueError:
        ok = False
    if not ok:
        raise InputRejected("run_id must be a canonical lower-case uuid4")
    return run_id


def _utc(value, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise InputRejected(f"{name} must be an aware UTC datetime")
    return value.astimezone(timezone.utc)


def make_config(*, seed, top_n, cutoff_utc, exposure=MAX_TOTAL_EXPOSURE, steps=20,
                ticker_col="Ticker", score_col="Score") -> dict:
    if type(seed) is not int or not 0 <= seed < 2**63:
        raise InputRejected("seed must be an int in [0, 2**63)")
    if type(steps) is not int or not 1 <= steps <= MAX_STEPS:
        raise InputRejected("steps out of range")
    if not (isinstance(ticker_col, str) and isinstance(score_col, str)
            and ticker_col and score_col and ticker_col != score_col):
        raise InputRejected("ticker and score columns must be distinct names")
    cutoff = _utc(cutoff_utc, "cutoff_utc")
    if type(top_n) is not int or not MIN_N <= top_n <= MAX_N:
        raise LimitBreach(f"top_n must be {MIN_N}..{MAX_N}")
    if type(exposure) not in (int, float) or not math.isfinite(exposure) or not 0 < exposure <= MAX_TOTAL_EXPOSURE:
        raise LimitBreach("exposure must be in (0, 0.60]")
    return {"cost_bps_per_side": COST_BPS_PER_SIDE, "cutoff_utc": cutoff.isoformat(),
            "exposure": float(exposure), "max_n": MAX_N, "max_single_name": MAX_SINGLE_NAME,
            "max_total_exposure": MAX_TOTAL_EXPOSURE, "min_n": MIN_N, "score_col": score_col,
            "seed": seed, "steps": steps, "ticker_col": ticker_col, "top_n": top_n}


def validate_record(record, run_id: str, config: dict) -> list:
    """Validate every row; return (ticker, score) sorted by score desc, then ticker."""
    if getattr(record, "run_id", None) != run_id:
        raise VerificationFailed("reader returned a different run id")
    completed = _utc(getattr(record, "completed_at_utc", None), "completed_at_utc")
    cutoff = datetime.fromisoformat(config["cutoff_utc"])
    if cutoff < completed:
        raise InputRejected("cutoff precedes completion")
    if cutoff - completed > MAX_AGE:
        raise InputRejected("record older than 24 hours at cutoff")
    header, rows = getattr(record, "header", None), getattr(record, "rows", None)
    if not isinstance(getattr(record, "results_bytes", None), bytes):
        raise InputRejected("results_bytes must be bytes")
    if not (isinstance(header, tuple) and all(isinstance(h, str) for h in header)
            and len(set(header)) == len(header)):
        raise InputRejected("header must be a tuple of unique strings")
    if config["ticker_col"] not in header or config["score_col"] not in header:
        raise InputRejected("ticker or score column missing")
    t_idx, s_idx = header.index(config["ticker_col"]), header.index(config["score_col"])
    if not isinstance(rows, tuple) or not rows:
        raise InputRejected("no rows")
    seen, out = set(), []
    for n, row in enumerate(rows):
        if not (isinstance(row, tuple) and len(row) == len(header) and all(isinstance(c, str) for c in row)):
            raise InputRejected(f"row {n}: wrong shape")
        cell, raw = row[t_idx].strip(), row[s_idx].strip()
        symbol = cell.upper() if cell.isascii() else ""
        if not SYMBOL_RE.fullmatch(symbol) or symbol in seen:
            raise InputRejected(f"row {n}: invalid or repeated symbol")
        if not SCORE_RE.fullmatch(raw) or not 0.0 <= float(raw) <= 100.0:
            raise InputRejected(f"row {n}: score must be a plain decimal 0..100")
        seen.add(symbol)
        out.append((symbol, float(raw)))
    if len(out) < config["top_n"]:
        raise InputRejected("fewer valid rows than top_n")
    return sorted(out, key=lambda item: (-item[1], item[0]))


def _input_digest(validated: list) -> str:
    return _sha256(_canon([[t, s] for t, s in validated]))


def build_weights(selection: list, exposure: float) -> dict:
    """Rank-weighted and equal-weight allocations; fixed caps checked before evaluation."""
    tickers = [t for t, _ in selection]
    n = len(tickers)
    raw = [n - i for i in range(n)]
    allocations = {"rank_weighted": {t: exposure * r / sum(raw) for t, r in zip(tickers, raw)},
                   "equal_weight": {t: exposure / n for t in tickers}}
    for name, weights in allocations.items():
        if (not MIN_N <= len(weights) <= MAX_N or min(weights.values()) < 0
                or max(weights.values()) > MAX_SINGLE_NAME + EPS
                or sum(weights.values()) > MAX_TOTAL_EXPOSURE + EPS):
            raise LimitBreach(f"{name} breaches fixed caps")
    return allocations


def synthetic_paths(seed: int, tickers: list, steps: int) -> dict:
    paths = {}
    for ticker in tickers:
        rng = random.Random(f"offline-trial:{seed}:{ticker}")
        level, series = 1.0, [1.0]
        for _ in range(steps):
            level *= math.exp(rng.gauss(0.0, 0.01))
            series.append(level)
        paths[ticker] = series
    return paths


def portfolio_metrics(weights: dict, paths: dict, cost: float) -> dict:
    """Static hold; cost charged per side at entry and exit; drawdown includes costs."""
    exposure = sum(weights.values())
    steps = len(next(iter(paths.values()))) - 1
    cash = 1.0 - exposure - cost * exposure
    equity, positions = [1.0], 0.0
    for k in range(steps + 1):
        positions = sum(w * paths[t][k] / paths[t][0] for t, w in weights.items())
        value = cash + positions
        if k == steps:
            value -= cost * positions
        equity.append(value)
    peak, drawdown = equity[0], 0.0
    for value in equity:
        peak = max(peak, value)
        drawdown = max(drawdown, (peak - value) / peak)
    return {"exposure": exposure, "symbol_count": len(weights),
            "gross_return": positions + (1.0 - exposure) - 1.0,
            "net_return": equity[-1] - 1.0, "max_drawdown": drawdown}


def evaluate(selection: list, config: dict, breakeven) -> dict:
    tickers = [t for t, _ in selection]
    paths = synthetic_paths(config["seed"], tickers, config["steps"])
    cost = config["cost_bps_per_side"] / 10000.0
    portfolios, nets = {}, {}
    for name, weights in build_weights(selection, config["exposure"]).items():
        m = portfolio_metrics(weights, paths, cost)
        be = breakeven(gross_return=m["gross_return"], trades=1, position_size=m["exposure"])
        if be is not None and not (isinstance(be, (int, float)) and math.isfinite(be)):
            raise VerificationFailed("helper returned a non-finite value")
        nets[name] = m["net_return"]
        portfolios[name] = {k: (v if k == "symbol_count" else _r(v)) for k, v in m.items()}
        portfolios[name]["breakeven_fee_bps"] = None if be is None else _r(be)
        portfolios[name]["weights"] = {t: _r(w) for t, w in weights.items()}
    return {"label": LABEL, "portfolios": portfolios,
            "primary_net_return_diff_rank_minus_equal": _r(nets["rank_weighted"] - nets["equal_weight"]),
            "selection": [{"rank": i + 1, "score": s, "ticker": t} for i, (t, s) in enumerate(selection)],
            "service_cost_usd": 0}


def run_trial(read_run_id, runs_root, run_id, output_root, **params) -> dict:
    """One evaluation. params: seed, top_n, cutoff_utc, exposure, steps, ticker_col, score_col."""
    root = Path(output_root)
    if halt_path(root).exists():
        raise RunRefused("HALT marker present; clear it by hand after review")
    _check_run_id(run_id)
    try:
        config = make_config(**params)
    except LimitBreach as exc:
        raise _halt(root, f"limit: {exc}") from None
    try:
        breakeven = load_helper()
    except TrialError as exc:
        raise _halt(root, f"helper: {exc}") from None
    trial_sha = _sha256(TRIAL_PATH.read_bytes())
    run_dir = root / "runs" / run_id
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        run_dir.mkdir()
    except FileExistsError:
        raise RunRefused("run id already claimed (completed or partial)") from None
    timing, mark = {}, time.monotonic()
    try:
        record = read_run_id(runs_root, run_id)
    except Exception as exc:
        raise InputRejected(f"reader failed: {type(exc).__name__}") from None
    try:
        validated = validate_record(record, run_id, config)
        timing["read_validate_s"], mark = time.monotonic() - mark, time.monotonic()
        results = evaluate(validated[: config["top_n"]], config, breakeven)
    except (LimitBreach, VerificationFailed) as exc:
        raise _halt(root, f"{type(exc).__name__}: {exc}") from None
    timing["evaluate_s"], mark = time.monotonic() - mark, time.monotonic()
    results_bytes = _canon(results)
    _write_once(run_dir / "results.json", results_bytes)
    receipt = {"config": config, "config_sha256": _sha256(_canon(config)),
               "helper_sha256": HELPER_SHA256, "input_sha256": _input_digest(validated),
               "label": LABEL, "outputs": {"results.json": _sha256(results_bytes)},
               "run_id": run_id, "schema": SCHEMA, "service_cost_usd": 0,
               "source_completed_at_utc": record.completed_at_utc.astimezone(timezone.utc).isoformat(),
               "source_results_sha256": _sha256(record.results_bytes), "status": "COMPLETED",
               "trial_sha256": trial_sha, "upstream_pin": UPSTREAM_PIN}
    _write_once(run_dir / "receipt.json", _canon(receipt))
    verified = verify_run(root, run_id)
    timing["write_verify_s"] = time.monotonic() - mark
    telemetry = {"monotonic_s": {k: round(v, 6) for k, v in timing.items()},
                 "note": "nondeterministic; not hashed; not part of the receipt",
                 "python": sys.version.split()[0]}
    _write_once(run_dir / "timing.json", _canon(telemetry))
    return verified


def _verify(root: Path, run_id: str, reader, runs_root) -> dict:
    run_dir = root / "runs" / run_id
    try:
        raw = (run_dir / "receipt.json").read_bytes()
        receipt = json.loads(raw.decode("ascii"))
        canonical = _canon(receipt) == raw
    except (OSError, ValueError, RecursionError) as exc:
        raise VerificationFailed(f"receipt missing, partial or non-finite: {type(exc).__name__}") from None
    keys = {"config", "config_sha256", "helper_sha256", "input_sha256", "label", "outputs", "run_id",
            "schema", "service_cost_usd", "source_completed_at_utc", "source_results_sha256", "status",
            "trial_sha256", "upstream_pin"}
    if not canonical or not isinstance(receipt, dict) or set(receipt) != keys:
        raise VerificationFailed("receipt not canonical or wrong field set")
    expected = {"schema": SCHEMA, "status": "COMPLETED", "label": LABEL, "upstream_pin": UPSTREAM_PIN,
                "helper_sha256": HELPER_SHA256, "run_id": run_id, "service_cost_usd": 0,
                "trial_sha256": _sha256(TRIAL_PATH.read_bytes())}
    for key, value in expected.items():
        if type(receipt[key]) is not type(value) or receipt[key] != value:
            raise VerificationFailed(f"{key} mismatch")
    config, outputs = receipt["config"], receipt["outputs"]
    if not isinstance(outputs, dict) or set(outputs) != {"results.json"}:
        raise VerificationFailed("unexpected outputs")
    digests = [receipt["config_sha256"], receipt["input_sha256"],
               receipt["source_results_sha256"], outputs["results.json"]]
    if not all(isinstance(d, str) and re.fullmatch(r"[0-9a-f]{64}", d) for d in digests):
        raise VerificationFailed("malformed sha256")
    if not isinstance(config, dict) or receipt["config_sha256"] != _sha256(_canon(config)):
        raise VerificationFailed("config digest mismatch")
    try:
        cutoff = datetime.fromisoformat(config["cutoff_utc"])
        rebuilt = make_config(seed=config["seed"], top_n=config["top_n"], cutoff_utc=cutoff,
                              exposure=config["exposure"], steps=config["steps"],
                              ticker_col=config["ticker_col"], score_col=config["score_col"])
        done = _utc(datetime.fromisoformat(receipt["source_completed_at_utc"]), "source_completed_at_utc")
    except (KeyError, TypeError, ValueError, TrialError) as exc:
        raise VerificationFailed(f"config or source time invalid: {type(exc).__name__}") from None
    if _canon(rebuilt) != _canon(config):
        raise VerificationFailed("config differs from fixed limits")
    if done.isoformat() != receipt["source_completed_at_utc"] or not done <= cutoff <= done + MAX_AGE:
        raise VerificationFailed("source time not canonical or outside window")
    try:
        if _sha256((run_dir / "results.json").read_bytes()) != outputs["results.json"]:
            raise VerificationFailed("results altered")
        if any(p.name.endswith(".partial") for p in run_dir.iterdir()):
            raise VerificationFailed("partial file present")
    except OSError as exc:
        raise VerificationFailed(f"output unreadable: {type(exc).__name__}") from None
    if reader is not None:
        try:
            record = reader(runs_root, run_id)
            validated = validate_record(record, run_id, config)
            again = [_utc(record.completed_at_utc, "completed_at_utc").isoformat(),
                     _input_digest(validated), _sha256(record.results_bytes),
                     _sha256(_canon(evaluate(validated[: config["top_n"]], config, load_helper())))]
        except Exception as exc:
            raise VerificationFailed(f"recompute failed: {type(exc).__name__}") from None
        if again != [receipt["source_completed_at_utc"], receipt["input_sha256"],
                     receipt["source_results_sha256"], outputs["results.json"]]:
            raise VerificationFailed("recomputed source time or digests differ")
    return receipt


def verify_run(output_root, run_id, read_run_id=None, runs_root=None) -> dict:
    """Check fields, fixed limits, source window and digests; only a reader proves source identity."""
    root = Path(output_root)
    _check_run_id(run_id)
    try:
        return _verify(root, run_id, read_run_id, runs_root)
    except VerificationFailed as exc:
        raise _halt(root, f"verification: {exc}") from None
    except Exception as exc:
        raise _halt(root, f"verification: unexpected {type(exc).__name__}") from None


DEMO_RUN_ID = "3f1b6c1e-8a4d-4c2e-9b7a-5d0e2f4a6c81"
DEMO_DONE = datetime(2026, 1, 5, 21, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class DemoRecord:
    run_id: str
    completed_at_utc: datetime
    header: tuple
    rows: tuple
    results_bytes: bytes


def demo_reader(runs_root, run_id) -> DemoRecord:
    """Public synthetic fixture; reads nothing."""
    rows = (("AAA", "91.5", "synthetic"), ("BBB", "88", "synthetic"), ("CCC", "88", "synthetic"),
            ("DDD", "72.25", "synthetic"), ("EEE", "60", "synthetic"), ("FFF", "15", "synthetic"))
    return DemoRecord(DEMO_RUN_ID, DEMO_DONE, ("Ticker", "Score", "Note"), rows, b"synthetic demo fixture\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Offline synthetic integration check (demo fixture only).")
    parser.add_argument("--out", required=True, help="new local directory; must not exist")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--top-n", type=int, default=3)
    args = parser.parse_args(argv)
    out = Path(args.out)
    try:
        out.mkdir(parents=True)
    except OSError as exc:
        print(f"refused: output directory unusable ({type(exc).__name__})", file=sys.stderr)
        return 2
    try:
        receipt = run_trial(demo_reader, out, DEMO_RUN_ID, out, seed=args.seed, top_n=args.top_n,
                            cutoff_utc=DEMO_DONE + timedelta(hours=1))
    except TrialError as exc:
        print(f"refused: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"label": LABEL, "outputs": receipt["outputs"], "run_id": DEMO_RUN_ID}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
