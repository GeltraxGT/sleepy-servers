# Sleepy Servers — binding contract

Energy-aware backend protocol: servers sleep, wake on demand, requests carry
wake budgets, batching windows trade latency for energy; carbon-aware scheduling.
Simulation + scheduler, Python stdlib only. Energy model = stated assumptions.

## Slices (disjoint files)
- A (core): `sleepy/__init__.py`, `sleepy/model.py`, `sleepy/scheduler.py`,
  `sleepy/sim.py`, `tests/test_core.py`
- B (spec+bench+CLI): `SPEC.md`, `bench/benchmark.py`, `bench/results.json`
  (placeholder until integration), `bin/sleepy`, `tests/test_bench.py`
- C (demo): `web/index.html`, `web/sleepy.js`, `web/style.css` (optional inline),
  `tests/test_demo.py`
Integration (coordinator): README.md, real bench results, screenshots/GIF, favicon.

## Core API (Slice A must provide exactly; B/C code against this)
```python
# sleepy/model.py
@dataclass(frozen=True) class ServerSpec: idle_w=65.0; busy_w=180.0; sleep_w=4.0; wake_energy_j=900.0; wake_latency_s=8.0; capacity_rps=50.0; sleep_after_s=60.0
@dataclass(frozen=True) class Request: id:int; arrival_s:float; service_s:float; wake_budget_j:float; max_wait_s:float; carbon_aware:bool=False
# states: "awake" | "waking" | "asleep"
@dataclass class ServerState: id:int; state:str; awake_since:float|None; last_busy_s:float; queue_len:int
@dataclass class Outcome: request_id:int; served:bool; latency_s:float|None; waited_s:float; woke_server:bool; wake_energy_charged_j:float; reason:str
@dataclass class SimResult: policy:str; energy_j:float; carbon_g:float; served:int; dropped:int; mean_latency_s:float; p95_latency_s:float; wakes:int; wake_energy_j:float; server_awake_fraction:float; outcomes:list
# sleepy/scheduler.py
class Scheduler:  # policy in {"always-on","sleepy","sleepy-carbon"}
    def __init__(self, n_servers:int, spec:ServerSpec=ServerSpec(), policy:str="sleepy", batch_window_s:float=20.0, carbon_curve=None): ...
    def run(self, requests:list[Request], horizon_s:float) -> SimResult: ...
# sleepy/sim.py
def diurnal_workload(hours=24.0, peak_rps=120.0, seed=42) -> tuple[list[Request], float]  # (requests, horizon_s)
def carbon_intensity_g_per_kwh(t_s:float) -> float  # diurnal curve, stated assumption
def compare(n_servers=4, hours=24.0, seed=42) -> dict  # policy -> summary dict (JSON-serialisable)
```

## Invariants (tests must prove)
1. Budget respect: a wake is charged to a request only if wake_energy_j <= its
   wake_budget_j (split across batched requests: each share <= its budget).
   Requests that cannot afford / will not wait are dropped or deferred, never
   silently served by an unaffordable wake.
2. max_wait_s respected: served requests wait <= max_wait_s (+ service);
   expired queued requests drop with reason, never served late silently.
3. Energy accounting: total = idle+busy+sleep+wake components, >= wake_energy_j,
   always-on >= sleepy energy on diurnal workload (or honest exception reported).
4. Determinism: same seed -> identical results. No wall clock, no global RNG.
5. Carbon-aware policy never wakes for carbon_aware requests above a stated
   intensity threshold unless max_wait would expire (deadline override).
6. Capacity: a server never exceeds capacity_rps concurrency model stated in SPEC.

## Rules
Python stdlib only. unittest, 3.10+3.12. Identity GeltraxGT
<88043201+GeltraxGT@users.noreply.github.com>. Push branches via
~/workspace/ci-healer-tools/api_push.py <clone> <branch> sleepy-servers.
Never credentials. No backdating. Demo: labelled simulation, loading state,
reduced-motion, status in words not colour alone, zero external resources.
