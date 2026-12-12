"""Seeded diurnal workload, carbon curve, and policy comparison.

Workload model (stated assumptions)
-----------------------------------
Arrival rate follows a diurnal shape: a Gaussian peak centred at 13:00
(sigma 1.0 h) reaching ``peak_rps``, a smaller evening shoulder at
19:00 (30% of peak, sigma 0.9 h), and a night trough of 0.5% of peak.
The rate is evaluated at one-minute resolution; inter-arrival times are
exponential at the instantaneous rate (an inhomogeneous-Poisson
approximation). Each request draws:

* ``service_s`` ~ Uniform(0.4, 1.6) (mean 1.0 s, so one 50-slot server
  sustains ~50 rps and the 120 rps peak needs about three servers),
* ``wake_budget_j`` from {1200: 65%, 450: 20%, 150: 10%, 40: 5%} —
  most requests can fund a solo wake (900 J), the rest need batching,
* ``max_wait_s`` ~ Uniform(45, 240),
* ``carbon_aware`` with probability 0.35.

Everything is driven by one ``random.Random(seed)``; the same seed
always produces the identical workload. No wall clock, no global RNG.
"""

from __future__ import annotations

import math
import random

from .model import Request
from .scheduler import POLICIES, Scheduler, default_carbon_curve


def carbon_intensity_g_per_kwh(t_s: float) -> float:
    """Assumed diurnal grid carbon intensity in g/kWh.

    Cosine peaking at 530 g/kWh at 19:00 and troughing at 190 g/kWh at
    07:00 — a stated modelling assumption, not measured grid data.
    """
    return default_carbon_curve(t_s)


def _rate_table_rps(peak_rps: float) -> list[float]:
    """Arrival rate for each minute of the day (1440 entries)."""

    def gaussian(hour: float, centre: float, sigma: float) -> float:
        d = abs(hour - centre)
        d = min(d, 24.0 - d)  # circular distance on the 24 h clock
        return math.exp(-(d * d) / (2.0 * sigma * sigma))

    table = []
    for minute in range(1440):
        hour = (minute + 0.5) / 60.0
        shape = gaussian(hour, 13.0, 1.0) + 0.30 * gaussian(hour, 19.0, 0.9) + 0.005
        table.append(peak_rps * min(1.0, shape))
    return table


def diurnal_workload(
    hours: float = 24.0, peak_rps: float = 120.0, seed: int = 42
) -> tuple[list[Request], float]:
    """Generate a seeded diurnal workload; returns (requests, horizon_s)."""
    if hours <= 0:
        raise ValueError("hours must be > 0")
    if peak_rps <= 0:
        raise ValueError("peak_rps must be > 0")
    horizon_s = hours * 3600.0
    rng = random.Random(seed)
    expovariate = rng.expovariate
    uniform = rng.uniform
    random_roll = rng.random
    rates = _rate_table_rps(peak_rps)
    requests: list[Request] = []
    append = requests.append
    t = 0.0
    next_id = 1
    while True:
        t += expovariate(rates[int(t // 60) % 1440])
        if t >= horizon_s:
            break
        roll = random_roll()
        if roll < 0.65:
            wake_budget_j = 1200.0
        elif roll < 0.85:
            wake_budget_j = 450.0
        elif roll < 0.95:
            wake_budget_j = 150.0
        else:
            wake_budget_j = 40.0
        append(
            Request(
                next_id,
                t,
                uniform(0.4, 1.6),
                wake_budget_j,
                uniform(45.0, 240.0),
                random_roll() < 0.35,
            )
        )
        next_id += 1
    return requests, horizon_s


def compare(n_servers: int = 4, hours: float = 24.0, seed: int = 42) -> dict:
    """Run all three policies on the same seeded workload.

    Returns a JSON-serialisable dict mapping policy name to a summary
    dict with energy (total and per component), carbon, served/dropped
    counts, latency statistics, wake counts, and awake fraction.
    """
    requests, horizon_s = diurnal_workload(hours=hours, seed=seed)
    summary: dict[str, dict] = {}
    for policy in POLICIES:
        scheduler = Scheduler(n_servers=n_servers, policy=policy)
        result = scheduler.run(requests, horizon_s)
        total = len(requests)
        summary[policy] = {
            "policy": policy,
            "n_servers": n_servers,
            "hours": hours,
            "seed": seed,
            "requests": total,
            "served": result.served,
            "dropped": result.dropped,
            "served_fraction": (result.served / total) if total else 0.0,
            "energy_j": result.energy_j,
            "energy_kwh": result.energy_j / 3.6e6,
            "energy_components_j": dict(scheduler.energy_components_j),
            "carbon_g": result.carbon_g,
            "mean_latency_s": result.mean_latency_s,
            "p95_latency_s": result.p95_latency_s,
            "wakes": result.wakes,
            "wake_energy_j": result.wake_energy_j,
            "server_awake_fraction": result.server_awake_fraction,
        }
    return summary
