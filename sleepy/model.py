"""Data model for the Sleepy Servers simulation.

Energy figures are stated modelling assumptions, not measured hardware.
All times are seconds from the start of the simulated horizon, all
energies are joules, and all powers are watts.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class ServerSpec:
    """Hardware/energy assumptions shared by every simulated server.

    ``capacity_rps`` is the number of concurrent service slots on one
    server (a request occupies one slot for ``service_s`` seconds), so a
    server's sustained throughput is ``capacity_rps / mean(service_s)``
    requests per second.
    """

    idle_w: float = 65.0
    busy_w: float = 180.0
    sleep_w: float = 4.0
    wake_energy_j: float = 900.0
    wake_latency_s: float = 8.0
    capacity_rps: float = 50.0
    sleep_after_s: float = 60.0

    def __post_init__(self) -> None:
        for name in (
            "idle_w",
            "busy_w",
            "sleep_w",
            "wake_energy_j",
            "wake_latency_s",
            "sleep_after_s",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"ServerSpec.{name} must be >= 0")
        if self.capacity_rps <= 0:
            raise ValueError("ServerSpec.capacity_rps must be > 0")
        if self.busy_w < self.idle_w:
            raise ValueError("ServerSpec.busy_w must be >= idle_w")

    @property
    def slots(self) -> int:
        """Concurrent service slots (at least one)."""
        return max(1, int(self.capacity_rps))


@dataclass(frozen=True, slots=True)
class Request:
    """One unit of work offered to the fleet.

    ``wake_budget_j`` is the most wake energy this request will pay for:
    it may only be served by a wake whose per-request share (wake energy
    split evenly across the batched requests) is <= this budget.
    ``max_wait_s`` bounds the time from arrival to service start.
    ``carbon_aware`` requests opt in to carbon-aware wake deferral under
    the ``sleepy-carbon`` policy.
    """

    id: int
    arrival_s: float
    service_s: float
    wake_budget_j: float
    max_wait_s: float
    carbon_aware: bool = False

    def __post_init__(self) -> None:
        if self.arrival_s < 0:
            raise ValueError("Request.arrival_s must be >= 0")
        if self.service_s < 0:
            raise ValueError("Request.service_s must be >= 0")
        if self.wake_budget_j < 0:
            raise ValueError("Request.wake_budget_j must be >= 0")
        if self.max_wait_s < 0:
            raise ValueError("Request.max_wait_s must be >= 0")

    @property
    def deadline_s(self) -> float:
        """Latest time at which service may start."""
        return self.arrival_s + self.max_wait_s


@dataclass(slots=True)
class ServerState:
    """Observable state of one server.

    ``state`` is one of ``"awake"``, ``"waking"`` or ``"asleep"``.
    ``queue_len`` counts requests reserved for this server's in-progress
    wake batch (the shared waiting queue is not attributed to a server).
    ``last_busy_s`` is the last time the server started or finished a
    request (0.0 if it never has).
    """

    id: int
    state: str
    awake_since: float | None
    last_busy_s: float
    queue_len: int


@dataclass(slots=True)
class Outcome:
    """What happened to one request.

    ``latency_s`` is arrival-to-completion for served requests, else
    ``None``. ``waited_s`` is arrival-to-service-start for served
    requests and arrival-to-drop for dropped ones.
    ``wake_energy_charged_j`` is this request's share of a wake (0 when
    it was served by an already-awake server). ``reason`` is ``"served"``
    or a kebab-case drop reason such as ``"wake-budget"``,
    ``"carbon-deferred"``, ``"max-wait-expired"`` or ``"horizon-ended"``.
    """

    request_id: int
    served: bool
    latency_s: float | None
    waited_s: float
    woke_server: bool
    wake_energy_charged_j: float
    reason: str


@dataclass(slots=True)
class SimResult:
    """Aggregate result of one simulation run.

    ``energy_j`` is the total fleet energy over the horizon and equals
    the sum of the idle/busy/sleep/wake components (exposed on the
    scheduler as ``energy_components_j`` and in ``compare()`` summaries).
    ``server_awake_fraction`` is awake server-seconds (excluding waking)
    divided by ``n_servers * horizon_s``. Latency statistics cover
    served requests only and are 0.0 when nothing was served.
    ``outcomes`` is in the input order of the requests.
    """

    policy: str
    energy_j: float
    carbon_g: float
    served: int
    dropped: int
    mean_latency_s: float
    p95_latency_s: float
    wakes: int
    wake_energy_j: float
    server_awake_fraction: float
    outcomes: list = field(default_factory=list)
