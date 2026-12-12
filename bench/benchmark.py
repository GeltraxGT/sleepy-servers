#!/usr/bin/env python3
"""Benchmark Sleepy Servers policies on the diurnal workload.

Compares ``always-on`` vs ``sleepy`` vs ``sleepy-carbon`` using the core
simulator (``sleepy.sim.compare``) and writes ``bench/results.json``.

The pure helpers in this module (normalising summaries, building and
validating the results document, formatting the table) have no dependency on
the core simulator, so they can be tested before/without it. Only
:func:`run_benchmark` imports ``sleepy.sim``.

Energy and carbon figures are simulation outputs under the stated
assumptions in SPEC.md section 10 -- not measured hardware.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SCHEMA_VERSION = 1
POLICIES = ("always-on", "sleepy", "sleepy-carbon")
JOULES_PER_KWH = 3_600_000.0

# Numeric metric fields every (non-placeholder) policy summary carries.
METRIC_FIELDS = (
    "energy_j",
    "energy_kwh",
    "carbon_g",
    "served",
    "dropped",
    "mean_latency_s",
    "p95_latency_s",
    "wakes",
    "wake_energy_j",
    "server_awake_fraction",
)

ASSUMPTIONS_NOTE = (
    "Simulation under the stated energy assumptions in SPEC.md section 10 "
    "(idle 65 W, busy 180 W, sleep 4 W, wake 900 J / 8 s); "
    "not measured hardware."
)

DEFAULT_OUT = Path(__file__).resolve().parent / "results.json"


class CoreMissingError(RuntimeError):
    """Raised when the core simulator (sleepy.sim) is not available."""


def _num(raw, *keys, default=None):
    """First numeric value among ``keys`` in ``raw``, else ``default``."""
    for key in keys:
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return default


def normalize_summary(policy, raw):
    """Normalise one policy summary dict to the results schema.

    Accepts the summary dicts produced by ``sleepy.sim.compare`` (keys
    mirroring ``SimResult``) and tolerates alias keys so the benchmark does
    not break if the core names a field slightly differently. Energy is
    always reported in both joules and kWh.
    """
    if not isinstance(raw, dict):
        raise TypeError(f"summary for {policy!r} must be a dict, got {type(raw).__name__}")
    energy_j = _num(raw, "energy_j", "total_energy_j")
    energy_kwh = _num(raw, "energy_kwh", "total_energy_kwh")
    if energy_j is None and energy_kwh is not None:
        energy_j = energy_kwh * JOULES_PER_KWH
    if energy_kwh is None and energy_j is not None:
        energy_kwh = energy_j / JOULES_PER_KWH
    served = int(_num(raw, "served", default=0))
    dropped = int(_num(raw, "dropped", default=0))
    total = served + dropped
    return {
        "policy": policy,
        "energy_j": energy_j if energy_j is not None else 0.0,
        "energy_kwh": energy_kwh if energy_kwh is not None else 0.0,
        "carbon_g": _num(raw, "carbon_g", "carbon_grams", default=0.0),
        "served": served,
        "dropped": dropped,
        "served_fraction": (served / total) if total else 0.0,
        "mean_latency_s": _num(raw, "mean_latency_s", "mean_latency", default=0.0),
        "p95_latency_s": _num(raw, "p95_latency_s", "p95_latency", default=0.0),
        "wakes": int(_num(raw, "wakes", "wake_count", default=0)),
        "wake_energy_j": _num(raw, "wake_energy_j", default=0.0),
        "server_awake_fraction": _num(
            raw, "server_awake_fraction", "awake_fraction", default=0.0
        ),
    }


def _deltas_vs_always_on(summaries):
    """Per-policy percentage deltas against the always-on baseline."""
    baseline = next((s for s in summaries if s["policy"] == "always-on"), None)
    if baseline is None:
        return {}
    deltas = {}
    for summary in summaries:
        entry = {}
        for field in ("energy_kwh", "carbon_g"):
            base = baseline[field]
            if base:
                entry[f"{field}_delta_pct"] = (
                    (summary[field] - base) / base * 100.0
                )
            else:
                entry[f"{field}_delta_pct"] = None
        deltas[summary["policy"]] = entry
    return deltas


def build_results(compare_dict, *, n_servers=4, hours=24.0, seed=42):
    """Build the results document from a ``sleepy.sim.compare`` mapping."""
    if not isinstance(compare_dict, dict) or not compare_dict:
        raise ValueError("compare_dict must be a non-empty policy -> summary dict")
    ordered = [p for p in POLICIES if p in compare_dict]
    ordered += [p for p in compare_dict if p not in POLICIES]
    summaries = [normalize_summary(p, compare_dict[p]) for p in ordered]
    return {
        "schema_version": SCHEMA_VERSION,
        "placeholder": False,
        "workload": "diurnal",
        "params": {"n_servers": n_servers, "hours": hours, "seed": seed},
        "assumptions": ASSUMPTIONS_NOTE,
        "policies": summaries,
        "deltas_vs_always_on": _deltas_vs_always_on(summaries),
    }


def placeholder_results(*, n_servers=4, hours=24.0, seed=42):
    """The placeholder results document shipped before integration.

    Same schema as a real run, but every metric is null and
    ``placeholder`` is true, so nothing can mistake it for measured or
    simulated results. Integration replaces it with a real benchmark run.
    """
    summaries = []
    for policy in POLICIES:
        summary = {"policy": policy, "served_fraction": None}
        for field in METRIC_FIELDS:
            summary[field] = None
        summaries.append(summary)
    return {
        "schema_version": SCHEMA_VERSION,
        "placeholder": True,
        "workload": "diurnal",
        "params": {"n_servers": n_servers, "hours": hours, "seed": seed},
        "assumptions": ASSUMPTIONS_NOTE,
        "policies": summaries,
        "deltas_vs_always_on": {},
    }


def validate_results(data):
    """Return a list of schema errors for a results document ([] if valid)."""
    errors = []
    if not isinstance(data, dict):
        return ["results document must be a JSON object"]
    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION}")
    if not isinstance(data.get("placeholder"), bool):
        errors.append("placeholder must be a boolean")
    params = data.get("params")
    if not isinstance(params, dict):
        errors.append("params must be an object")
    else:
        for key in ("n_servers", "hours", "seed"):
            if key not in params:
                errors.append(f"params.{key} is missing")
    policies = data.get("policies")
    if not isinstance(policies, list) or not policies:
        errors.append("policies must be a non-empty list")
        return errors
    names = [p.get("policy") if isinstance(p, dict) else None for p in policies]
    for expected in POLICIES:
        if expected not in names:
            errors.append(f"policies is missing {expected!r}")
    placeholder = data.get("placeholder") is True
    for summary in policies:
        if not isinstance(summary, dict):
            errors.append("each policy summary must be an object")
            continue
        name = summary.get("policy", "<unnamed>")
        for field in METRIC_FIELDS:
            if field not in summary:
                errors.append(f"{name}.{field} is missing")
                continue
            value = summary[field]
            if placeholder:
                if value is not None:
                    errors.append(
                        f"{name}.{field} must be null in a placeholder document"
                    )
            elif not isinstance(value, (int, float)) or isinstance(value, bool):
                errors.append(f"{name}.{field} must be a number")
            elif value < 0:
                errors.append(f"{name}.{field} must be >= 0")
        if not placeholder:
            awake = summary.get("server_awake_fraction")
            if isinstance(awake, (int, float)) and awake > 1.0:
                errors.append(f"{name}.server_awake_fraction must be <= 1")
            energy_j = summary.get("energy_j")
            wake_j = summary.get("wake_energy_j")
            if (
                isinstance(energy_j, (int, float))
                and isinstance(wake_j, (int, float))
                and wake_j > energy_j + 1e-9
            ):
                errors.append(f"{name}.wake_energy_j exceeds total energy_j")
    return errors


def _fmt(value, spec):
    if value is None:
        # spec looks like ">11.4f": the width is the number before the dot.
        width = int(spec[1:].split(".")[0])
        return "—".rjust(width)
    return format(value, spec)


def format_table(results):
    """Render a results document as a plain-text comparison table."""
    params = results.get("params", {})
    lines = [
        "Sleepy Servers benchmark — diurnal workload "
        f"({params.get('n_servers')} servers, {params.get('hours')} h, "
        f"seed {params.get('seed')})",
        ASSUMPTIONS_NOTE,
    ]
    if results.get("placeholder"):
        lines.append(
            "PLACEHOLDER results: no benchmark run yet; "
            "integration fills in real simulated numbers."
        )
    header = (
        f"{'policy':<14} {'energy kWh':>11} {'carbon g':>10} "
        f"{'mean s':>8} {'p95 s':>8} {'served':>8} {'dropped':>8} {'wakes':>7}"
    )
    lines.append(header)
    lines.append("-" * len(header))
    for summary in results.get("policies", []):
        lines.append(
            f"{summary.get('policy', '?'):<14} "
            f"{_fmt(summary.get('energy_kwh'), '>11.4f')} "
            f"{_fmt(summary.get('carbon_g'), '>10.1f')} "
            f"{_fmt(summary.get('mean_latency_s'), '>8.3f')} "
            f"{_fmt(summary.get('p95_latency_s'), '>8.3f')} "
            f"{_fmt(summary.get('served'), '>8.0f')} "
            f"{_fmt(summary.get('dropped'), '>8.0f')} "
            f"{_fmt(summary.get('wakes'), '>7.0f')}"
        )
    deltas = results.get("deltas_vs_always_on") or {}
    for policy in POLICIES[1:]:
        entry = deltas.get(policy)
        if not entry:
            continue
        energy = entry.get("energy_kwh_delta_pct")
        carbon = entry.get("carbon_g_delta_pct")
        if energy is not None and carbon is not None:
            lines.append(
                f"{policy} vs always-on: energy {energy:+.1f}%, "
                f"carbon {carbon:+.1f}%"
            )
    return "\n".join(lines)


def load_compare():
    """Import ``sleepy.sim.compare`` or raise :class:`CoreMissingError`."""
    try:
        from sleepy.sim import compare
    except ImportError as exc:
        raise CoreMissingError(
            "sleepy core is not available yet (sleepy.sim is missing); "
            "the benchmark needs the core simulator from Slice A. "
            "Run with --placeholder to write the placeholder results, "
            "or try again once the core has landed."
        ) from exc
    return compare


def run_benchmark(*, n_servers=4, hours=24.0, seed=42, compare_fn=None):
    """Run the policy comparison and return the results document."""
    if compare_fn is None:
        compare_fn = load_compare()
    compare_dict = compare_fn(n_servers=n_servers, hours=hours, seed=seed)
    results = build_results(
        compare_dict, n_servers=n_servers, hours=hours, seed=seed
    )
    errors = validate_results(results)
    if errors:
        raise ValueError("benchmark produced invalid results: " + "; ".join(errors))
    return results


def write_results(results, out_path):
    """Write the results document as JSON; returns the Path written."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return out_path


def build_parser():
    parser = argparse.ArgumentParser(
        prog="benchmark.py",
        description=(
            "Compare always-on vs sleepy vs sleepy-carbon on the diurnal "
            "workload and write bench/results.json. Simulation with stated "
            "assumptions (SPEC.md section 10), not measured hardware."
        ),
    )
    parser.add_argument("--servers", type=int, default=4,
                        help="number of servers (default 4)")
    parser.add_argument("--hours", type=float, default=24.0,
                        help="simulated hours (default 24)")
    parser.add_argument("--seed", type=int, default=42,
                        help="workload seed (default 42)")
    parser.add_argument("--out", default=str(DEFAULT_OUT),
                        help="where to write results JSON "
                             "(default bench/results.json)")
    parser.add_argument("--placeholder", action="store_true",
                        help="write the placeholder results document "
                             "instead of running the simulator")
    return parser


def main(argv=None, *, compare_fn=None, stdout=None, stderr=None):
    """CLI entry point. Returns 0 on success, 2 on usage error, 1 on failure."""
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr
    parser = build_parser()
    args = parser.parse_args(argv)  # argparse exits 2 on bad usage, 0 on --help
    if args.servers < 1 or args.hours <= 0:
        parser.error("--servers must be >= 1 and --hours must be > 0")
    try:
        if args.placeholder:
            results = placeholder_results(
                n_servers=args.servers, hours=args.hours, seed=args.seed
            )
        else:
            results = run_benchmark(
                n_servers=args.servers,
                hours=args.hours,
                seed=args.seed,
                compare_fn=compare_fn,
            )
    except CoreMissingError as exc:
        print(str(exc), file=stderr)
        return 1
    except (ValueError, TypeError) as exc:
        print(f"benchmark failed: {exc}", file=stderr)
        return 1
    written = write_results(results, args.out)
    print(format_table(results), file=stdout)
    print(f"wrote {written}", file=stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
