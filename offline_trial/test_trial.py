"""Synthetic-only unittest suite for the offline trial (standard library)."""
from __future__ import annotations

import ast
import builtins
import contextlib
import io
import json
import math
import socket
import sys
import tempfile
import unittest
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import trial  # noqa: E402

RUN_ID = "0b6f2a4e-7c1d-4e8f-a2b3-c4d5e6f7a8b9"
OTHER_ID = "5d2c9e10-3b4a-4f6e-8d7c-1a2b3c4d5e6f"
DONE = datetime(2026, 1, 5, 21, 0, tzinfo=timezone.utc)
CUTOFF = DONE + timedelta(hours=2)
HEADER = ("Ticker", "Score", "Note")
ROWS = (("aaa", "90", "x"), ("BBB", "75.5", "x"), ("CCC", "75.5", "x"), ("DDD", "40", "x"), ("EEE", "10", "x"))
ALLOWED = {"__future__", "argparse", "hashlib", "json", "math", "os", "random", "re", "runpy",
           "sys", "time", "uuid", "dataclasses", "datetime", "pathlib"}
FORBIDDEN = {"socket", "ssl", "http", "urllib", "subprocess", "requests", "agent", "src",
             "trading", "alpaca", "ftplib", "smtplib"}


@dataclass(frozen=True)
class Rec:
    run_id: str = RUN_ID
    completed_at_utc: datetime = DONE
    header: tuple = HEADER
    rows: tuple = ROWS
    results_bytes: bytes = b"synthetic fixture\n"


def reader(**changes):
    record = replace(Rec(), **changes)
    return lambda runs_root, run_id: record


def imports_of(path):
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add("." if node.level else node.module.split(".")[0])
    return names


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "out"
        self.count = 0

    def fresh(self):
        self.count += 1
        return self.base / f"r{self.count}"

    def run_trial(self, root=None, read=None, run_id=RUN_ID, **kw):
        args = {"seed": 11, "top_n": 3, "cutoff_utc": CUTOFF}
        args.update(kw)
        return trial.run_trial(read or reader(), "unused", run_id, root or self.root, **args)

    def files(self, root=None):
        return (root or self.root) / "runs" / RUN_ID

    def results(self, root=None):
        return json.loads((self.files(root) / "results.json").read_bytes())

    def halted(self, root=None):
        return trial.halt_path(root or self.root).exists()

    def rejected(self, exc=trial.InputRejected, **kw):
        root = self.fresh()
        with self.assertRaises(exc):
            self.run_trial(root=root, **kw)
        return root


class ValidRunTests(Base):
    def test_deterministic_receipt_and_results(self):
        a, b = self.fresh(), self.fresh()
        receipt = self.run_trial(root=a)
        self.run_trial(root=b)
        for name in ("receipt.json", "results.json"):
            self.assertEqual((self.files(a) / name).read_bytes(), (self.files(b) / name).read_bytes())
        self.assertEqual(receipt["status"], "COMPLETED")
        self.assertEqual(receipt["upstream_pin"], trial.UPSTREAM_PIN)

    def test_changed_seed_changes_output(self):
        ra = self.run_trial(root=self.fresh(), seed=11)
        rb = self.run_trial(root=self.fresh(), seed=12)
        self.assertNotEqual(ra["outputs"], rb["outputs"])
        self.assertNotEqual(ra["config_sha256"], rb["config_sha256"])
        self.assertEqual(ra["input_sha256"], rb["input_sha256"])

    def test_top_n_ties_break_by_ticker(self):
        self.run_trial(top_n=3)
        self.assertEqual([s["ticker"] for s in self.results()["selection"]], ["AAA", "BBB", "CCC"])
        root = self.fresh()
        self.run_trial(root=root, top_n=2)
        self.assertEqual([s["ticker"] for s in self.results(root)["selection"]], ["AAA", "BBB"])

    def test_custom_columns(self):
        read = reader(header=("Symbol", "Value"), rows=(("XYZ", "5"), ("ABC", "5"), ("BRK.B", "99")))
        self.run_trial(read=read, top_n=2, ticker_col="Symbol", score_col="Value")
        self.assertEqual([s["ticker"] for s in self.results()["selection"]], ["BRK.B", "ABC"])

    def test_boundary_cutoffs_accepted(self):
        for cutoff in (DONE, DONE + trial.MAX_AGE):
            self.run_trial(root=self.fresh(), cutoff_utc=cutoff)

    def test_timing_is_separate(self):
        receipt = self.run_trial()
        self.assertIn("monotonic_s", json.loads((self.files() / "timing.json").read_bytes()))
        self.assertEqual(set(receipt["outputs"]), {"results.json"})
        self.assertNotIn(b"monotonic", (self.files() / "receipt.json").read_bytes())

    def test_verify_recomputes_with_reader(self):
        receipt = self.run_trial()
        self.assertEqual(trial.verify_run(self.root, RUN_ID, reader(), "unused"), receipt)

    def test_demo_needs_fresh_directory(self):
        out = self.base / "demo"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(trial.main(["--out", str(out)]), 0)
            self.assertEqual(trial.main(["--out", str(out)]), 2)
        self.assertTrue((out / "runs" / trial.DEMO_RUN_ID / "receipt.json").exists())


class InputTests(Base):
    def test_stale_future_and_naive_cutoff(self):
        for cutoff in (DONE + trial.MAX_AGE + timedelta(seconds=1), DONE - timedelta(seconds=1),
                       CUTOFF.replace(tzinfo=None)):
            with self.subTest(cutoff=cutoff):
                self.assertFalse(self.halted(self.rejected(cutoff_utc=cutoff)))

    def test_non_utc_or_naive_completion(self):
        for done in (DONE.astimezone(timezone(timedelta(hours=1))), DONE.replace(tzinfo=None)):
            with self.subTest(done=done):
                self.rejected(read=reader(completed_at_utc=done))

    def test_malformed_scores(self):
        for bad in ("nan", "inf", "-1", "100.5", "1e2", "", "abc", "1_0", "1000"):
            with self.subTest(score=bad):
                rows = (("AAA", bad, "x"),) + ROWS[1:]
                self.assertFalse(self.halted(self.rejected(read=reader(rows=rows))))

    def test_bad_and_duplicate_symbols(self):
        for sym in ("AB1", "TOOLONG", "", "A-B", "BB.CC", "AAA "):
            with self.subTest(symbol=sym):
                self.rejected(read=reader(rows=ROWS + ((sym, "5", "x"),)))

    def test_shape_errors(self):
        cases = {
            "empty": {"read": reader(rows=())},
            "short": {"top_n": 6},
            "wide_row": {"read": reader(rows=ROWS + (("FFF", "1", "x", "extra"),))},
            "list_row": {"read": reader(rows=ROWS + (["FFF", "1", "x"],))},
            "dup_header": {"read": reader(header=("Ticker", "Score", "Score"))},
            "missing_col": {"score_col": "Rank"},
            "bytes_type": {"read": reader(results_bytes="text")},
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.assertFalse(self.halted(self.rejected(**kw)))

    def test_bad_run_ids_rejected_before_claim(self):
        for run_id in (RUN_ID.upper(), "not-a-uuid", "6ba7b810-9dad-11d1-80b4-00c04fd430c8"):
            with self.subTest(run_id=run_id):
                self.assertFalse((self.rejected(run_id=run_id) / "runs").exists())


class LimitAndHaltTests(Base):
    def test_top_n_bounds_halt_before_claim(self):
        for n in (1, 11):
            with self.subTest(n=n):
                root = self.rejected(trial.HaltError, top_n=n)
                self.assertTrue(self.halted(root))
                self.assertFalse((root / "runs").exists())
                with self.assertRaises(trial.RunRefused):
                    self.run_trial(root=root)

    def test_exposure_cap_halts(self):
        self.assertTrue(self.halted(self.rejected(trial.HaltError, exposure=0.61)))

    def test_caps_hold_for_both_allocations(self):
        self.run_trial(top_n=2, exposure=0.6)
        for p in self.results()["portfolios"].values():
            self.assertLessEqual(max(p["weights"].values()), trial.MAX_SINGLE_NAME + 1e-9)
            self.assertLessEqual(sum(p["weights"].values()), trial.MAX_TOTAL_EXPOSURE + 1e-9)
            self.assertEqual(p["symbol_count"], 2)

    def test_build_weights_rejects_over_cap(self):
        with self.assertRaises(trial.LimitBreach):
            trial.build_weights([("AAA", 9.0), ("BBB", 8.0)], 0.9)

    def test_existing_halt_blocks_start(self):
        self.root.mkdir(parents=True)
        trial.halt_path(self.root).write_text("manual\n", encoding="utf-8")
        with self.assertRaises(trial.RunRefused):
            self.run_trial()
        self.assertFalse((self.root / "runs").exists())

    def test_identity_mismatch_halts(self):
        self.assertTrue(self.halted(self.rejected(trial.HaltError, read=reader(run_id=OTHER_ID))))


class RepeatAndRestartTests(Base):
    def test_completed_run_id_refused(self):
        self.run_trial()
        before = (self.files() / "receipt.json").read_bytes()
        with self.assertRaises(trial.RunRefused):
            self.run_trial(seed=99)
        self.assertEqual((self.files() / "receipt.json").read_bytes(), before)

    def test_interrupted_claim_refused_and_unverifiable(self):
        self.files().mkdir(parents=True)
        with self.assertRaises(trial.RunRefused):
            self.run_trial()
        with self.assertRaises(trial.HaltError):
            trial.verify_run(self.root, RUN_ID)
        self.assertTrue(self.halted())

    def test_reader_crash_consumes_run_id(self):
        def broken(runs_root, run_id):
            raise RuntimeError("synthetic crash")
        with self.assertRaises(trial.InputRejected):
            self.run_trial(read=broken)
        with self.assertRaises(trial.RunRefused):
            self.run_trial()
        self.assertFalse(self.halted())


class TamperTests(Base):
    def setUp(self):
        super().setUp()
        self.run_trial()

    def assert_halts(self, read=None):
        with self.assertRaises(trial.HaltError):
            trial.verify_run(self.root, RUN_ID, read, "unused")
        self.assertTrue(self.halted())

    def test_altered_results(self):
        path = self.files() / "results.json"
        path.write_bytes(path.read_bytes() + b" ")
        self.assert_halts()

    def test_altered_receipt_config(self):
        path = self.files() / "receipt.json"
        receipt = json.loads(path.read_bytes())
        receipt["config"]["seed"] = 12
        path.write_bytes(trial._canon(receipt))
        self.assert_halts()

    def test_truncated_receipt(self):
        path = self.files() / "receipt.json"
        path.write_bytes(path.read_bytes()[:-20])
        self.assert_halts()

    def test_leftover_partial_file(self):
        (self.files() / "results.json.partial").write_bytes(b"")
        self.assert_halts()

    def test_changed_source_rows(self):
        self.assert_halts(reader(rows=ROWS[:4] + (("EEE", "99", "x"),)))


class ReceiptIntegrityTests(Base):
    def probe(self, change=None, read=None, raw=None):
        root = self.fresh()
        self.run_trial(root=root)
        path = self.files(root) / "receipt.json"
        if raw is None and change:
            receipt = json.loads(path.read_bytes())
            change(receipt)
            raw = trial._canon(receipt)
        if raw is not None:
            path.write_bytes(raw)
        with self.assertRaises(trial.HaltError):
            trial.verify_run(root, RUN_ID, read, "unused")
        self.assertTrue(self.halted(root))

    @staticmethod
    def cfg(**changes):
        def change(r):
            r["config"].update(changes)
            r["config_sha256"] = trial._sha256(trial._canon(r["config"]))
        return change

    def test_probe_cases_halt_with_and_without_reader(self):
        changes = {"no_source_time": lambda r: r.pop("source_completed_at_utc"),
                   "source_1999": lambda r: r.update(source_completed_at_utc="1999-01-05T21:00:00+00:00"),
                   "no_label": lambda r: r.pop("label")}
        for name, change in changes.items():
            for read in (None, reader()):
                with self.subTest(name, reader=read is not None):
                    self.probe(change, read)

    def test_reader_time_must_match_exactly(self):
        for delta in (timedelta(seconds=30), timedelta(seconds=-30)):
            with self.subTest(delta=delta):
                self.probe(read=reader(completed_at_utc=DONE + delta))

    def test_malformed_fields_halt(self):
        changes = [lambda r: r.update(label="other"),
                   lambda r: r.update(service_cost_usd=False),
                   lambda r: r.update(extra=1),
                   lambda r: r.update(source_completed_at_utc="2026-01-05T21:00:00Z"),
                   lambda r: r.update(source_completed_at_utc="2026-01-05T21:00:00"),
                   lambda r: r.update(source_completed_at_utc=5),
                   lambda r: r.update(input_sha256="A" * 64),
                   lambda r: r.update(outputs=[]),
                   self.cfg(max_total_exposure=0.9),
                   self.cfg(cost_bps_per_side=0.0),
                   self.cfg(exposure=0.61),
                   self.cfg(top_n=True),
                   self.cfg(cutoff_utc="2026-01-07T21:00:00+00:00")]
        for n, change in enumerate(changes):
            with self.subTest(case=n):
                self.probe(change)

    def test_malformed_json_halts(self):
        for raw in (b"", b"NaN\n", b"[]\n", b'{"config":NaN}\n', b"\xff\n"):
            with self.subTest(raw=raw):
                self.probe(raw=raw)


class CostAndBreakevenTests(Base):
    def test_costs_on_flat_paths(self):
        flat = {"AAA": [1.0] * 3, "BBB": [1.0] * 3}
        m = trial.portfolio_metrics({"AAA": 0.3, "BBB": 0.3}, flat, 0.0005)
        self.assertAlmostEqual(m["gross_return"], 0.0, places=12)
        self.assertAlmostEqual(m["net_return"], -0.0006, places=12)
        self.assertAlmostEqual(m["max_drawdown"], 0.0006, places=12)

    def test_reported_metrics_consistent(self):
        receipt = self.run_trial()
        res = self.results()
        p = res["portfolios"]
        for m in p.values():
            self.assertLess(m["net_return"], m["gross_return"])
            self.assertGreaterEqual(m["max_drawdown"], 0.0)
            if m["breakeven_fee_bps"] is not None:
                expected = math.log1p(m["gross_return"]) / (2 * 1 * m["exposure"]) * 10000
                self.assertAlmostEqual(m["breakeven_fee_bps"], expected, places=4)
        diff = p["rank_weighted"]["net_return"] - p["equal_weight"]["net_return"]
        self.assertAlmostEqual(res["primary_net_return_diff_rank_minus_equal"], diff, places=8)
        self.assertEqual(res["service_cost_usd"], 0)
        self.assertEqual(receipt["service_cost_usd"], 0)

    def test_helper_formula(self):
        value = trial.load_helper()(gross_return=0.02, trades=1, position_size=0.5)
        self.assertAlmostEqual(value, math.log1p(0.02) / (2 * 0.5) * 10000, places=6)


class HelperPinningTests(Base):
    def test_drift_and_missing_detected(self):
        fake = self.base / "evidence_models.py"
        fake.write_text("def breakeven_fee_bps(**k):\n    return 0.0\n", encoding="utf-8")
        for path in (fake, self.base / "missing.py"):
            with self.subTest(path=path.name), self.assertRaises(trial.TrialError):
                trial.load_helper(path)

    def test_drift_halts_before_claim(self):
        with mock.patch.object(trial, "HELPER_SHA256", "0" * 64), self.assertRaises(trial.HaltError):
            self.run_trial()
        self.assertTrue(self.halted())
        self.assertFalse((self.root / "runs").exists())

    def test_helper_is_stdlib_only(self):
        self.assertLessEqual(imports_of(trial.HELPER_PATH), {"__future__", "math", "re", "dataclasses", "datetime"})


class IsolationTests(Base):
    def test_trial_imports_and_names(self):
        self.assertLessEqual(imports_of(trial.TRIAL_PATH), ALLOWED)
        tree = ast.parse(trial.TRIAL_PATH.read_text(encoding="utf-8"))
        used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        used |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        banned = {"environ", "getenv", "putenv", "system", "popen", "eval", "exec", "__import__", "import_module"}
        self.assertFalse(used & banned)

    def test_full_run_without_network_or_forbidden_imports(self):
        seen = []
        real_import = builtins.__import__

        def spy(name, *args, **kwargs):
            seen.append(name)
            return real_import(name, *args, **kwargs)

        blocked = AssertionError("network attempt")
        with mock.patch.object(socket, "socket", side_effect=blocked), \
                mock.patch.object(socket, "create_connection", side_effect=blocked), \
                mock.patch.object(socket, "getaddrinfo", side_effect=blocked), \
                mock.patch.object(builtins, "__import__", spy):
            seen.clear()
            self.run_trial()
            trial.verify_run(self.root, RUN_ID, reader(), "unused")
        self.assertFalse({n.split(".")[0] for n in seen} & FORBIDDEN)
        self.assertFalse([m for m in sys.modules if m.split(".")[0] in {"agent", "trading", "alpaca"}])

    def test_handoff_files_are_lf_utf8_with_one_final_newline(self):
        for name in ("trial.py", "test_trial.py", "README.md", ".gitignore"):
            data = (HERE / name).read_bytes()
            data.decode("utf-8")
            self.assertNotIn(b"\r", data, name)
            self.assertTrue(data.endswith(b"\n") and not data.endswith(b"\n\n"), name)


if __name__ == "__main__":
    unittest.main()
