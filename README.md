# Sleepy Servers

Energy-aware backend protocol: **servers sleep, wake on demand, requests carry
wake budgets**, batching windows trade latency for energy, and carbon-aware
scheduling defers wakes while the grid is dirty.

> **Simulation with stated assumptions — not measured hardware.** Every energy
> number comes from the model in [SPEC.md](SPEC.md) §10 (idle 65 W, busy
> 180 W, sleep 4 W, wake 900 J / 8 s). Real machines differ; the protocol
> ideas are the point.

**Live demo:** https://geltraxgt.github.io/sleepy-servers/ ·
**Spec:** [SPEC.md](SPEC.md) · MIT

![Demo](docs/screenshots/demo.png)
![Farm sleeping and waking](docs/screenshots/demo.gif)

## The idea

Always-on backends burn idle power all night for a trickle of requests.
Sleepy Servers flips the default:

- Servers **sleep** after 60 s idle (4 W instead of 65 W).
- A request that needs a sleeping server carries a **wake budget** (joules it
  is willing to pay toward the 900 J wake cost) and a **max wait**.
- The scheduler holds a **batching window** (default 20 s) so waiting requests
  can jointly afford a wake, splitting the cost — each share must fit that
  request's budget, or it rides a later wake or drops honestly with a reason.
- **Carbon-aware** requests defer wakes while grid intensity is above
  400 g/kWh, unless their wait deadline is about to expire.

## Benchmark (real run, `bench/results.json`)

Diurnal workload, 4 servers, 24 h, seed 42, 1,427,880 requests.
Reproduce: `python3 bench/benchmark.py` (~30 s).

| policy | energy | carbon | mean latency | p95 | served | dropped | wakes |
|---|---:|---:|---:|---:|---:|---:|---:|
| always-on | 7.15 kWh | 2,606 g | 1.00 s | 1.54 s | 1,427,880 | 0 | 0 |
| **sleepy** | **4.12 kWh** | **1,646 g** | 1.00 s | 1.54 s | 1,427,880 | 0 | 3 |
| sleepy-carbon | 4.12 kWh | 1,646 g | 1.00 s | 1.54 s | 1,427,880 | 0 | 3 |

**−42.4% energy, −36.8% carbon, no latency cost at this scale** — the farm
sleeps through the night trough and wakes three times. Honest null result:
sleepy-carbon is identical here, because with 65% non-carbon-aware traffic the
wakes happen anyway and carbon-aware requests ride spare slots. The deferral
mechanics are proven in unit tests; this workload doesn't exercise them.

Low-traffic scenario (peak 6 req/s, 71,399 requests, same seed) shows the
tradeoff the headline hides:

| policy | energy | carbon | mean latency | p95 | dropped | wakes |
|---|---:|---:|---:|---:|---:|---:|
| always-on | 6.29 kWh | 2,221 g | 1.00 s | 1.54 s | 0 | 0 |
| sleepy | 1.76 kWh | 631 g | 1.12 s | 1.55 s | 3 | 167 |
| sleepy-carbon | 1.75 kWh | 628 g | 1.13 s | 1.55 s | 3 | 167 |

−72% energy, paid for with +0.12 s mean latency, 167 wakes, and 3 dropped
requests that could not afford or out-wait a wake. That is the real shape of
the bargain: batching windows and wake budgets decide who pays.

## Quickstart

```bash
git clone https://github.com/GeltraxGT/sleepy-servers
cd sleepy-servers
./bin/sleepy demo          # small policy comparison
./bin/sleepy bench         # full benchmark -> bench/results.json
python3 -m unittest discover -s tests -v
```

```python
from sleepy.sim import compare
print(compare(n_servers=4, hours=24.0, seed=42))
```

## Design

- `sleepy/model.py` — `ServerSpec`, `Request` (wake budget + max wait),
  `Outcome` (served/dropped with reason, wake energy charged).
- `sleepy/scheduler.py` — discrete-event scheduler; policies `always-on`,
  `sleepy`, `sleepy-carbon`; batching, budget-split pruning, carbon deferral
  with deadline override; energy components sum exactly to the total.
- `sleepy/sim.py` — seeded diurnal workload, carbon-intensity curve
  (190 g/kWh trough 07:00, 530 peak 19:00 — stated assumption), `compare()`.
- `web/` — labelled in-browser simulation of an 8-server farm over a day.
- [SPEC.md](SPEC.md) — RFC-style protocol: sleep states, wake messages,
  budget semantics, abuse cases (wake-budget griefing, thundering herd).

## Honest limits

Energy/carbon figures are a stated model, not measurements; wake cost and
latency vary wildly by hardware (VM suspend vs bare-metal S3 vs container
freeze). Single farm, no migration, no state-warmup cost beyond the wake lump,
no reliability model for sleep/wake cycling wear. Budgets are declared, not
paid — a real deployment needs accounting so budgets mean something. Carbon
curve is invented diurnal shape, not grid data.

## Future work

Wake-cost-aware placement across farms, learned batching windows, budget
pricing markets, real power measurement harness, sleep-state ladder
(light/deep/hibernate) with different wake costs.
