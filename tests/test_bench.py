"""Tests for Slice B: SPEC.md, bench/benchmark.py, bench/results.json, bin/sleepy.

These tests must pass without the core simulator (sleepy/) present: pure
helpers are tested directly, the CLI/benchmark core paths are exercised with
an injected fake ``compare`` function, and the one test that needs the real
core skips gracefully when ``sleepy.sim`` is missing.
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


def load_module(name, path):
    # SourceFileLoader explicitly: bin/sleepy has no .py extension.
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # single identity for exception classes
    loader.exec_module(module)
    return module


benchmark = load_module("sleepy_benchmark", REPO_ROOT / "bench" / "benchmark.py")
cli = load_module("sleepy_cli", REPO_ROOT / "bin" / "sleepy")


def fake_compare(n_servers=4, hours=24.0, seed=42):
    """Stand-in for sleepy.sim.compare with plausible summary dicts."""
    return {
        "always-on": {
            "policy": "always-on", "energy_j": 7_200_000.0, "carbon_g": 800.0,
            "served": 1000, "dropped": 0, "mean_latency_s": 0.05,
            "p95_latency_s": 0.12, "wakes": 0, "wake_energy_j": 0.0,
            "server_awake_fraction": 1.0,
        },
        "sleepy": {
            "policy": "sleepy", "energy_j": 3_600_000.0, "carbon_g": 400.0,
            "served": 990, "dropped": 10, "mean_latency_s": 1.5,
            "p95_latency_s": 9.0, "wakes": 40, "wake_energy_j": 36_000.0,
            "server_awake_fraction": 0.45,
        },
        "sleepy-carbon": {
            "policy": "sleepy-carbon", "energy_j": 3_780_000.0,
            "carbon_g": 320.0, "served": 985, "dropped": 15,
            "mean_latency_s": 4.0, "p95_latency_s": 30.0, "wakes": 38,
            "wake_energy_j": 34_200.0, "server_awake_fraction": 0.47,
        },
    }


class TestNormalizeSummary(unittest.TestCase):
    def test_energy_joules_converted_to_kwh(self):
        summary = benchmark.normalize_summary(
            "sleepy", {"energy_j": 3_600_000.0, "served": 3, "dropped": 1}
        )
        self.assertEqual(summary["energy_kwh"], 1.0)
        self.assertEqual(summary["served_fraction"], 0.75)

    def test_energy_kwh_converted_to_joules(self):
        summary = benchmark.normalize_summary("sleepy", {"energy_kwh": 2.0})
        self.assertEqual(summary["energy_j"], 7_200_000.0)

    def test_missing_metrics_default_to_zero(self):
        summary = benchmark.normalize_summary("always-on", {})
        for field in benchmark.METRIC_FIELDS:
            self.assertEqual(summary[field], 0 if field in
                             ("served", "dropped", "wakes") else 0.0)

    def test_non_dict_summary_rejected(self):
        with self.assertRaises(TypeError):
            benchmark.normalize_summary("sleepy", [1, 2, 3])


class TestBuildAndValidateResults(unittest.TestCase):
    def test_build_results_schema_and_order(self):
        results = benchmark.build_results(fake_compare())
        self.assertEqual(benchmark.validate_results(results), [])
        self.assertFalse(results["placeholder"])
        self.assertEqual(
            [p["policy"] for p in results["policies"]],
            ["always-on", "sleepy", "sleepy-carbon"],
        )
        self.assertEqual(results["params"],
                         {"n_servers": 4, "hours": 24.0, "seed": 42})

    def test_deltas_vs_always_on(self):
        results = benchmark.build_results(fake_compare())
        deltas = results["deltas_vs_always_on"]
        self.assertAlmostEqual(deltas["sleepy"]["energy_kwh_delta_pct"], -50.0)
        self.assertAlmostEqual(
            deltas["sleepy-carbon"]["carbon_g_delta_pct"], -60.0)
        self.assertAlmostEqual(deltas["always-on"]["energy_kwh_delta_pct"], 0.0)

    def test_build_results_rejects_empty(self):
        with self.assertRaises(ValueError):
            benchmark.build_results({})

    def test_placeholder_results_validate_with_null_metrics(self):
        results = benchmark.placeholder_results()
        self.assertTrue(results["placeholder"])
        self.assertEqual(benchmark.validate_results(results), [])
        for summary in results["policies"]:
            for field in benchmark.METRIC_FIELDS:
                self.assertIsNone(summary[field])

    def test_validate_rejects_missing_policy_and_field(self):
        results = benchmark.build_results(fake_compare())
        results["policies"] = results["policies"][:2]
        del results["policies"][0]["carbon_g"]
        errors = benchmark.validate_results(results)
        self.assertTrue(any("sleepy-carbon" in e for e in errors))
        self.assertTrue(any("carbon_g" in e for e in errors))

    def test_validate_rejects_wake_energy_above_total(self):
        results = benchmark.build_results(fake_compare())
        results["policies"][1]["wake_energy_j"] = 10 ** 12
        errors = benchmark.validate_results(results)
        self.assertTrue(any("wake_energy_j" in e for e in errors))

    def test_validate_rejects_numbers_in_placeholder(self):
        results = benchmark.placeholder_results()
        results["policies"][0]["energy_kwh"] = 1.23
        self.assertTrue(benchmark.validate_results(results))

    def test_shipped_results_json_is_valid(self):
        data = json.loads(
            (REPO_ROOT / "bench" / "results.json").read_text(encoding="utf-8"))
        self.assertEqual(benchmark.validate_results(data), [])


class TestFormatTable(unittest.TestCase):
    def test_table_lists_all_policies_and_metrics(self):
        table = benchmark.format_table(benchmark.build_results(fake_compare()))
        for policy in benchmark.POLICIES:
            self.assertIn(policy, table)
        for heading in ("energy kWh", "carbon g", "mean s", "p95 s",
                        "served", "dropped", "wakes"):
            self.assertIn(heading, table)
        self.assertIn("sleepy vs always-on: energy -50.0%", table)
        self.assertIn("not measured hardware", table)

    def test_placeholder_table_says_so(self):
        table = benchmark.format_table(benchmark.placeholder_results())
        self.assertIn("PLACEHOLDER", table)


class TestBenchmarkMain(unittest.TestCase):
    def test_main_with_injected_compare_writes_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "results.json"
            stdout, stderr = io.StringIO(), io.StringIO()
            code = benchmark.main(
                ["--out", str(out), "--servers", "2", "--hours", "12",
                 "--seed", "7"],
                compare_fn=fake_compare, stdout=stdout, stderr=stderr)
            self.assertEqual(code, 0, stderr.getvalue())
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(benchmark.validate_results(data), [])
            self.assertEqual(data["params"],
                             {"n_servers": 2, "hours": 12.0, "seed": 7})
            self.assertIn("always-on", stdout.getvalue())

    def test_main_placeholder_needs_no_core(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "results.json"
            code = benchmark.main(
                ["--placeholder", "--out", str(out)],
                stdout=io.StringIO(), stderr=io.StringIO())
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out.read_text())["placeholder"])

    def test_main_bad_params_exit_2(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                benchmark.main(["--servers", "0"],
                               stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(ctx.exception.code, 2)

    def test_run_benchmark_missing_core_is_graceful(self):
        def missing_compare(**kwargs):
            raise benchmark.CoreMissingError("core missing")

        with self.assertRaises(benchmark.CoreMissingError):
            benchmark.run_benchmark(compare_fn=missing_compare)
        stderr = io.StringIO()
        code = benchmark.main([], compare_fn=missing_compare,
                              stdout=io.StringIO(), stderr=stderr)
        self.assertEqual(code, 1)
        self.assertIn("core missing", stderr.getvalue())


class TestCli(unittest.TestCase):
    def run_cli(self, argv, **kwargs):
        stdout, stderr = io.StringIO(), io.StringIO()
        code = cli.main(argv, stdout=stdout, stderr=stderr, **kwargs)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_no_subcommand_exit_2(self):
        code, _, stderr = self.run_cli([])
        self.assertEqual(code, 2)
        self.assertIn("demo", stderr)

    def test_help_exit_0(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.run_cli(["--help"])
        self.assertEqual(ctx.exception.code, 0)

    def test_unknown_subcommand_exit_2(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.run_cli(["frobnicate"])
        self.assertEqual(ctx.exception.code, 2)

    def test_spec_prints_spec(self):
        code, stdout, _ = self.run_cli(["spec"])
        self.assertEqual(code, 0)
        self.assertIn("## Abstract", stdout)

    def test_spec_path(self):
        code, stdout, _ = self.run_cli(["spec", "--path"])
        self.assertEqual(code, 0)
        self.assertTrue(stdout.strip().endswith("SPEC.md"))

    def test_demo_with_injected_compare(self):
        code, stdout, stderr = self.run_cli(["demo"], compare_fn=fake_compare)
        self.assertEqual(code, 0, stderr)
        self.assertIn("sleepy-carbon", stdout)
        self.assertIn("not measured hardware", stdout)

    def test_demo_missing_core_exit_1_graceful(self):
        def missing_compare(**kwargs):
            raise benchmark.CoreMissingError("sleepy core is not available yet")

        code, _, stderr = self.run_cli(["demo"], compare_fn=missing_compare)
        self.assertEqual(code, 1)
        self.assertIn("not available yet", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_bench_placeholder_via_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "results.json"
            code, stdout, _ = self.run_cli(
                ["bench", "--placeholder", "--out", str(out)])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out.read_text())["placeholder"])
            self.assertIn("PLACEHOLDER", stdout)

    def test_cli_bad_params_exit_2(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.run_cli(["demo", "--hours", "-1"])
        self.assertEqual(ctx.exception.code, 2)

    def test_cli_script_runs_as_subprocess(self):
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "bin" / "sleepy"), "spec", "--path"],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SPEC.md", proc.stdout)


class TestSpecDocument(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spec = (REPO_ROOT / "SPEC.md").read_text(encoding="utf-8")

    def test_required_sections_present(self):
        for heading in (
            "## Abstract",
            "## 2. Terminology",
            "## 4. Sleep states",
            "## 5. Wake protocol messages",
            "## 6. Wake budget semantics",
            "## 7. Batching",
            "## 8. Scheduling policies",
            "## 9. Carbon-aware scheduling",
            "## 10. Energy model and assumptions",
            "## 11. Security and abuse considerations",
            "## 12. Honest limits",
        ):
            self.assertIn(heading, self.spec)

    def test_energy_assumptions_table_values(self):
        for token in ("idle_w", "65", "busy_w", "180", "sleep_w", "4",
                      "wake_energy_j", "900", "wake_latency_s", "8",
                      "capacity_rps", "50", "sleep_after_s", "60",
                      "400", "g/kWh"):
            self.assertIn(token, self.spec)

    def test_honesty_and_abuse_topics(self):
        lowered = self.spec.lower()
        self.assertIn("not measured hardware", lowered)
        self.assertIn("stated assumptions", lowered)
        self.assertIn("griefing", lowered)
        self.assertIn("thundering herd", lowered)
        self.assertIn("deadline override", lowered)


class TestRealCoreIfPresent(unittest.TestCase):
    def test_real_compare_matches_schema(self):
        try:
            from sleepy.sim import compare
        except ImportError:
            self.skipTest("sleepy.sim core not present yet (Slice A)")
        results = benchmark.run_benchmark(
            n_servers=2, hours=2.0, seed=1, compare_fn=compare)
        self.assertEqual(benchmark.validate_results(results), [])


if __name__ == "__main__":
    unittest.main()
