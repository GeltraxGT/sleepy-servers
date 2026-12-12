"""Discrete-event scheduler for the Sleepy Servers protocol.

Policies
--------
``always-on``
    Every server starts awake and never sleeps. No wake energy is ever
    charged; requests queue only when every slot is busy.
``sleepy``
    Servers start asleep, wake on demand, and go back to sleep after
    ``sleep_after_s`` seconds with no busy slot. When a wake is needed
    the scheduler waits up to ``batch_window_s`` (bounded by the earliest
    relevant ``max_wait_s`` deadline) to batch queued requests, then
    splits the wake energy evenly across the batch. A request joins a
    wake batch only if its share is <= its ``wake_budget_j``; requests
    that cannot afford the share stay queued (an already-awake server
    may still serve them for free) and drop at their deadline with
    reason ``"wake-budget"`` if nothing serves them.
``sleepy-carbon``
    Like ``sleepy``, but a wake is never initiated *for* a
    ``carbon_aware`` request while grid carbon intensity is above
    ``CARBON_THRESHOLD_G_PER_KWH`` (400 g/kWh), unless waiting any
    longer would make the request miss its ``max_wait_s`` deadline
    (deadline override). Carbon-aware requests are deferred and
    re-checked when intensity is expected to fall to the threshold or
    at their deadline-override moment, whichever comes first. Serving a
    carbon-aware request from an already-awake server, or from spare
    slots of a server woken for other requests, is always allowed:
    deferral only gates wakes.

Energy model (stated assumptions)
---------------------------------
* asleep server: ``sleep_w`` (sleep component).
* waking server: ``idle_w`` for the wake latency (idle component) plus
  the one-off ``wake_energy_j`` lump (wake component), charged to the
  batch at wake initiation.
* awake server: ``idle_w`` (idle component) plus
  ``(busy_w - idle_w) * utilisation`` (busy component), where
  utilisation is busy slots / total slots. Busy power is therefore
  proportional to utilisation between ``idle_w`` and ``busy_w``.

Total energy is exactly idle + busy + sleep + wake. Carbon is energy
(kWh) times grid intensity: accounting segments use the intensity
sampled at one-minute resolution (coarser only for horizons over a
week), the wake lump uses the intensity at wake initiation, and
carbon-deferral decisions use the exact curve.

Capacity: each server has ``spec.slots`` concurrent service slots; a
request occupies one slot for ``service_s``. A server never runs more
than ``slots`` requests at once.

The simulation is deterministic: no wall clock and no randomness.
"""

from __future__ import annotations

import heapq
import math
from collections import deque

from .model import Outcome, Request, ServerSpec, ServerState, SimResult

POLICIES = ("always-on", "sleepy", "sleepy-carbon")

#: Carbon-aware wakes are deferred above this grid intensity (g/kWh).
CARBON_THRESHOLD_G_PER_KWH = 400.0

_EPS = 1e-9

# Event priorities at equal timestamps: capacity frees first, then wake
# decisions, then sleep timers, then deadline expiries (a request whose
# service starts exactly at its deadline is served).
_P_CAPACITY = 0
_P_DECISION = 1
_P_SLEEP = 2
_P_DEADLINE = 3


def default_carbon_curve(t_s: float) -> float:
    """Assumed diurnal grid carbon intensity in g/kWh.

    A cosine peaking at 530 g/kWh at 19:00 (evening demand, solar gone)
    and troughing at 190 g/kWh at 07:00. This is a stated modelling
    assumption, not measured grid data.
    """
    hour = (t_s / 3600.0) % 24.0
    return 360.0 + 170.0 * math.cos(2.0 * math.pi * (hour - 19.0) / 24.0)


class _Server:
    __slots__ = (
        "state",
        "mode",
        "busy",
        "reserved",
        "idle_since",
        "last_accounted_s",
        "last_busy_s",
        "sleep_token",
    )

    def __init__(self, state: ServerState) -> None:
        self.state = state
        self.mode = state.state  # hot-path mirror of state.state
        self.busy = 0
        self.reserved: list[Request] = []
        self.idle_since: float | None = None
        self.last_accounted_s = 0.0
        self.last_busy_s = state.last_busy_s
        self.sleep_token = 0

    def set_mode(self, mode: str, awake_since: float | None) -> None:
        self.mode = mode
        self.state.state = mode
        self.state.awake_since = awake_since


class Scheduler:
    """Simulate one policy over a request list and a time horizon."""

    def __init__(
        self,
        n_servers: int,
        spec: ServerSpec = ServerSpec(),
        policy: str = "sleepy",
        batch_window_s: float = 20.0,
        carbon_curve=None,
    ) -> None:
        if n_servers < 1:
            raise ValueError("n_servers must be >= 1")
        if policy not in POLICIES:
            raise ValueError(f"policy must be one of {POLICIES}, got {policy!r}")
        if batch_window_s < 0:
            raise ValueError("batch_window_s must be >= 0")
        self.n_servers = n_servers
        self.spec = spec
        self.policy = policy
        self.batch_window_s = float(batch_window_s)
        self.carbon_curve = carbon_curve if carbon_curve is not None else default_carbon_curve
        # Observable server states, refreshed by run().
        self.servers: list[ServerState] = []
        # Energy component breakdown of the most recent run (joules):
        # {"idle": ..., "busy": ..., "sleep": ..., "wake": ...}
        self.energy_components_j: dict[str, float] = {
            "idle": 0.0,
            "busy": 0.0,
            "sleep": 0.0,
            "wake": 0.0,
        }

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------
    def run(self, requests: list[Request], horizon_s: float) -> SimResult:
        if horizon_s < 0:
            raise ValueError("horizon_s must be >= 0")
        ids = [r.id for r in requests]
        if len(set(ids)) != len(ids):
            raise ValueError("request ids must be unique")

        spec = self.spec
        slots = spec.slots
        idle_w = spec.idle_w
        busy_span_w = spec.busy_w - spec.idle_w
        sleep_w = spec.sleep_w
        wake_energy_j = spec.wake_energy_j
        wake_latency_s = spec.wake_latency_s
        sleep_after_s = spec.sleep_after_s
        batch_window_s = self.batch_window_s
        carbon_curve = self.carbon_curve
        sleepy = self.policy != "always-on"
        carbon_policy = self.policy == "sleepy-carbon"
        horizon = float(horizon_s)

        # Carbon intensity sampled for energy accounting.
        sample_step = max(60.0, horizon / 10080.0) if horizon > 0 else 60.0
        n_samples = int(horizon / sample_step) + 2
        carbon_table = [
            carbon_curve((i + 0.5) * sample_step) for i in range(n_samples)
        ]

        servers = [
            _Server(
                ServerState(
                    id=i,
                    state="awake" if not sleepy else "asleep",
                    awake_since=0.0 if not sleepy else None,
                    last_busy_s=0.0,
                    queue_len=0,
                )
            )
            for i in range(self.n_servers)
        ]
        for srv in servers:
            if not sleepy:
                srv.idle_since = 0.0
        self.servers = [srv.state for srv in servers]

        # Energy components [idle, busy, sleep, wake] in joules.
        comp = [0.0, 0.0, 0.0, 0.0]
        carbon_g = 0.0
        wakes = 0
        wake_energy_total = 0.0
        awake_seconds = 0.0
        served_count = 0

        outcomes: dict[int, Outcome] = {}
        latencies: list[float] = []

        queue: deque[Request] = deque()
        queued_ids: set[int] = set()  # active (not tombstoned) queue members
        block_reason: dict[int, str] = {}
        # request id -> (wake share charged, woke a server)
        charges: dict[int, tuple[float, bool]] = {}

        events: list[tuple] = []  # (time, priority, seq, kind, payload)
        heappush = heapq.heappush
        heappop = heapq.heappop
        seq = 0

        # Pending wake-decision timer (at most one).
        pending_decision_time: float | None = None
        pending_decision_kind: str | None = None  # "batch" | "carbon" | "retry"
        decision_token = 0

        # --------------------------------------------------------------
        # Energy accounting
        # --------------------------------------------------------------
        def accrue(srv: _Server, now: float) -> None:
            """Charge srv's power draw from its last accounting to now."""
            nonlocal carbon_g, awake_seconds
            dt = now - srv.last_accounted_s
            if dt <= 0:
                if now > srv.last_accounted_s:
                    srv.last_accounted_s = now
                return
            mode = srv.mode
            if mode == "asleep":
                energy_j = sleep_w * dt
                comp[2] += energy_j
            elif mode == "waking":
                energy_j = idle_w * dt
                comp[0] += energy_j
            else:  # awake
                idle_j = idle_w * dt
                comp[0] += idle_j
                energy_j = idle_j
                if srv.busy:
                    busy_j = busy_span_w * (srv.busy / slots) * dt
                    comp[1] += busy_j
                    energy_j += busy_j
                awake_seconds += dt
            if energy_j:
                idx = int((srv.last_accounted_s + dt / 2.0) / sample_step)
                if idx >= n_samples:
                    idx = n_samples - 1
                carbon_g += (energy_j / 3.6e6) * carbon_table[idx]
            srv.last_accounted_s = now

        # --------------------------------------------------------------
        # Queue helpers
        # --------------------------------------------------------------
        def queue_head() -> Request | None:
            while queue and queue[0].id not in queued_ids:
                queue.popleft()
            return queue[0] if queue else None

        def drop(req: Request, now: float, reason: str) -> None:
            queued_ids.discard(req.id)
            share, woke = charges.pop(req.id, (0.0, False)) if charges else (0.0, False)
            outcomes[req.id] = Outcome(
                req.id,
                False,
                None,
                max(0.0, now - req.arrival_s),
                woke,
                share,
                reason,
            )

        def start_service(srv: _Server, req: Request, now: float) -> None:
            nonlocal seq, served_count
            accrue(srv, now)
            srv.busy += 1
            srv.idle_since = None
            srv.sleep_token += 1  # cancel any pending sleep timer
            srv.last_busy_s = now
            share, woke = charges.pop(req.id, (0.0, False)) if charges else (0.0, False)
            waited = now - req.arrival_s
            latency = waited + req.service_s
            latencies.append(latency)
            served_count += 1
            outcomes[req.id] = Outcome(
                req.id, True, latency, waited, woke, share, "served"
            )
            heappush(events, (now + req.service_s, _P_CAPACITY, seq, "complete", srv.state.id))
            seq += 1

        def awake_free_server() -> _Server | None:
            best = None
            for srv in servers:
                if srv.mode == "awake" and srv.busy < slots:
                    if best is None or srv.busy < best.busy:
                        best = srv
            return best

        def waking_free_capacity() -> int:
            """Spare slots that in-progress wakes will offer on arrival."""
            return sum(
                slots - len(srv.reserved) for srv in servers if srv.mode == "waking"
            )

        def try_dispatch(now: float) -> None:
            """Serve queued requests from awake servers with free slots.

            No wake is involved, so wake budgets and carbon deferral do
            not apply here.
            """
            while queued_ids:
                head = queue_head()
                if head is None:
                    return
                srv = awake_free_server()
                if srv is None:
                    return
                queue.popleft()
                queued_ids.discard(head.id)
                if now > head.arrival_s + head.max_wait_s + _EPS:
                    drop(head, now, block_reason.get(head.id, "max-wait-expired"))
                    continue
                start_service(srv, head, now)

        # --------------------------------------------------------------
        # Wake scheduling
        # --------------------------------------------------------------
        def schedule_decision(time: float, kind: str) -> None:
            nonlocal pending_decision_time, pending_decision_kind, decision_token, seq
            decision_token += 1
            pending_decision_time = time
            pending_decision_kind = kind
            heappush(events, (time, _P_DECISION, seq, "decision", decision_token))
            seq += 1

        def maybe_schedule_wake(now: float, trigger: Request | None) -> None:
            if not sleepy or not queued_ids:
                return
            if not any(srv.mode == "asleep" for srv in servers):
                return
            if len(queued_ids) <= waking_free_capacity():
                # In-progress wakes will have spare slots for everyone
                # queued; another wake would only waste energy.
                return
            head = queue_head()
            if head is None:
                return
            carbon_blocked_trigger = (
                carbon_policy
                and trigger is not None
                and trigger.carbon_aware
                and carbon_curve(now) > CARBON_THRESHOLD_G_PER_KWH
            )
            # Earliest moment a wake must be decided to still meet the
            # head/trigger deadline (service starts after wake latency).
            bound = None
            for req in (head, trigger):
                if req is None:
                    continue
                latest_decision = req.arrival_s + req.max_wait_s - wake_latency_s
                if latest_decision > now + _EPS:
                    bound = latest_decision if bound is None else min(bound, latest_decision)

            full_batch = len(queued_ids) >= slots and not carbon_blocked_trigger
            if full_batch:
                desired = now
            elif pending_decision_time is not None and pending_decision_kind in (
                "carbon",
                "retry",
            ):
                # A deferral/retry timer is already running; only an
                # earlier deadline bound (or a non-carbon arrival during
                # a carbon deferral) pulls the decision forward.
                desired = pending_decision_time
                if bound is not None and bound < desired:
                    desired = max(now, bound)
                elif (
                    pending_decision_kind == "carbon"
                    and trigger is not None
                    and not carbon_blocked_trigger
                ):
                    own_window = max(now, trigger.arrival_s + batch_window_s)
                    if bound is not None:
                        own_window = min(own_window, max(now, bound))
                    desired = min(desired, own_window)
            else:
                desired = max(now, head.arrival_s + batch_window_s)
                if bound is not None:
                    desired = min(desired, max(now, bound))

            if pending_decision_time is not None and pending_decision_time <= desired + _EPS:
                return  # an earlier/equal decision is already pending
            schedule_decision(desired, "batch")

        def select_batch(now: float):
            """Pick the FIFO batch for one wake at time ``now``.

            Returns (batch, share_j, carbon_blocked, budget_blocked).
            Every returned request can afford ``share_j`` and can start
            by its deadline; excluded requests keep their queue place
            and get a block reason recorded.
            """
            wake_ready = now + wake_latency_s
            intensity = carbon_curve(now) if carbon_policy else 0.0
            candidates: list[Request] = []
            carbon_blocked = False
            scan_limit = max(1000, 20 * slots)
            scanned = 0
            for req in queue:
                if req.id not in queued_ids:
                    continue
                scanned += 1
                if scanned > scan_limit and len(candidates) >= slots:
                    break
                if wake_ready > req.arrival_s + req.max_wait_s + _EPS:
                    # Too late for this wake to serve it; it may still
                    # catch an awake slot before its deadline.
                    continue
                if (
                    carbon_policy
                    and req.carbon_aware
                    and intensity > CARBON_THRESHOLD_G_PER_KWH
                    and req.arrival_s + req.max_wait_s - wake_latency_s > now + _EPS
                ):
                    carbon_blocked = True
                    block_reason[req.id] = "carbon-deferred"
                    continue
                candidates.append(req)
                if len(candidates) >= 2 * slots:
                    break

            batch = candidates[:slots]
            rest = candidates[slots:]
            budget_blocked = False
            # Prune until everyone left can afford the even share.
            # Removing the smallest budget raises the share, so repeat.
            while batch:
                share = wake_energy_j / len(batch)
                worst = min(batch, key=lambda r: (r.wake_budget_j, -r.arrival_s, -r.id))
                if worst.wake_budget_j + _EPS >= share:
                    break
                batch.remove(worst)
                budget_blocked = True
                block_reason[worst.id] = "wake-budget"
            # Backfill spare slots from later candidates that can afford
            # the (smaller) share a larger batch produces.
            for req in rest:
                if len(batch) >= slots:
                    break
                share = wake_energy_j / (len(batch) + 1)
                if req.wake_budget_j + _EPS >= share:
                    batch.append(req)
                else:
                    budget_blocked = True
                    block_reason[req.id] = "wake-budget"
            share = wake_energy_j / len(batch) if batch else 0.0
            return batch, share, carbon_blocked, budget_blocked

        def next_carbon_ok_time(now: float) -> float | None:
            """First time > now when intensity falls to the threshold."""
            step = 30.0
            t = now + step
            prev = now
            while t <= horizon:
                if carbon_curve(t) <= CARBON_THRESHOLD_G_PER_KWH:
                    lo, hi = prev, t
                    for _ in range(24):
                        mid = (lo + hi) / 2.0
                        if carbon_curve(mid) <= CARBON_THRESHOLD_G_PER_KWH:
                            hi = mid
                        else:
                            lo = mid
                    return hi
                prev = t
                t += step
            return None

        def run_decision(now: float) -> None:
            nonlocal wakes, wake_energy_total, carbon_g, seq
            nonlocal pending_decision_time, pending_decision_kind
            pending_decision_time = None
            pending_decision_kind = None
            try_dispatch(now)
            if now + wake_latency_s > horizon + _EPS:
                return  # a wake now could not start serving in-horizon
            carbon_blocked_any = False
            while queued_ids and len(queued_ids) > waking_free_capacity():
                srv = next((s for s in servers if s.mode == "asleep"), None)
                if srv is None:
                    break
                batch, share, carbon_blocked, _budget = select_batch(now)
                carbon_blocked_any = carbon_blocked_any or carbon_blocked
                if not batch:
                    break
                # Initiate the wake.
                accrue(srv, now)
                srv.set_mode("waking", None)
                srv.reserved = list(batch)
                srv.state.queue_len = len(batch)
                srv.sleep_token += 1
                wakes += 1
                wake_energy_total += wake_energy_j
                comp[3] += wake_energy_j
                carbon_g += (wake_energy_j / 3.6e6) * carbon_curve(now)
                for req in batch:
                    queued_ids.discard(req.id)
                    charges[req.id] = (share, True)
                    block_reason.pop(req.id, None)
                heappush(
                    events,
                    (now + wake_latency_s, _P_CAPACITY, seq, "wake_ready", srv.state.id),
                )
                seq += 1

            if not queued_ids:
                return
            if not any(s.mode == "asleep" for s in servers):
                return
            if len(queued_ids) <= waking_free_capacity():
                return
            # Nobody could be woken for the remaining queue right now.
            # Schedule the next check: carbon fall / deadline override
            # for carbon deferral, otherwise a retry after another
            # batching window (more arrivals may make a batch
            # affordable), bounded by the head's deadline.
            head = queue_head()
            if head is None:
                return
            retry_at = None
            kind = "retry"
            if carbon_blocked_any:
                kind = "carbon"
                candidates_t = []
                ok_t = next_carbon_ok_time(now)
                if ok_t is not None:
                    candidates_t.append(ok_t)
                # Deadline override moment for the earliest-deadline
                # carbon-aware queued request we can see.
                override = None
                scanned = 0
                for req in queue:
                    if req.id not in queued_ids:
                        continue
                    scanned += 1
                    if scanned > max(1000, 20 * slots):
                        break
                    if req.carbon_aware:
                        t = req.arrival_s + req.max_wait_s - wake_latency_s
                        if t > now + _EPS:
                            override = t if override is None else min(override, t)
                if override is not None:
                    candidates_t.append(override)
                # No in-horizon moment helps: park the timer at the
                # horizon so further carbon-aware arrivals do not each
                # trigger a fresh scan. A non-carbon arrival can still
                # pull the decision forward (see maybe_schedule_wake).
                retry_at = min(candidates_t) if candidates_t else horizon
            if retry_at is None and batch_window_s > 0:
                retry_at = now + batch_window_s
                bound = head.arrival_s + head.max_wait_s - wake_latency_s
                if bound > now + _EPS:
                    retry_at = min(retry_at, bound)
            if retry_at is not None and retry_at > now + _EPS and retry_at <= horizon:
                schedule_decision(retry_at, kind)

        # --------------------------------------------------------------
        # Sleep timers
        # --------------------------------------------------------------
        def maybe_schedule_sleep(srv: _Server, now: float) -> None:
            nonlocal seq
            if not sleepy or srv.mode != "awake" or srv.busy > 0:
                return
            if srv.idle_since is None:
                srv.idle_since = now
            sleep_at = srv.idle_since + sleep_after_s
            srv.sleep_token += 1
            heappush(
                events,
                (max(now, sleep_at), _P_SLEEP, seq, "sleep", (srv.state.id, srv.sleep_token)),
            )
            seq += 1

        # --------------------------------------------------------------
        # Main event loop. Arrivals are consumed from a sorted list;
        # at equal timestamps arrivals go first so a request arriving
        # exactly when a batch decision fires can join that batch.
        # --------------------------------------------------------------
        ordered = sorted(requests, key=lambda r: (r.arrival_s, r.id))
        idx = 0
        n = len(ordered)

        while True:
            next_arrival_t = ordered[idx].arrival_s if idx < n else math.inf
            next_event_t = events[0][0] if events else math.inf
            if next_arrival_t <= next_event_t and next_arrival_t <= horizon:
                now = next_arrival_t
                req = ordered[idx]
                idx += 1
                if not queued_ids:
                    srv = awake_free_server()
                    if srv is not None:
                        start_service(srv, req, now)
                        continue
                queue.append(req)
                queued_ids.add(req.id)
                try_dispatch(now)
                if req.id in queued_ids:
                    deadline = req.arrival_s + req.max_wait_s
                    if deadline <= horizon:
                        heappush(events, (deadline, _P_DEADLINE, seq, "deadline", req))
                        seq += 1
                    maybe_schedule_wake(now, req)
                elif queued_ids:
                    maybe_schedule_wake(now, req)
                continue
            if next_event_t > horizon or next_event_t == math.inf:
                break
            now, _prio, _seq, kind, payload = heappop(events)
            if kind == "complete":
                srv = servers[payload]
                accrue(srv, now)
                srv.busy -= 1
                srv.last_busy_s = now
                if srv.busy == 0:
                    srv.idle_since = now
                if queued_ids:
                    try_dispatch(now)
                    if queued_ids:
                        maybe_schedule_wake(now, None)
                if srv.busy == 0:
                    maybe_schedule_sleep(srv, now)
            elif kind == "wake_ready":
                srv = servers[payload]
                accrue(srv, now)
                srv.set_mode("awake", now)
                srv.idle_since = now
                reserved = srv.reserved
                srv.reserved = []
                srv.state.queue_len = 0
                for req in reserved:
                    # Batch selection guaranteed start by deadline.
                    start_service(srv, req, now)
                if queued_ids:
                    try_dispatch(now)
                    if queued_ids:
                        maybe_schedule_wake(now, None)
                if srv.busy == 0:
                    maybe_schedule_sleep(srv, now)
            elif kind == "decision":
                if payload == decision_token and pending_decision_time is not None:
                    run_decision(now)
            elif kind == "sleep":
                server_id, token = payload
                srv = servers[server_id]
                if (
                    token == srv.sleep_token
                    and srv.mode == "awake"
                    and srv.busy == 0
                    and srv.idle_since is not None
                    and now + _EPS >= srv.idle_since + sleep_after_s
                ):
                    # Queued requests would have been dispatched to this
                    # idle server already, so sleeping strands nobody
                    # who could have used it for free.
                    accrue(srv, now)
                    srv.set_mode("asleep", None)
                    srv.idle_since = None
                    if queued_ids:
                        maybe_schedule_wake(now, None)
            elif kind == "deadline":
                req = payload
                if req.id in queued_ids:
                    drop(req, now, block_reason.get(req.id, "max-wait-expired"))

        # --------------------------------------------------------------
        # Horizon close-out: accrue energy to the horizon, drop whatever
        # never started, and record arrivals beyond the horizon.
        # --------------------------------------------------------------
        for srv in servers:
            accrue(srv, horizon)
            srv.state.last_busy_s = srv.last_busy_s
        for req in list(queue):
            if req.id in queued_ids:
                drop(req, horizon, block_reason.get(req.id, "horizon-ended"))
        for srv in servers:
            for req in srv.reserved:
                drop(req, horizon, "horizon-ended")
            srv.reserved = []
            srv.state.queue_len = 0
        while idx < n:
            req = ordered[idx]
            idx += 1
            outcomes[req.id] = Outcome(
                req.id, False, None, 0.0, False, 0.0, "arrival-after-horizon"
            )

        self.energy_components_j = {
            "idle": comp[0],
            "busy": comp[1],
            "sleep": comp[2],
            "wake": comp[3],
        }
        if latencies:
            ordered_lat = sorted(latencies)
            mean_latency = sum(ordered_lat) / len(ordered_lat)
            rank = max(1, math.ceil(0.95 * len(ordered_lat)))
            p95_latency = ordered_lat[rank - 1]
        else:
            mean_latency = 0.0
            p95_latency = 0.0
        awake_fraction = (
            min(1.0, max(0.0, awake_seconds / (self.n_servers * horizon)))
            if horizon > 0
            else 0.0
        )
        return SimResult(
            policy=self.policy,
            energy_j=comp[0] + comp[1] + comp[2] + comp[3],
            carbon_g=carbon_g,
            served=served_count,
            dropped=len(outcomes) - served_count,
            mean_latency_s=mean_latency,
            p95_latency_s=p95_latency,
            wakes=wakes,
            wake_energy_j=wake_energy_total,
            server_awake_fraction=awake_fraction,
            outcomes=[outcomes[r.id] for r in requests],
        )
