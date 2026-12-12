Offline synthetic integration check
===================================

A small Python 3.11+ standard-library module. It takes an already verified
ranking record from a caller-supplied reader, validates it, selects a top N,
and evaluates a rank-weighted and an equal-weight static allocation on the
same seeded synthetic paths. It writes one deterministic, write-once receipt.

This is a synthetic integration check only: not two trading engines, not a
backtest of real data, not a forecast. It makes no profitability claim and no
claim of equivalence to any broker, agent or upstream component. No
performance threshold is applied.

It never uses the network, sockets, subprocesses, environment variables,
secrets, brokers, orders, market data, paid services, LLM or agent startup,
or imports from the application. Service cost is recorded as 0.

Attribution
-----------
Modified copy of HKUDS/Vibe-Trading (https://github.com/HKUDS/Vibe-Trading),
pinned at c7cd7c46a82762206e60f6db00f437e9456f9cdd. The upstream MIT LICENSE,
NOTICE and all third-party notices are preserved unchanged. This work is
modified and is not affiliated with or endorsed by the upstream authors.

The only upstream code used is breakeven_fee_bps from
agent/src/projects/evidence_models.py, loaded by fixed path with
runpy.run_path (no package import) only after its sha256 equals
3633c0909ede3698addd7200a94b580b481f3207a42c692dacaaac1bd6d5f9c6. Drift writes
HALT. Its value (trades=1, position_size=exposure) is a separate sensitivity
metric, not part of the primary comparison.

Fixed rules
-----------
- N 2..10; total exposure at most 60%; single name at most 40%; no leverage;
  checked before evaluation for both allocations.
- 5 bp per side at entry and exit, identical for both allocations.
- Primary comparison: net total return, rank-weighted minus equal-weight.
  Also reported: max drawdown including costs, exposure, symbol count.
- Input: canonical lower-case uuid4 run_id matching the record; cutoff at or
  after completion and at most 24 hours later; unique header; every row the
  header width; symbols trimmed, upper-cased, distinct, 1-5 ASCII letters with
  optional .X suffix; scores plain decimals 0..100. One bad row rejects the
  run. Top N by score descending, then ticker.

Reader API
----------
With offline_trial on sys.path:

    from trial import run_trial, verify_run
    receipt = run_trial(read_run_id, runs_root, run_id, output_root,
                        seed=7, top_n=5, cutoff_utc=cutoff,
                        ticker_col="Ticker", score_col="Score")
    verify_run(output_root, run_id, read_run_id, runs_root)

read_run_id(runs_root, run_id) returns an object with run_id,
completed_at_utc (aware UTC), header, rows and results_bytes, and is trusted
to have checked digest, schema, counts and completion. Raw rows are never
saved; only digests and the selected symbols and scores are written.

Output root
-----------
One evaluator per private output root: HALT and runs/RUN_ID/ holding
results.json, receipt.json and timing.json. The run directory is claimed by
exclusive mkdir before any work, so a repeated run id is refused whether the
earlier attempt completed or not, including after restart. Files are never
overwritten. Limit breaches, helper drift, identity mismatch and failed
verification write HALT; remove it only by hand after review. Rejected input
does not halt but consumes the run id. timing.json holds nondeterministic
monotonic durations and is not hashed.

Demo and tests
--------------
From the repository root, with a directory that does not yet exist:

    python offline_trial/trial.py --out offline_trial/out/demo1
    python -m unittest discover -s offline_trial -p "test_*.py" -v

Tests use synthetic rows only. Outputs are ignored by offline_trial/.gitignore.
