# Sleepy Servers Protocol

**Status:** Experimental simulation specification
**Version:** 0.1
**Scope:** Energy-aware backend scheduling simulation. This document defines
the protocol model implemented by the simulator in this repository. It is not
a wire protocol for production hardware, and its energy figures are stated
assumptions, not measured hardware values.

## Abstract

Sleepy Servers is an energy-aware backend protocol in which servers sleep
during low demand and wake on demand. Each request carries a *wake budget* —
the maximum wake energy, in joules, that may be charged to it — and a maximum
wait. A scheduler may hold requests in a short *batching window* so that one
wake serves many requests and its cost is split between them. An optional
carbon-aware policy additionally defers deferrable work away from periods of
high grid carbon intensity, subject to each request's deadline. The protocol
trades latency and some dropped or deferred requests for lower idle energy;
it makes that trade explicit, budgeted, and auditable rather than silent.

## 1. Introduction

Conventional backends keep every server awake so that the next request is
served immediately. At diurnal troughs that means paying full idle power for
capacity nobody is using. Sleepy Servers instead treats wakefulness as a
resource that requests must justify:

- a server that has been idle long enough **sleeps**, drawing sleep power
  instead of idle power;
- waking a server costs energy and time, and that cost is **charged against
  the wake budgets** of the requests that caused the wake;
- requests that cannot afford a wake, or will not wait for one, are
  **dropped or deferred with a stated reason** — never silently served by a
  wake they did not budget for, and never served late without saying so;
- batching amortises one wake across many requests;
- carbon-aware scheduling can shift deferrable work to cleaner periods.

This specification defines the states, messages, budget semantics, batching
rules, carbon-aware scheduling, the energy model, and the abuse cases the
design must resist. Section 12 lists what the model deliberately does not
claim.

## 2. Terminology

The key words **MUST**, **MUST NOT**, **SHOULD**, **SHOULD NOT**, and **MAY**
are to be interpreted as in RFC 2119: MUST is an absolute requirement of this
specification, SHOULD is a strong recommendation that may be departed from
only for a documented reason, and MAY is genuinely optional.

- **Server** — one schedulable unit of capacity. A fleet has `n_servers`
  servers with identical specifications in this version.
- **Request** — one unit of work with an arrival time, a service time, a wake
  budget, and a maximum wait (Section 5.1).
- **Wake** — a transition of a server from `asleep` to `awake`, via `waking`.
  A wake costs `wake_energy_j` joules and takes `wake_latency_s` seconds.
- **Wake budget** — `wake_budget_j`, the maximum wake energy that may be
  charged to a single request.
- **Batch** — a set of queued requests released together to justify one wake
  or to fill one server.
- **Batching window** — `batch_window_s`, the longest time the scheduler
  holds a request purely to accumulate a batch.
- **Policy** — one of `always-on`, `sleepy`, or `sleepy-carbon`
  (Section 8).
- **Carbon intensity** — grams of CO₂-equivalent per kilowatt-hour
  (g/kWh) at a given simulated time, from the stated curve in Section 9.
- **Served / dropped** — a request is served if it completes service; it is
  dropped if the scheduler refuses or expires it, always with a reason.
- **Latency** — completion time minus arrival time, including waiting,
  waking, queueing, and service. **Waited** time excludes service itself.

## 3. Model overview

Time is simulated, deterministic, and seeded: the same seed and inputs MUST
produce identical results, with no wall-clock or global-RNG dependence. The
reference workload is diurnal — demand rises to a daytime peak and falls to a
night trough over 24 hours — because that shape is where sleeping pays.

At any moment each server is in exactly one sleep state (Section 4). The
scheduler assigns arriving requests to awake servers with spare capacity,
queues them for a batch or a wake, or drops them under the rules below. Every
request produces exactly one outcome recording whether it was served, its
latency, how long it waited, whether it woke a server, how much wake energy
was charged to it, and a human-readable reason.

## 4. Sleep states

| State    | Meaning                                             | Power draw |
|----------|-----------------------------------------------------|------------|
| `awake`  | Accepting and serving requests.                     | `idle_w` when empty, `busy_w` while serving |
| `waking` | Transitioning from sleep; not yet accepting work.   | Accounted via the one-off `wake_energy_j` charge |
| `asleep` | Powered down; accepts nothing until woken.          | `sleep_w` |

Transitions:

1. `awake → asleep`: an awake server with an empty queue that has been idle
   for at least `sleep_after_s` seconds SHOULD sleep, under the `sleepy`
   and `sleepy-carbon` policies. Under `always-on` servers MUST NOT sleep.
2. `asleep → waking`: only on an authorised wake (Section 5), i.e. a batch
   whose members can collectively afford the wake under Section 6.
3. `waking → awake`: after `wake_latency_s` seconds. Requests assigned to
   the wake wait for this transition; their wait counts against
   `max_wait_s`.
4. `awake → awake`: serving, queueing, and idle-but-not-yet-asleep are all
   the `awake` state; `awake_since` and `last_busy_s` distinguish them.

A server MUST NOT be woken speculatively without a charged request or batch:
unbudgeted wakes would defeat the budget invariant. Implementations SHOULD
apply hysteresis (the `sleep_after_s` delay, plus a minimum awake dwell) so
a server does not flap between states around a demand threshold; every flap
pays the full wake energy again.

**Capacity model.** A server admits at most `capacity_rps` requests in
service concurrently. Requests beyond that queue on the server or elsewhere
in the fleet; a server MUST NOT exceed this concurrency cap. (The field name
keeps the "requests per second" flavour of the reference specification; in
this simulation it is a concurrency cap, stated here so the invariant is
checkable.)

## 5. Wake protocol messages

The simulator passes these as data structures, but they are specified as
messages so the protocol can be reasoned about independently of the code.

### 5.1 Request submission — `REQUEST`

| Field            | Type  | Meaning |
|------------------|-------|---------|
| `id`             | int   | Unique request identifier. |
| `arrival_s`      | float | Simulated arrival time, seconds from horizon start. |
| `service_s`      | float | Service time once a server starts on it. |
| `wake_budget_j`  | float | Maximum wake energy chargeable to this request. `0` means "only serve me if a server is already awake". |
| `max_wait_s`     | float | Maximum time the request will wait before service starts. |
| `carbon_aware`   | bool  | Whether the request consents to carbon-based deferral (default `false`). |

### 5.2 Wake request — `WAKE_REQUEST`

Sent by the scheduler to an `asleep` server when a batch justifies a wake.

| Field            | Meaning |
|------------------|---------|
| `server_id`      | The server being woken. |
| `batch`          | The request ids whose budgets fund the wake. |
| `shares_j`       | Per-request wake-energy shares; MUST satisfy Section 6. |
| `issued_s`       | Simulated time the wake was issued. |

### 5.3 Wake acknowledgement — `WAKE_ACK`

Sent when the server reaches `awake`, `wake_latency_s` after the
`WAKE_REQUEST`. The batch is then admitted subject to the capacity model;
batch members whose `max_wait_s` expired during the wake MUST be dropped
with reason rather than served late.

### 5.4 Outcome — `OUTCOME`

One per request, terminal: `served` (bool), `latency_s` (null if dropped),
`waited_s`, `woke_server` (bool), `wake_energy_charged_j`, and `reason`
(e.g. served on an awake server, served after a funded wake, dropped:
budget, dropped: max wait expired, deferred past horizon under carbon
policy). Reasons are part of the protocol: a drop without a reason is a bug.

### 5.5 Sequence

```text
client        scheduler              server (asleep)
  |  REQUEST     |                        |
  |------------->|  queue / batch window  |
  |              |  WAKE_REQUEST(batch,   |
  |              |    shares within       |
  |              |    every budget)       |
  |              |----------------------->|  waking…
  |              |  WAKE_ACK              |
  |              |<-----------------------|
  |  OUTCOME     |  serve batch           |
  |<-------------|                        |
```

If no awake server has capacity and no affordable batch forms before
`max_wait_s` expires, the scheduler MUST emit a dropped `OUTCOME` instead of
issuing an unaffordable `WAKE_REQUEST`.

## 6. Wake budget semantics

1. A wake costing `wake_energy_j` MAY be charged to a single request only if
   `wake_energy_j <= wake_budget_j` for that request.
2. A wake MAY be split across a batch: each member is charged a share, the
   shares MUST sum to `wake_energy_j`, and **each share MUST be at most that
   member's `wake_budget_j`**. Equal shares are the reference behaviour; any
   other split must still respect every individual budget.
3. A request MUST NOT be charged for a wake it did not cause or join, and
   MUST NOT be charged more than once for the same wake.
4. A request that cannot afford its share, or whose `max_wait_s` cannot
   cover batching plus `wake_latency_s`, MUST be dropped or deferred with a
   reason. It MUST NOT be silently served by a wake it could not afford,
   and MUST NOT be served after waiting longer than `max_wait_s` (plus its
   own service time).
5. Budgets are denominated in joules of wake energy only. Idle, busy, and
   sleep energy are fleet costs accounted in totals (Section 10), not charged
   to individual requests in this version.
6. A zero budget is meaningful and MUST be honoured: such a request is
   served only by capacity that is already awake (or woken by others'
   budgets, if it joins their batch at a zero share only when the remaining
   shares still cover the wake within their budgets).

## 7. Batching

Batching trades latency for energy: holding requests briefly lets one wake —
or one already-awake server — absorb work that would otherwise justify
several wakes.

- The scheduler MAY hold a queued request for up to `batch_window_s`
  (reference default 20 s) to accumulate a batch, provided the hold cannot
  push the request past its `max_wait_s`.
- A batch SHOULD be released early when it is large enough to fill a server,
  when its oldest member approaches `max_wait_s`, or when an awake server
  gains spare capacity.
- Batching MUST NOT be used to delay a request that an awake server could
  serve immediately, unless the policy is explicitly carbon-deferring it
  (Section 9) and it consented via `carbon_aware`.
- Wake shares for a batched wake follow Section 6 rule 2. Larger batches
  therefore make wakes affordable to smaller budgets — that is the point —
  but a batch MUST NOT include a member whose budget is below its share.

## 8. Scheduling policies

- **`always-on`** — baseline. Servers never sleep; requests are served as
  capacity allows. No wake energy is ever charged. This is the comparison
  point, not a recommendation.
- **`sleepy`** — servers sleep after `sleep_after_s` idle; wakes are funded
  by request budgets, with batching. Requests that cannot afford or await a
  wake are dropped with reasons.
- **`sleepy-carbon`** — `sleepy`, plus carbon-aware deferral (Section 9) for
  requests that opted in.

On the diurnal reference workload, `sleepy` is expected to use no more total
energy than `always-on`; if a run ever shows otherwise, that exception MUST
be reported honestly rather than tuned away, because wake costs can in
principle exceed idle savings under bursty, sleep-hostile demand.

## 9. Carbon-aware scheduling

Carbon intensity is a stated diurnal curve,
`carbon_intensity_g_per_kwh(t_s)`, peaking when the simulated grid is
dirtiest and troughing when it is cleanest. It is an assumption for
comparing policies, not a forecast for any real grid.

- Under `sleepy-carbon`, the scheduler MUST NOT wake a server solely for
  `carbon_aware` requests while intensity is above the stated threshold of
  **400 g/kWh**, unless waiting would breach a member's `max_wait_s` — the
  **deadline override**. Deadlines beat carbon: a request is never sacrificed
  to the curve.
- Non-`carbon_aware` requests MUST NOT be carbon-deferred; consent is
  per-request.
- Carbon accounting multiplies energy consumed in each interval by the
  intensity at that time, so *when* energy is spent matters, not only how
  much. Deferral that merely moves the same energy to a cleaner interval
  reduces carbon without reducing joules, and reports MUST keep the two
  quantities distinct.

## 10. Energy model and assumptions

Energy accounting is component-wise and MUST reconcile:
`total = idle + busy + sleep + wake`, and total energy MUST be at least the
wake component. The reference server specification is:

| Parameter         | Value   | Unit | Meaning |
|-------------------|---------|------|---------|
| `idle_w`          | 65      | W    | Awake, serving nothing |
| `busy_w`          | 180     | W    | Awake, serving at least one request |
| `sleep_w`         | 4       | W    | Asleep |
| `wake_energy_j`   | 900     | J    | One-off energy per wake |
| `wake_latency_s`  | 8       | s    | Time from `WAKE_REQUEST` to `WAKE_ACK` |
| `capacity_rps`    | 50      | req  | Max concurrent in-service requests per server |
| `sleep_after_s`   | 60      | s    | Idle time before an awake server sleeps |
| `batch_window_s`  | 20      | s    | Default batching window (scheduler parameter) |
| Carbon threshold  | 400     | g/kWh| Above this, carbon-aware wakes defer (Section 9) |

**Honesty statement.** These are stated assumptions chosen to be plausible
for a small server, not measured hardware values. No physical machine was
instrumented for this project. Results therefore support *relative*
comparisons between policies under these assumptions — "sleepy used X% less
energy than always-on in this simulation" — and MUST NOT be quoted as
predictions for any real fleet. Sensitivity to the assumptions (especially
`idle_w`, `sleep_w`, and `wake_energy_j`) matters more than any single
headline number.

## 11. Security and abuse considerations

- **Wake-budget griefing.** An attacker who can submit requests with large
  budgets can keep the fleet awake and burn energy — the budget mechanism
  makes this *visible and chargeable*, but a deployment MUST authenticate
  budget claims and rate-limit wakes per tenant, or budgets are just
  attacker-controlled numbers. Conversely, floods of zero-budget requests
  must not starve budgeted work of queue space.
- **Thundering herd.** When a batching window closes or carbon intensity
  drops below threshold, many queued requests may simultaneously justify
  wakes. Schedulers SHOULD stagger wake issuance, cap concurrent `waking`
  servers, and add jitter to batch release so the fleet does not wake all at
  once for a spike that one server could absorb.
- **Wake amplification.** A single cheap request MUST NOT be able to cause
  unbounded energy spend: one request funds at most its budget, and a wake
  requires shares covering the full wake cost (Section 6). Keep-alive
  trickles that reset `sleep_after_s` SHOULD be treated as the energy
  decision they are — attributed, metered, and rate-limited.
- **Budget forgery and fairness.** Shares are charged per outcome, so audits
  can reconcile charged wake energy against wakes issued. A deployment MUST
  ensure one tenant's batches cannot spend another tenant's budgets, and
  SHOULD apply fairness so one tenant's deferrable work cannot monopolise
  the clean-carbon windows.
- **Deadline honesty.** `max_wait_s` is a client claim; clients that inflate
  it get deferred more, clients that shrink it get dropped more. The
  scheduler MUST honour the stated value either way (Section 6 rule 4) and
  MUST NOT silently reinterpret it.

## 12. Honest limits

- This is a **simulation**. Energy and carbon numbers come from the stated
  assumptions in Section 10, not from measured hardware or a real grid.
- The model has one server type, one concurrency cap, no network, storage,
  cooling, or power-supply losses, no partial sleep states, and no failure
  modes: servers never crash, wakes never fail, and service times are known
  in advance. Real systems violate all of these.
- Latency here is queueing plus wake plus service inside the simulator; it
  excludes client network time and says nothing about tail behaviour of a
  real deployment.
- Dropped requests are a designed outcome of tight budgets, not an error —
  but a policy that saves energy by dropping work users needed has not
  "won". Energy, carbon, latency, served, and dropped MUST be reported
  together, which is why the benchmark prints all of them side by side.
- Carbon-aware deferral only helps if the intensity curve resembles the
  grid actually serving the fleet and if deferred work genuinely tolerates
  the delay; the deadline override bounds the damage when it does not.
- Nothing here is a production protocol: there is no authentication, no wire
  format, and no multi-tenancy enforcement beyond the considerations in
  Section 11.

## 13. Conformance summary

An implementation conforms to this specification if it upholds, and its
tests demonstrate:

1. **Budget respect** — every wake share is within its request's budget;
   unaffordable wakes do not happen silently (Section 6).
2. **Wait respect** — served requests wait at most `max_wait_s`; expired
   requests drop with reasons (Sections 5–6).
3. **Energy accounting** — components reconcile to the total; `sleepy` vs
   `always-on` energy on the diurnal workload is reported as measured in
   simulation, exceptions included (Sections 8, 10).
4. **Determinism** — same seed, identical results.
5. **Carbon discipline** — no carbon-only wakes above 400 g/kWh for
   consenting requests except under deadline override (Section 9).
6. **Capacity** — no server exceeds the concurrency cap (Section 4).
