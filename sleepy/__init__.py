"""Sleepy Servers: energy-aware backend protocol simulation.

Servers sleep, wake on demand, requests carry wake budgets, batching
windows trade latency for energy, and carbon-aware scheduling defers
wakes while the grid is dirty. Simulation with stated energy
assumptions — not measured hardware.
"""

from .model import Outcome, Request, ServerSpec, ServerState, SimResult
from .scheduler import CARBON_THRESHOLD_G_PER_KWH, POLICIES, Scheduler
from .sim import carbon_intensity_g_per_kwh, compare, diurnal_workload

__all__ = [
    "CARBON_THRESHOLD_G_PER_KWH",
    "POLICIES",
    "Outcome",
    "Request",
    "Scheduler",
    "ServerSpec",
    "ServerState",
    "SimResult",
    "carbon_intensity_g_per_kwh",
    "compare",
    "diurnal_workload",
]
