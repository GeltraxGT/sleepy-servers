"use strict";
/* Sleepy Servers demo: self-contained simulation, zero external resources.
   Mirrors the contract rules in simplified form: servers sleep/wake, wake
   latency, batching windows, per-request wake budgets (a wake is charged
   only when a batch can jointly afford it, each share within budget),
   max-wait expiry, and carbon-aware deferral with a deadline override.
   All energy/carbon numbers are stated assumptions, not measurements. */

var SPEC = {
  idleW: 65, busyW: 180, sleepW: 4,
  wakeEnergyJ: 900, wakeLatencyS: 8,
  capacityRps: 50, sleepAfterS: 60,
  nServers: 8, horizonS: 86400,
  carbonThreshold: 400 /* g/kWh */
};

/* Seeded RNG (mulberry32): same seed replays the same day. */
function mulberry32(seed) {
  var a = seed >>> 0;
  return function () {
    a = (a + 0x6d2b79f5) >>> 0;
    var t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/* Diurnal demand in requests/second: ~15 overnight, ~260 at midday, a
   late-afternoon valley, then a ~170 evening peak while carbon is high. */
function demandRps(tS) {
  var h = tS / 3600;
  var midday = Math.exp(-Math.pow((h - 13) / 3.6, 2));
  var evening = Math.exp(-Math.pow((h - 20.5) / 1.6, 2));
  return 15 + 245 * midday + 150 * evening;
}

/* Assumed grid carbon intensity, g/kWh: 240-480, peaking in the evening. */
function carbonIntensity(tS) {
  var h = tS / 3600;
  return 360 + 120 * Math.sin(((h - 14) / 24) * 2 * Math.PI);
}

/* Can a batch afford a wake? Contributors are the largest budgets; a wake
   is feasible when some group of k contributors can each pay an equal
   share (cost/k) within their own budget. Returns {k, share} using the
   largest feasible group (spreading the cost widest), or null. */
function feasibleWake(budgets, costJ, maxContributors) {
  var sorted = budgets.slice().sort(function (a, b) { return b - a; });
  var limit = Math.min(sorted.length, maxContributors || 20);
  var best = null;
  for (var k = 1; k <= limit; k++) {
    if (sorted[k - 1] >= costJ / k) best = { k: k, share: costJ / k };
  }
  return best;
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { SPEC: SPEC, demandRps: demandRps,
    carbonIntensity: carbonIntensity, feasibleWake: feasibleWake,
    mulberry32: mulberry32 };
}

if (typeof document !== "undefined") {
  (function () {
    var $ = function (id) { return document.getElementById(id); };
    var els = {
      loading: $("loading"), farm: $("farm"), clock: $("clock"),
      phase: $("phase"), demand: $("demand"), carbonNow: $("carbon-now"),
      dayStatus: $("day-status"), chart: $("chart"),
      batchStatus: $("batch-status"), batchBar: $("batch-bar"),
      batchDetail: $("batch-detail"), energy: $("energy"),
      energyVs: $("energy-vs"), carbon: $("carbon"), carbonVs: $("carbon-vs"),
      latencyMean: $("latency-mean"), latencyP95: $("latency-p95"),
      served: $("served"), droppedDetail: $("dropped-detail"),
      wakes: $("wakes"), wakeDetail: $("wake-detail"),
      deferrals: $("deferrals"), deferralDetail: $("deferral-detail"),
      playBtn: $("play-btn"), restartBtn: $("restart-btn"),
      speed: $("speed"), policy: $("policy"),
      batchWindow: $("batch-window"), batchWindowOut: $("batch-window-out"),
      carbonToggle: $("carbon-toggle"), motionNote: $("motion-note"),
      live: $("live-summary")
    };

    var reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    var S = null;          /* simulation state */
    var playing = !reducedMotion;
    var timer = null;
    var lastLiveAt = 0;

    function newState() {
      var policy = els.policy.value;
      var servers = [];
      for (var i = 0; i < SPEC.nServers; i++) {
        servers.push({ id: i + 1, state: policy === "always-on" || i === 0 ? "awake" : "asleep",
          wakeReadyAt: 0, idleSince: null, powerW: SPEC.sleepW, util: 0 });
      }
      return {
        t: 0, rng: mulberry32(42), policy: policy,
        batchWindowS: Number(els.batchWindow.value),
        carbonAware: els.carbonToggle.checked || policy === "sleepy-carbon",
        servers: servers, queue: [], smoothedRps: demandRps(0),
        energyJ: 0, baselineEnergyJ: 0, carbonG: 0, baselineCarbonG: 0,
        served: 0, droppedLowBudget: 0, droppedWait: 0,
        wakes: 0, wakeEnergyJ: 0, batchedRides: 0,
        deferrals: 0, overrides: 0, deferring: false,
        latencyHist: [0,0,0,0,0,0,0,0,0,0,0,0], latencySumS: 0, queuedServed: 0, queuedWaitSumS: 0, history: [], lastSampleAt: -1, finished: false,
        nextRequestId: 1
      };
    }

    function makeRequest(now) {
      var r = S.rng();
      var budget = r < 0.7 ? 300 : (r < 0.9 ? 100 : 10); /* 10% low-budget */
      return { id: S.nextRequestId++, arrival: now, budgetJ: budget,
        maxWaitS: 30 + S.rng() * 90, carbonAware: S.rng() < 0.4,
        charged: false };
    }

    /* Weighted latency histogram (bucket upper edges in seconds) so the
       p95 reflects every served request, not just recent samples. */
    var LATENCY_EDGES = [0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 40, 80, Infinity];
    function recordLatency(seconds, weight) {
      for (var i = 0; i < LATENCY_EDGES.length; i++) {
        if (seconds <= LATENCY_EDGES[i]) { S.latencyHist[i] += weight || 1; return; }
      }
    }
    function latencyPercentile(fraction) {
      var total = S.latencyHist.reduce(function (a, b) { return a + b; }, 0);
      if (!total) return 0;
      var target = total * fraction, seen = 0;
      for (var i = 0; i < LATENCY_EDGES.length; i++) {
        seen += S.latencyHist[i];
        if (seen >= target) return LATENCY_EDGES[i] === Infinity ? 80 : LATENCY_EDGES[i];
      }
      return 80;
    }

    function awakeServers() { return S.servers.filter(function (s) { return s.state === "awake"; }); }
    function wakingCount() { return S.servers.filter(function (s) { return s.state === "waking"; }).length; }

    function tryWake(now) {
      if (S.policy === "always-on" || S.queue.length === 0) { S.deferring = false; return; }
      var asleep = S.servers.filter(function (s) { return s.state === "asleep"; });
      if (asleep.length === 0) return;
      var intensity = carbonIntensity(now);
      var carbonHigh = S.carbonAware && intensity > SPEC.carbonThreshold;
      /* Carbon-aware requests do not trigger or fund a wake while grid
         carbon is above the threshold, unless their own wait deadline is
         about to expire (deadline override). Other requests still can. */
      var eligible = S.queue.filter(function (q) {
        return !(carbonHigh && q.carbonAware && q.maxWaitS - (now - q.arrival) >= 10);
      });
      var held = S.queue.length - eligible.length;
      if (held > 0) {
        if (!S.deferring) { S.deferrals++; S.deferring = true; }
      } else S.deferring = false;
      if (eligible.length === 0) return;
      var capacity = (awakeServers().length + wakingCount()) * SPEC.capacityRps;
      if (capacity >= S.smoothedRps && S.queue.length < 2000) return; /* draining fine */
      var oldest = eligible[0];
      var waited = now - oldest.arrival;
      var deadlineImminent = oldest.maxWaitS - waited < 10;
      var batchReady = waited >= S.batchWindowS || eligible.length >= 2000 || deadlineImminent;
      if (!batchReady) return;

      var uncharged = eligible.filter(function (q) { return !q.charged; });
      var verdict = feasibleWake(uncharged.map(function (q) { return q.budgetJ; }),
        SPEC.wakeEnergyJ, 20);
      if (!verdict) return; /* batch cannot afford the wake yet; keep waiting */

      /* Charge the largest-budget contributors their equal share. */
      var contributors = uncharged.slice()
        .sort(function (a, b) { return b.budgetJ - a.budgetJ; })
        .slice(0, verdict.k);
      contributors.forEach(function (q) { q.charged = true; });
      S.batchedRides += S.queue.filter(function (q) {
        return q.budgetJ < verdict.share && !q.charged;
      }).length;
      if (carbonHigh && eligible.some(function (q) {
        return q.carbonAware && q.maxWaitS - (now - q.arrival) < 10;
      })) S.overrides++;

      var server = asleep[0];
      server.state = "waking";
      server.wakeReadyAt = now + SPEC.wakeLatencyS;
      server.idleSince = null;
      S.wakes++;
      S.wakeEnergyJ += SPEC.wakeEnergyJ;
      S.energyJ += SPEC.wakeEnergyJ;
      S.carbonG += (SPEC.wakeEnergyJ / 3.6e6) * intensity;
    }

    function step(dt) {
      var now = S.t + dt;
      S.t = now;
      var demand = demandRps(now);
      var alpha = Math.min(1, dt / 60);
      S.smoothedRps += (demand - S.smoothedRps) * alpha;

      /* Waking servers come online after the wake latency. */
      S.servers.forEach(function (s) {
        if (s.state === "waking" && now >= s.wakeReadyAt) s.state = "awake";
      });

      /* Arrivals this step (seeded, roughly Poisson). */
      var expected = demand * dt;
      var arrivals = Math.max(0, Math.round(
        expected + Math.sqrt(expected) * (S.rng() * 2 - 1)));

      /* Service slots from awake capacity; queued requests go first. */
      var awake = awakeServers();
      var slots = Math.floor(awake.length * SPEC.capacityRps * dt);
      var servedFromQueue = 0;
      while (slots > 0 && S.queue.length > 0) {
        var q = S.queue.shift();
        recordLatency(now - q.arrival + 0.05);
        S.latencySumS += now - q.arrival + 0.05;
        S.queuedServed++; S.queuedWaitSumS += now - q.arrival;
        S.served++; slots--; servedFromQueue++;
      }
      var servedNow = Math.min(slots, arrivals);
      if (servedNow > 0) {
        var util = awake.length ? Math.min(0.98, demand / (awake.length * SPEC.capacityRps)) : 0.98;
        var immediateLatency = 0.05 / (1 - util) + 0.02;
        recordLatency(immediateLatency, servedNow);
        S.latencySumS += immediateLatency * servedNow;
        S.served += servedNow;
      }
      for (var i = servedNow; i < arrivals; i++) S.queue.push(makeRequest(now));

      /* Max-wait expiry: dropped with a counted reason, never served late. */
      if (S.queue.length) {
        var kept = [];
        S.queue.forEach(function (req) {
          if (now - req.arrival > req.maxWaitS) {
            if (req.budgetJ <= 10) S.droppedLowBudget++; else S.droppedWait++;
          } else kept.push(req);
        });
        S.queue = kept;
      }

      tryWake(now);

      /* Sleep unneeded servers after the idle timeout. */
      var needed = S.policy === "always-on" ? SPEC.nServers
        : Math.max(1, Math.ceil(S.smoothedRps / SPEC.capacityRps));
      awakeServers().forEach(function (s, idx) {
        if (idx < needed || S.queue.length > 0) { s.idleSince = null; return; }
        if (s.idleSince === null) s.idleSince = now;
        else if (now - s.idleSince >= SPEC.sleepAfterS) {
          s.state = "asleep"; s.idleSince = null; s.util = 0;
        }
      });

      /* Power + energy + carbon integration, vs the always-on baseline. */
      var awakeNow = awakeServers();
      var equivBusy = Math.min(demand, awakeNow.length * SPEC.capacityRps) / SPEC.capacityRps;
      var totalW = 0;
      S.servers.forEach(function (s) {
        if (s.state === "awake") {
          var idx = awakeNow.indexOf(s);
          s.util = Math.max(0, Math.min(1, equivBusy - idx));
          s.powerW = SPEC.idleW + (SPEC.busyW - SPEC.idleW) * s.util;
        } else if (s.state === "waking") { s.util = 0; s.powerW = SPEC.idleW; }
        else { s.util = 0; s.powerW = SPEC.sleepW; }
        totalW += s.powerW;
      });
      var baselineW = SPEC.nServers * SPEC.idleW +
        (SPEC.busyW - SPEC.idleW) * Math.min(demand, SPEC.nServers * SPEC.capacityRps) / SPEC.capacityRps;
      var intensity = carbonIntensity(now);
      S.energyJ += totalW * dt;
      S.baselineEnergyJ += baselineW * dt;
      S.carbonG += (totalW * dt / 3.6e6) * intensity;
      S.baselineCarbonG += (baselineW * dt / 3.6e6) * intensity;

      if (now - S.lastSampleAt >= 300) {
        S.lastSampleAt = now;
        S.history.push({ t: now, rps: demand, awake: awakeNow.length });
      }
      if (now >= SPEC.horizonS) { S.finished = true; setPlaying(false); }
    }

    /* ---------- rendering ---------- */
    var cards = [];
    function buildFarm() {
      els.farm.innerHTML = "";
      cards = S.servers.map(function (s) {
        var div = document.createElement("div");
        div.className = "server";
        div.innerHTML = "<div class=\"name\">Server " + s.id + "</div>" +
          "<div class=\"status\"></div><div class=\"meta\"></div>" +
          "<div class=\"bar\" aria-hidden=\"true\"><i></i></div>";
        els.farm.appendChild(div);
        return { root: div, status: div.querySelector(".status"),
          meta: div.querySelector(".meta"), bar: div.querySelector(".bar > i") };
      });
    }

    function fmt(n, digits) { return n.toLocaleString("en-GB",
      { minimumFractionDigits: digits, maximumFractionDigits: digits }); }

    function phaseWord(h) {
      if (h < 5) return "Night — low demand";
      if (h < 9) return "Morning — demand rising";
      if (h < 16) return "Midday — peak demand";
      if (h < 21) return "Evening — demand falling, carbon high";
      return "Night — low demand";
    }

    function drawChart() {
      var ctx = els.chart.getContext("2d");
      var W = els.chart.width, H = els.chart.height;
      var styles = getComputedStyle(document.documentElement);
      ctx.clearRect(0, 0, W, H);
      ctx.strokeStyle = styles.getPropertyValue("--line");
      ctx.beginPath(); ctx.moveTo(0, H - 18); ctx.lineTo(W, H - 18); ctx.stroke();
      /* Full-day demand curve, faint; elapsed part bold. */
      function point(t, rps) { return [t / SPEC.horizonS * W, H - 18 - (rps / 300) * (H - 30)]; }
      ctx.strokeStyle = styles.getPropertyValue("--muted");
      ctx.setLineDash([4, 4]); ctx.beginPath();
      for (var t = 0; t <= SPEC.horizonS; t += 1800) {
        var p = point(t, demandRps(t));
        if (t === 0) ctx.moveTo(p[0], p[1]); else ctx.lineTo(p[0], p[1]);
      }
      ctx.stroke(); ctx.setLineDash([]);
      ctx.strokeStyle = styles.getPropertyValue("--accent");
      ctx.lineWidth = 2.5; ctx.beginPath();
      S.history.forEach(function (sample, i) {
        var p = point(sample.t, sample.rps);
        if (i === 0) ctx.moveTo(p[0], p[1]); else ctx.lineTo(p[0], p[1]);
      });
      ctx.stroke(); ctx.lineWidth = 1;
      /* Awake-server steps, scaled 0-8. */
      ctx.strokeStyle = styles.getPropertyValue("--warn");
      ctx.beginPath();
      S.history.forEach(function (sample, i) {
        var x = sample.t / SPEC.horizonS * W;
        var y = H - 18 - (sample.awake / SPEC.nServers) * (H - 30);
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      });
      ctx.stroke();
      ctx.fillStyle = styles.getPropertyValue("--muted");
      ctx.font = "12px sans-serif";
      ctx.fillText("00:00", 2, H - 4);
      ctx.fillText("12:00", W / 2 - 16, H - 4);
      ctx.fillText("24:00", W - 36, H - 4);
    }

    function render() {
      var h = Math.floor(S.t / 3600), m = Math.floor((S.t % 3600) / 60);
      els.clock.textContent = (h < 10 ? "0" : "") + h + ":" + (m < 10 ? "0" : "") + m;
      els.phase.textContent = phaseWord(h);
      els.demand.textContent = Math.round(demandRps(S.t)) + " req/s";
      els.carbonNow.textContent = Math.round(carbonIntensity(S.t)) + " g/kWh";
      els.dayStatus.textContent = S.finished
        ? "Day complete — press Restart day to replay"
        : (playing ? "Day in progress" : "Paused");

      S.servers.forEach(function (s, i) {
        var card = cards[i];
        card.root.setAttribute("data-state", s.state);
        card.status.textContent = s.state === "awake" ? "Awake"
          : s.state === "waking" ? "Waking…" : "Asleep";
        card.meta.textContent = Math.round(s.powerW) + " W" +
          (s.state === "awake" ? " · " + Math.round(s.util * 100) + "% busy" : "");
        card.bar.style.width = Math.round(s.util * 100) + "%";
      });

      /* Batching window visual. */
      if (S.queue.length === 0) {
        els.batchStatus.textContent = "No requests are waiting for a wake.";
        els.batchBar.style.width = "0%";
      } else {
        var waited = S.t - S.queue[0].arrival;
        var pooled = S.queue.filter(function (q) { return !q.charged; })
          .reduce(function (sum, q) { return sum + q.budgetJ; }, 0);
        var low = S.queue.filter(function (q) { return q.budgetJ <= 10; }).length;
        var pct = S.batchWindowS === 0 ? 100
          : Math.min(100, Math.round(waited / S.batchWindowS * 100));
        els.batchBar.style.width = pct + "%";
        els.batchStatus.textContent =
          S.queue.length.toLocaleString("en-GB") + " requests waiting · oldest has waited " +
          waited.toFixed(0) + " s of the " + S.batchWindowS + " s batch window (" + pct + "%)" +
          (S.deferring ? " · wake deferred: grid carbon above " + SPEC.carbonThreshold + " g/kWh" : "");
        els.batchDetail.textContent = "Pooled wake budgets: " +
          pooled.toLocaleString("en-GB") + " J toward the " + SPEC.wakeEnergyJ +
          " J wake cost · " + low + " low-budget requests in the batch ride a wake others pay for, or drop at their wait deadline.";
      }

      var kwh = S.energyJ / 3.6e6, baseKwh = S.baselineEnergyJ / 3.6e6;
      var savedPct = baseKwh > 0 ? (1 - kwh / baseKwh) * 100 : 0;
      els.energy.textContent = fmt(kwh, 2) + " kWh";
      els.energyVs.textContent = "Always-on baseline: " + fmt(baseKwh, 2) +
        " kWh (" + (savedPct >= 0 ? fmt(savedPct, 1) + "% saved" : fmt(-savedPct, 1) + "% more") + ")";
      els.carbon.textContent = fmt(Math.round(S.carbonG), 0) + " g";
      els.carbonVs.textContent = "Always-on baseline: " +
        fmt(Math.round(S.baselineCarbonG), 0) + " g";
      if (S.served) {
        var mean = S.latencySumS / S.served;
        var p95 = latencyPercentile(0.95);
        els.latencyMean.textContent = mean < 1 ? Math.round(mean * 1000) + " ms" : fmt(mean, 1) + " s";
        els.latencyP95.textContent = "p95 (approx): " + (p95 < 1 ? Math.round(p95 * 1000) + " ms" : fmt(p95, 1) + " s") +
          (S.queuedServed ? " · batched requests waited " +
            fmt(S.queuedWaitSumS / S.queuedServed, 1) + " s on average" : "");
      }
      els.served.textContent = S.served.toLocaleString("en-GB") + " / " +
        (S.droppedLowBudget + S.droppedWait).toLocaleString("en-GB");
      els.droppedDetail.textContent = "Dropped: " + S.droppedLowBudget +
        " low-budget, " + S.droppedWait + " waited too long";
      els.wakes.textContent = S.wakes.toLocaleString("en-GB");
      els.wakeDetail.textContent = "Wake energy: " +
        S.wakeEnergyJ.toLocaleString("en-GB") + " J · batched rides: " +
        S.batchedRides.toLocaleString("en-GB");
      els.deferrals.textContent = S.deferrals.toLocaleString("en-GB");
      els.deferralDetail.textContent = "Deadline overrides: " + S.overrides;

      drawChart();

      var nowMs = Date.now();
      if (nowMs - lastLiveAt > 10000) {
        lastLiveAt = nowMs;
        els.live.textContent = "Simulated time " + els.clock.textContent + ", " +
          awakeServers().length + " of 8 servers awake, energy " +
          els.energy.textContent + " versus baseline " + fmt(baseKwh, 2) + " kWh.";
      }
    }

    /* ---------- controls ---------- */
    function setPlaying(next) {
      playing = next && !S.finished;
      els.playBtn.textContent = playing ? "Pause" : "Play";
      if (playing && !timer) {
        timer = setInterval(tick, 100);
      } else if (!playing && timer) {
        clearInterval(timer); timer = null;
      }
    }

    function tick() {
      var advance = Number(els.speed.value) * 0.1; /* sim-seconds per tick */
      var remaining = advance;
      while (remaining > 0 && !S.finished) {
        var dt = Math.min(5, remaining, SPEC.horizonS - S.t);
        if (dt <= 0) break;
        step(dt);
        remaining -= dt;
      }
      render();
    }

    function restart() {
      S = newState();
      buildFarm();
      render();
    }

    els.playBtn.addEventListener("click", function () {
      if (S.finished) { restart(); setPlaying(true); return; }
      setPlaying(!playing);
      render();
    });
    els.restartBtn.addEventListener("click", function () {
      restart();
      if (!reducedMotion) setPlaying(true);
    });
    els.policy.addEventListener("change", function () {
      if (els.policy.value === "sleepy-carbon") els.carbonToggle.checked = true;
      restart();
    });
    els.carbonToggle.addEventListener("change", function () {
      if (!els.carbonToggle.checked && els.policy.value === "sleepy-carbon") {
        els.policy.value = "sleepy";
      }
      restart();
    });
    els.batchWindow.addEventListener("input", function () {
      els.batchWindowOut.textContent = els.batchWindow.value + " s";
    });
    els.batchWindow.addEventListener("change", restart);

    if (reducedMotion) els.motionNote.hidden = false;
    restart();
    setPlaying(playing);
    render();
    /* Loading state first: reveal only once the first frame is ready. */
    requestAnimationFrame(function () { els.loading.hidden = true; });
  })();
}
