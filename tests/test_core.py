"""Core tests for the Sleepy Servers simulation (Slice A).

Proves the CONTRACT invariants: wake-budget respect including split
shares, max_wait respect, energy accounting, determinism, carbon
deferral with deadline override, and the capacity model.
"""

import json
import random
import unittest

from sleepy import (
    CARBON_THRESHOLD_G_PER_KWH,
    Scheduler,
    ServerSpec,
    carbon_intensity_g_per_kwh,
    compare,
    diurnal_workload,
)
from sleepy.model import Request


def req(rid, arrival, service=1.0, budget=1200.0, max_wait=300.0, carbon=False):
    return Request(
        id=rid,
        arrival_s=arrival,
        service_s=service,
        wake_budget_j=budget,
        max_wait_s=max_wait,
        carbon_aware=carbon,
    )


def outcome(result, rid):
    return next(o for o in result.outcomes if o.request_id == rid)


class TestModel(unittest.TestCase):
    def test_spec_defaults_match_contract(self):
        spec = ServerSpec()
        self.assertEqual(spec.idle_w, 65.0)
        self.assertEqual(spec.busy_w, 180.0)
        self.assertEqual(spec.sleep_w, 4.0)
        self.assertEqual(spec.wake_energy_j, 900.0)
        self.assertEqual(spec.wake_latency_s, 8.0)
        self.assertEqual(spec.capacity_rps, 50.0)
        self.assertEqual(spec.sleep_after_s, 60.0)
        self.assertEqual(spec.slots, 50)

    def test_invalid_spec_rejected(self):
        with self.assertRaises(ValueError):
            ServerSpec(capacity_rps=0)
        with self.assertRaises(ValueError):
            ServerSpec(idle_w=100.0, busy_w=50.0)
        with self.assertRaises(ValueError):
            ServerSpec(wake_energy_j=-1.0)

    def test_invalid_request_rejected(self):
        with self.assertRaises(ValueError):
            req(1, -1.0)
        with self.assertRaises(ValueError):
            req(1, 0.0, budget=-5.0)
        with self.assertRaises(ValueError):
            req(1, 0.0, max_wait=-1.0)

    def test_invalid_scheduler_args_rejected(self):
        with self.assertRaises(ValueError):
            Scheduler(0)
        with self.assertRaises(ValueError):
            Scheduler(1, policy="sometimes")
        with self.assertRaises(ValueError):
            Scheduler(1, batch_window_s=-1.0)

    def test_duplicate_ids_and_negative_horizon_rejected(self):
        scheduler = Scheduler(1)
        with self.assertRaises(ValueError):
            scheduler.run([req(1, 0.0), req(1, 1.0)], 100.0)
        with self.assertRaises(ValueError):
            scheduler.run([], -1.0)


class TestAlwaysOn(unittest.TestCase):
    def test_never_sleeps_never_wakes(self):
        scheduler = Scheduler(2, policy="always-on")
        result = scheduler.run([req(1, 0.0, service=10.0)], 100.0)
        self.assertEqual(result.wakes, 0)
        self.assertEqual(result.wake_energy_j, 0.0)
        self.assertEqual(result.server_awake_fraction, 1.0)
        self.assertTrue(outcome(result, 1).served)
        self.assertEqual(outcome(result, 1).wake_energy_charged_j, 0.0)
        # idle: 2 servers * 65 W * 100 s; busy: span 115 W * (1/50) * 10 s
        self.assertAlmostEqual(result.energy_j, 13000.0 + 23.0)
        self.assertTrue(all(s.state == "awake" for s in scheduler.servers))

    def test_capacity_queueing_fifo(self):
        spec = ServerSpec(capacity_rps=1)
        scheduler = Scheduler(1, spec=spec, policy="always-on")
        result = scheduler.run(
            [req(1, 0.0, service=10.0), req(2, 0.0, service=10.0), req(3, 0.0, service=10.0)],
            100.0,
        )
        self.assertEqual([outcome(result, i).waited_s for i in (1, 2, 3)], [0.0, 10.0, 20.0])
        self.assertEqual([outcome(result, i).latency_s for i in (1, 2, 3)], [10.0, 20.0, 30.0])

    def test_capacity_never_exceeded(self):
        spec = ServerSpec(capacity_rps=3)
        scheduler = Scheduler(1, spec=spec, policy="always-on")
        requests = [req(i, 0.0, service=10.0, max_wait=1000.0) for i in range(1, 21)]
        result = scheduler.run(requests, 200.0)
        self.assertEqual(result.served, 20)
        # Sweep service intervals; concurrency must stay <= 3 slots.
        events = []
        for o in result.outcomes:
            events.append((o.waited_s, 1))
            events.append((o.waited_s + 10.0, -1))
        concurrent = peak = 0
        for _t, delta in sorted(events, key=lambda e: (e[0], e[1])):
            concurrent += delta
            peak = max(peak, concurrent)
        self.assertLessEqual(peak, 3)

    def test_max_wait_drop_with_reason(self):
        spec = ServerSpec(capacity_rps=1)
        scheduler = Scheduler(1, spec=spec, policy="always-on")
        result = scheduler.run(
            [
                req(1, 0.0, service=100.0),
                req(2, 0.0, service=1.0, max_wait=10.0),
                req(3, 50.0, service=1.0, max_wait=60.0),
            ],
            200.0,
        )
        dropped = outcome(result, 2)
        self.assertFalse(dropped.served)
        self.assertEqual(dropped.reason, "max-wait-expired")
        self.assertEqual(dropped.waited_s, 10.0)
        self.assertIsNone(dropped.latency_s)
        self.assertTrue(outcome(result, 3).served)
        self.assertEqual(outcome(result, 3).waited_s, 50.0)

    def test_served_exactly_at_deadline(self):
        spec = ServerSpec(capacity_rps=1)
        scheduler = Scheduler(1, spec=spec, policy="always-on")
        result = scheduler.run(
            [req(1, 0.0, service=10.0), req(2, 0.0, service=1.0, max_wait=10.0)],
            100.0,
        )
        self.assertTrue(outcome(result, 2).served)
        self.assertEqual(outcome(result, 2).waited_s, 10.0)

    def test_busy_power_proportional_to_utilisation(self):
        spec = ServerSpec(capacity_rps=2)
        one = Scheduler(1, spec=spec, policy="always-on").run(
            [req(1, 0.0, service=10.0)], 10.0
        )
        two = Scheduler(1, spec=spec, policy="always-on").run(
            [req(1, 0.0, service=10.0), req(2, 0.0, service=10.0)], 10.0
        )
        # idle 65*10=650; busy span 115 W at utilisation 1/2 resp. 2/2.
        self.assertAlmostEqual(one.energy_j, 650.0 + 575.0)
        self.assertAlmostEqual(two.energy_j, 650.0 + 1150.0)

    def test_latency_statistics(self):
        scheduler = Scheduler(1, policy="always-on")
        requests = [req(i, 0.0, service=float(i)) for i in range(1, 21)]
        result = scheduler.run(requests, 100.0)
        self.assertAlmostEqual(result.mean_latency_s, 10.5)
        self.assertEqual(result.p95_latency_s, 19.0)  # nearest-rank


class TestSleepy(unittest.TestCase):
    def test_single_request_wakes_and_pays_full_wake(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run([req(1, 0.0)], 100.0)
        o = outcome(result, 1)
        self.assertTrue(o.served)
        self.assertTrue(o.woke_server)
        self.assertEqual(o.wake_energy_charged_j, 900.0)
        self.assertEqual(o.waited_s, 8.0)  # wake latency
        self.assertEqual(o.latency_s, 9.0)
        self.assertEqual(result.wakes, 1)

    def test_batch_window_delays_wake(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=20.0)
        result = scheduler.run([req(1, 0.0)], 200.0)
        self.assertEqual(outcome(result, 1).waited_s, 28.0)  # window + latency

    def test_batch_window_bounded_by_deadline(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=20.0)
        result = scheduler.run([req(1, 0.0, max_wait=10.0)], 200.0)
        o = outcome(result, 1)
        self.assertTrue(o.served)
        self.assertEqual(o.waited_s, 10.0)  # decided at t=2, starts at deadline

    def test_max_wait_shorter_than_wake_latency_drops(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run([req(1, 0.0, max_wait=5.0)], 100.0)
        o = outcome(result, 1)
        self.assertFalse(o.served)
        self.assertEqual(o.reason, "max-wait-expired")
        self.assertEqual(result.wakes, 0)

    def test_unaffordable_solo_wake_drops_with_budget_reason(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run([req(1, 0.0, budget=100.0, max_wait=30.0)], 100.0)
        o = outcome(result, 1)
        self.assertFalse(o.served)
        self.assertEqual(o.reason, "wake-budget")
        self.assertEqual(o.waited_s, 30.0)
        self.assertEqual(o.wake_energy_charged_j, 0.0)
        self.assertEqual(result.wakes, 0)
        self.assertAlmostEqual(result.energy_j, 4.0 * 100.0)  # sleep only

    def test_wake_energy_split_across_batch(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=20.0)
        result = scheduler.run(
            [req(1, 0.0, budget=500.0), req(2, 5.0, budget=500.0)], 200.0
        )
        # Neither can afford 900 alone; batched share is 450 each.
        self.assertEqual(result.wakes, 1)
        for rid, waited in ((1, 28.0), (2, 23.0)):
            o = outcome(result, rid)
            self.assertTrue(o.served)
            self.assertTrue(o.woke_server)
            self.assertEqual(o.wake_energy_charged_j, 450.0)
            self.assertLessEqual(o.wake_energy_charged_j, 500.0)
            self.assertEqual(o.waited_s, waited)

    def test_low_budget_excluded_then_served_free_by_awake_server(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run(
            [
                req(1, 0.0, budget=100.0),
                req(2, 0.0, budget=1000.0),
                req(3, 0.0, budget=1000.0),
            ],
            200.0,
        )
        self.assertEqual(result.wakes, 1)
        self.assertEqual(outcome(result, 2).wake_energy_charged_j, 450.0)
        self.assertEqual(outcome(result, 3).wake_energy_charged_j, 450.0)
        free = outcome(result, 1)
        self.assertTrue(free.served)  # spare slot, no wake charge
        self.assertFalse(free.woke_server)
        self.assertEqual(free.wake_energy_charged_j, 0.0)
        self.assertEqual(free.waited_s, 8.0)

    def test_low_budget_drops_when_no_spare_capacity(self):
        spec = ServerSpec(capacity_rps=2)
        scheduler = Scheduler(1, spec=spec, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run(
            [
                req(1, 0.0, budget=100.0, max_wait=50.0),
                req(2, 0.0, service=100.0, budget=1000.0),
                req(3, 0.0, service=100.0, budget=1000.0),
            ],
            300.0,
        )
        o = outcome(result, 1)
        self.assertFalse(o.served)
        self.assertEqual(o.reason, "wake-budget")
        self.assertEqual(o.waited_s, 50.0)

    def test_later_arrival_can_complete_affordable_batch(self):
        requests = [req(1, 0.0, budget=500.0), req(2, 15.0, budget=500.0)]
        batched = Scheduler(1, policy="sleepy", batch_window_s=20.0).run(requests, 200.0)
        immediate = Scheduler(1, policy="sleepy", batch_window_s=0.0).run(requests, 200.0)
        self.assertEqual(outcome(batched, 1).waited_s, 28.0)
        # With no window the first decision fails on budget; the second
        # arrival re-triggers a decision that now affords the split.
        self.assertEqual(outcome(immediate, 1).waited_s, 23.0)
        self.assertTrue(all(o.served for o in immediate.outcomes))

    def test_full_batch_wakes_without_waiting_for_window(self):
        spec = ServerSpec(capacity_rps=2)
        scheduler = Scheduler(1, spec=spec, policy="sleepy", batch_window_s=100.0)
        result = scheduler.run([req(1, 0.0), req(2, 0.0)], 300.0)
        self.assertEqual(outcome(result, 1).waited_s, 8.0)

    def test_sleeps_after_idle_and_rewakes(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run([req(1, 0.0), req(2, 200.0)], 300.0)
        self.assertEqual(result.wakes, 2)
        self.assertEqual(outcome(result, 2).wake_energy_charged_j, 900.0)
        self.assertEqual(scheduler.servers[0].state, "asleep")

    def test_arrival_before_sleep_timeout_is_free(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run([req(1, 0.0), req(2, 50.0)], 200.0)
        self.assertEqual(result.wakes, 1)
        o = outcome(result, 2)
        self.assertTrue(o.served)
        self.assertFalse(o.woke_server)
        self.assertEqual(o.waited_s, 0.0)
        self.assertEqual(o.wake_energy_charged_j, 0.0)

    def test_parallel_wakes_when_capacity_demands(self):
        spec = ServerSpec(capacity_rps=1)
        scheduler = Scheduler(2, spec=spec, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run([req(1, 0.0), req(2, 0.0)], 200.0)
        self.assertEqual(result.wakes, 2)
        self.assertTrue(all(o.served and o.waited_s == 8.0 for o in result.outcomes))

    def test_extra_servers_stay_asleep(self):
        scheduler = Scheduler(4, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run([req(1, 0.0), req(2, 1.0)], 200.0)
        self.assertEqual(result.wakes, 1)
        self.assertLess(result.server_awake_fraction, 0.25)

    def test_waking_spare_capacity_prevents_second_wake(self):
        spec = ServerSpec(capacity_rps=10)
        scheduler = Scheduler(2, spec=spec, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run(
            [req(1, 0.0, budget=1200.0), req(2, 1.0, budget=10.0)], 200.0
        )
        self.assertEqual(result.wakes, 1)
        o = outcome(result, 2)
        self.assertTrue(o.served)
        self.assertEqual(o.wake_energy_charged_j, 0.0)
        self.assertEqual(o.waited_s, 7.0)

    def test_zero_wake_latency_starts_immediately(self):
        spec = ServerSpec(wake_latency_s=0.0)
        scheduler = Scheduler(1, spec=spec, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run([req(1, 0.0)], 100.0)
        self.assertEqual(outcome(result, 1).waited_s, 0.0)


class TestEnergyAccounting(unittest.TestCase):
    def test_components_sum_to_total(self):
        scheduler = Scheduler(3, policy="sleepy", batch_window_s=5.0)
        requests = [req(i, float(i * 37 % 500), service=2.0) for i in range(1, 60)]
        result = scheduler.run(requests, 1000.0)
        components = scheduler.energy_components_j
        self.assertEqual(set(components), {"idle", "busy", "sleep", "wake"})
        self.assertAlmostEqual(sum(components.values()), result.energy_j)
        self.assertAlmostEqual(components["wake"], result.wake_energy_j)
        self.assertAlmostEqual(result.wake_energy_j, result.wakes * 900.0)
        self.assertGreaterEqual(result.energy_j, result.wake_energy_j)
        self.assertTrue(all(v >= 0 for v in components.values()))

    def test_idle_fleet_energy_by_policy(self):
        sleepy = Scheduler(2, policy="sleepy").run([], 100.0)
        always = Scheduler(2, policy="always-on").run([], 100.0)
        self.assertAlmostEqual(sleepy.energy_j, 2 * 4.0 * 100.0)
        self.assertAlmostEqual(always.energy_j, 2 * 65.0 * 100.0)
        self.assertEqual(sleepy.server_awake_fraction, 0.0)
        self.assertEqual(sleepy.served, 0)
        self.assertEqual(sleepy.mean_latency_s, 0.0)
        self.assertEqual(sleepy.p95_latency_s, 0.0)

    def test_hand_checked_single_wake_energy(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run([req(1, 0.0)], 100.0)
        c = scheduler.energy_components_j
        # waking 0-8 + awake 8-69 (sleep 60 s after completion at 9)
        self.assertAlmostEqual(c["idle"], 65.0 * 69.0)
        self.assertAlmostEqual(c["busy"], 115.0 * (1 / 50) * 1.0)
        self.assertAlmostEqual(c["sleep"], 4.0 * 31.0)
        self.assertAlmostEqual(c["wake"], 900.0)
        self.assertAlmostEqual(result.server_awake_fraction, 0.61)


class TestCarbon(unittest.TestCase):
    def test_threshold_and_curve_shape(self):
        self.assertEqual(CARBON_THRESHOLD_G_PER_KWH, 400.0)
        self.assertAlmostEqual(carbon_intensity_g_per_kwh(19 * 3600), 530.0)
        self.assertAlmostEqual(carbon_intensity_g_per_kwh(7 * 3600), 190.0)
        self.assertAlmostEqual(
            carbon_intensity_g_per_kwh(3600), carbon_intensity_g_per_kwh(25 * 3600)
        )

    def test_carbon_aware_wake_deferred_above_threshold(self):
        scheduler = Scheduler(
            1, policy="sleepy-carbon", batch_window_s=0.0,
            carbon_curve=lambda t: 600.0,
        )
        result = scheduler.run([req(1, 0.0, max_wait=1000.0, carbon=True)], 500.0)
        o = outcome(result, 1)
        self.assertFalse(o.served)
        self.assertEqual(o.reason, "carbon-deferred")
        self.assertEqual(result.wakes, 0)

    def test_deadline_override_wakes_despite_carbon(self):
        scheduler = Scheduler(
            1, policy="sleepy-carbon", batch_window_s=0.0,
            carbon_curve=lambda t: 600.0,
        )
        result = scheduler.run([req(1, 0.0, max_wait=100.0, carbon=True)], 500.0)
        o = outcome(result, 1)
        self.assertTrue(o.served)
        self.assertEqual(o.waited_s, 100.0)  # woken at t=92, starts at deadline
        self.assertEqual(result.wakes, 1)

    def test_no_deferral_below_threshold(self):
        scheduler = Scheduler(
            1, policy="sleepy-carbon", batch_window_s=0.0,
            carbon_curve=lambda t: 300.0,
        )
        result = scheduler.run([req(1, 0.0, carbon=True)], 200.0)
        self.assertTrue(outcome(result, 1).served)
        self.assertEqual(outcome(result, 1).waited_s, 8.0)

    def test_non_carbon_wake_proceeds_carbon_rides_free(self):
        spec = ServerSpec(capacity_rps=10)
        scheduler = Scheduler(
            1, spec=spec, policy="sleepy-carbon", batch_window_s=0.0,
            carbon_curve=lambda t: 600.0,
        )
        result = scheduler.run(
            [req(1, 0.0, carbon=False), req(2, 0.0, carbon=True)], 200.0
        )
        self.assertEqual(result.wakes, 1)
        self.assertTrue(outcome(result, 1).woke_server)
        rider = outcome(result, 2)
        self.assertTrue(rider.served)
        self.assertFalse(rider.woke_server)
        self.assertEqual(rider.wake_energy_charged_j, 0.0)
        self.assertEqual(rider.waited_s, 8.0)

    def test_deferred_until_intensity_falls(self):
        curve = lambda t: 600.0 if t < 100.0 else 300.0  # noqa: E731
        scheduler = Scheduler(
            1, policy="sleepy-carbon", batch_window_s=0.0, carbon_curve=curve
        )
        result = scheduler.run([req(1, 0.0, max_wait=1000.0, carbon=True)], 500.0)
        o = outcome(result, 1)
        self.assertTrue(o.served)
        self.assertAlmostEqual(o.waited_s, 108.0, delta=1.0)

    def test_sleepy_policy_ignores_carbon(self):
        scheduler = Scheduler(
            1, policy="sleepy", batch_window_s=0.0, carbon_curve=lambda t: 600.0
        )
        result = scheduler.run([req(1, 0.0, carbon=True)], 200.0)
        self.assertTrue(outcome(result, 1).served)
        self.assertEqual(outcome(result, 1).waited_s, 8.0)

    def test_carbon_override_still_respects_budget(self):
        scheduler = Scheduler(
            1, policy="sleepy-carbon", batch_window_s=0.0,
            carbon_curve=lambda t: 600.0,
        )
        result = scheduler.run(
            [req(1, 0.0, budget=100.0, max_wait=100.0, carbon=True)], 500.0
        )
        o = outcome(result, 1)
        self.assertFalse(o.served)
        self.assertEqual(o.reason, "wake-budget")
        self.assertEqual(result.wakes, 0)


class TestHorizonAndOrder(unittest.TestCase):
    def test_horizon_ended_drop(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run([req(1, 95.0)], 100.0)
        o = outcome(result, 1)
        self.assertFalse(o.served)
        self.assertEqual(o.reason, "horizon-ended")
        self.assertEqual(o.waited_s, 5.0)
        self.assertEqual(result.wakes, 0)  # wake could not finish in-horizon

    def test_arrival_after_horizon(self):
        scheduler = Scheduler(1, policy="sleepy", batch_window_s=0.0)
        result = scheduler.run([req(1, 150.0)], 100.0)
        o = outcome(result, 1)
        self.assertFalse(o.served)
        self.assertEqual(o.reason, "arrival-after-horizon")
        self.assertEqual(o.waited_s, 0.0)

    def test_outcomes_in_input_order(self):
        scheduler = Scheduler(1, policy="always-on")
        result = scheduler.run([req(2, 10.0), req(1, 0.0)], 100.0)
        self.assertEqual([o.request_id for o in result.outcomes], [2, 1])

    def test_zero_horizon(self):
        result = Scheduler(1, policy="sleepy", batch_window_s=0.0).run(
            [req(1, 0.0)], 0.0
        )
        self.assertEqual(result.energy_j, 0.0)
        self.assertEqual(result.server_awake_fraction, 0.0)
        self.assertFalse(outcome(result, 1).served)
        self.assertEqual(outcome(result, 1).reason, "horizon-ended")

    def test_server_state_observable_after_run(self):
        scheduler = Scheduler(2, policy="sleepy", batch_window_s=0.0)
        scheduler.run([req(1, 0.0)], 50.0)
        self.assertEqual(len(scheduler.servers), 2)
        for state in scheduler.servers:
            self.assertIn(state.state, {"awake", "waking", "asleep"})
            self.assertEqual(state.queue_len, 0)
        self.assertGreater(scheduler.servers[0].last_busy_s, 0.0)


class TestInvariantsOnSyntheticLoad(unittest.TestCase):
    def _synthetic(self, seed=7, count=2000):
        rng = random.Random(seed)
        requests = []
        t = 0.0
        for rid in range(1, count + 1):
            t += rng.expovariate(1.0)
            requests.append(
                req(
                    rid,
                    t,
                    service=rng.uniform(0.2, 3.0),
                    budget=rng.choice([0.0, 40.0, 150.0, 450.0, 1200.0]),
                    max_wait=rng.uniform(5.0, 240.0),
                    carbon=rng.random() < 0.5,
                )
            )
        return requests, t + 600.0

    def test_budget_and_max_wait_invariants(self):
        requests, horizon = self._synthetic()
        by_id = {r.id: r for r in requests}
        for policy in ("always-on", "sleepy", "sleepy-carbon"):
            scheduler = Scheduler(3, policy=policy, batch_window_s=20.0)
            result = scheduler.run(requests, horizon)
            self.assertEqual(result.served + result.dropped, len(requests))
            for o in result.outcomes:
                original = by_id[o.request_id]
                self.assertLessEqual(
                    o.wake_energy_charged_j, original.wake_budget_j + 1e-9,
                    f"{policy} request {o.request_id} over budget",
                )
                if o.served:
                    self.assertLessEqual(o.waited_s, original.max_wait_s + 1e-9)
                    self.assertEqual(o.reason, "served")
                    self.assertAlmostEqual(
                        o.latency_s, o.waited_s + original.service_s
                    )
                else:
                    self.assertNotEqual(o.reason, "served")
                    self.assertIsNone(o.latency_s)
            components = scheduler.energy_components_j
            self.assertAlmostEqual(sum(components.values()), result.energy_j)

    def test_determinism_same_inputs_same_result(self):
        requests, horizon = self._synthetic()
        first = Scheduler(3, policy="sleepy-carbon").run(requests, horizon)
        second = Scheduler(3, policy="sleepy-carbon").run(requests, horizon)
        self.assertEqual(first, second)


class TestWorkloadAndCompare(unittest.TestCase):
    def test_workload_deterministic_by_seed(self):
        first, horizon = diurnal_workload(hours=4.0, peak_rps=20.0, seed=42)
        second, _ = diurnal_workload(hours=4.0, peak_rps=20.0, seed=42)
        other, _ = diurnal_workload(hours=4.0, peak_rps=20.0, seed=43)
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        self.assertEqual(horizon, 4.0 * 3600.0)

    def test_workload_shape_and_ranges(self):
        requests, horizon = diurnal_workload(hours=24.0, peak_rps=5.0, seed=42)
        self.assertEqual(horizon, 86400.0)
        ids = [r.id for r in requests]
        self.assertEqual(ids, list(range(1, len(requests) + 1)))
        arrivals = [r.arrival_s for r in requests]
        self.assertEqual(arrivals, sorted(arrivals))
        self.assertTrue(all(0.0 <= t < horizon for t in arrivals))
        peak = sum(1 for t in arrivals if 12 * 3600 <= t < 14 * 3600)
        night = sum(1 for t in arrivals if t < 2 * 3600)
        self.assertGreater(peak, 10 * max(1, night))
        for r in requests:
            self.assertTrue(0.4 <= r.service_s <= 1.6)
            self.assertIn(r.wake_budget_j, {40.0, 150.0, 450.0, 1200.0})
            self.assertTrue(45.0 <= r.max_wait_s <= 240.0)

    def test_workload_invalid_args(self):
        with self.assertRaises(ValueError):
            diurnal_workload(hours=0)
        with self.assertRaises(ValueError):
            diurnal_workload(peak_rps=0)

    def test_compare_structure_and_json(self):
        summary = compare(n_servers=2, hours=2.0, seed=1)
        self.assertEqual(set(summary), {"always-on", "sleepy", "sleepy-carbon"})
        json.dumps(summary)  # must be JSON-serialisable
        for entry in summary.values():
            self.assertEqual(entry["served"] + entry["dropped"], entry["requests"])
            self.assertAlmostEqual(
                sum(entry["energy_components_j"].values()), entry["energy_j"]
            )
            self.assertTrue(0.0 <= entry["served_fraction"] <= 1.0)
            self.assertTrue(0.0 <= entry["server_awake_fraction"] <= 1.0)

    def test_sleepy_beats_always_on_energy_on_diurnal(self):
        requests, horizon = diurnal_workload(hours=24.0, peak_rps=15.0, seed=42)
        always = Scheduler(2, policy="always-on").run(requests, horizon)
        sleepy = Scheduler(2, policy="sleepy").run(requests, horizon)
        self.assertLess(sleepy.energy_j, always.energy_j)
        self.assertLess(sleepy.carbon_g, always.carbon_g)
        self.assertGreaterEqual(sleepy.wakes, 1)
        self.assertGreater(sleepy.served / len(requests), 0.99)
        self.assertLess(sleepy.server_awake_fraction, always.server_awake_fraction)


if __name__ == "__main__":
    unittest.main()
