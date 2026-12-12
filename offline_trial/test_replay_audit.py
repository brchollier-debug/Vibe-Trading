import copy
import os
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trial  # noqa: E402
import replay_audit  # noqa: E402

TICKERS = ("AAA", "BBB", "CCC")


def same(qty, mark):
    return [(t, qty, mark) for t in TICKERS]


class ReplayAuditTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.n = 0

    def run_dir(self, **kw):
        self.n += 1
        out = str(Path(self._tmp.name) / f"out{self.n}")
        trial.run_trial(trial.demo_reader, None, trial.DEMO_RUN_ID, out, seed=7,
                        top_n=3, cutoff_utc=trial.DEMO_DONE, **kw)
        return out

    def audit(self, out, holdings, cash="10000", reader=trial.demo_reader):
        return replay_audit.audit_replay(out, trial.DEMO_RUN_ID, reader, None,
                                         initial_cash=cash, holdings=holdings)

    def halted(self, out):
        return Path(trial.halt_path(out)).exists()

    def assert_halts(self, holdings, cash="10000", reader=trial.demo_reader, **kw):
        out = self.run_dir(**kw)
        with self.assertRaises(trial.HaltError):
            self.audit(out, holdings, cash, reader)
        self.assertTrue(self.halted(out))
        return out

    def snapshot(self, out):
        return {p: p.read_bytes() for p in Path(out).rglob("*") if p.is_file()}

    def test_rounded_breach_halts_and_second_run_refused(self):
        out = self.assert_halts(same("5.13", "390"))
        with self.assertRaises(trial.RunRefused):
            self.audit(out, same("5", "400"))
        self.assertTrue(self.halted(out))

    def test_exact_boundary_passes_unchanged(self):
        out = self.run_dir()
        holdings = list(reversed(same("5", "400")))
        before, frozen = self.snapshot(out), copy.deepcopy(holdings)
        s = self.audit(out, holdings)
        self.assertEqual((s["status"], s["count"], s["gross"], s["ratio"]),
                         ("ok", 3, Fraction(6000), Fraction(3, 5)))
        self.assertEqual(s["tickers"], TICKERS)
        self.assertEqual(holdings, frozen)
        self.assertEqual(self.snapshot(out), before)
        self.assertFalse(self.halted(out))
        self.assertEqual(self.audit(out, holdings), s)

    def test_one_unit_over_boundary_halts(self):
        self.assert_halts(same("5.000000000001", "400"))

    def test_single_name_cap(self):
        out = self.run_dir()
        ok = [("AAA", "10", "400"), ("BBB", 1, "100"), ("CCC", "1", 100)]
        self.assertEqual(self.audit(out, ok)["status"], "ok")
        self.assert_halts([("AAA", "10.25", "400")] + ok[1:])

    def test_lower_configured_exposure(self):
        out = self.run_dir(exposure=.5)
        ok = [("AAA", "5", "400"), ("BBB", "5", "400"), ("CCC", "2.5", "400")]
        self.assertEqual(self.audit(out, ok)["ratio"], Fraction(1, 2))
        self.assert_halts(same("5", "400"), exposure=.5)

    def test_selection_membership(self):
        base = same("1", "100")
        extra = ("DDD", "1", "100")
        for bad in (base[:2], base + [base[0]], base[:2] + [("aaa", "1", "100")],
                    base[:2] + [extra], base + [extra], [list(r) for r in base],
                    [base[0][:2]] + base[1:], None, {}):
            with self.subTest(bad=bad):
                self.assert_halts(bad)

    def test_malformed_numbers(self):
        rest = same("1", "100")[1:]
        for bad in (True, 5.0, None, "nan", "inf", "1e3", "-1", "+1", "0", "0.000",
                    " 5", "5.", ".5", "1" * 16, "1." + "1" * 13, "５", 0, -1,
                    float("nan"), float("inf")):
            with self.subTest(bad=bad):
                self.assert_halts([("AAA", bad, "100")] + rest)
                self.assert_halts([("AAA", "1", bad)] + rest)
        for bad in (10000.0, "nan", 0, False, "-10000"):
            with self.subTest(cash=bad):
                self.assert_halts(same("1", "100"), cash=bad)

    def test_tampered_results_halt(self):
        out = self.run_dir()
        path = Path(out) / "runs" / trial.DEMO_RUN_ID / "results.json"
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaises(trial.HaltError):
            self.audit(out, same("1", "100"))
        self.assertTrue(self.halted(out))

    def test_reader_required(self):
        for reader in (None, "demo_reader"):
            with self.subTest(reader=reader):
                self.assert_halts(same("1", "100"), reader=reader)

    def test_existing_halt_refused(self):
        out = self.run_dir()
        trial._halt(out, "operator halt")
        with self.assertRaises(trial.RunRefused):
            self.audit(out, same("5", "400"))
        self.assertTrue(self.halted(out))


if __name__ == "__main__":
    unittest.main()
