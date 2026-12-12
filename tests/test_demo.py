"""Slice C demo tests: the web demo is self-contained, honestly labelled,
accessible, and its simulation mirrors the contract rules.

Run: python3 -m unittest discover -s tests -v
"""
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "web" / "index.html"
JS_PATH = ROOT / "web" / "sleepy.js"


class DemoFilesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = HTML_PATH.read_text(encoding="utf-8") if HTML_PATH.exists() else ""
        cls.js = JS_PATH.read_text(encoding="utf-8") if JS_PATH.exists() else ""

    def test_files_exist(self):
        self.assertTrue(HTML_PATH.is_file(), "web/index.html missing")
        self.assertTrue(JS_PATH.is_file(), "web/sleepy.js missing")
        self.assertGreater(len(self.html), 1000)
        self.assertGreater(len(self.js), 1000)

    def test_no_external_resources(self):
        for name, text in (("index.html", self.html), ("sleepy.js", self.js)):
            self.assertNotIn("http://", text, name)
            self.assertNotIn("https://", text, name)
            self.assertNotIn("@import", text, name)
            self.assertNotRegex(text, r"url\(\s*['\"]?//", name)
            self.assertNotRegex(text, r"""(?:src|href)\s*=\s*["']//""", name)
        # The only script loaded is the local simulation; no stylesheets/fonts.
        self.assertIn('<script src="sleepy.js"></script>', self.html)
        # Only link allowed: the local favicon.
        self.assertEqual(self.html.count("<link"), 1)
        self.assertIn('<link rel="icon" href="favicon.svg"', self.html)
        self.assertNotIn("fetch(", self.js)
        self.assertNotIn("XMLHttpRequest", self.js)

    def test_honest_simulation_labelling(self):
        self.assertIn("Simulation", self.html)
        self.assertIn("not measured hardware", self.html)
        self.assertIn("Stated assumptions", self.html)
        self.assertIn("always-on baseline", self.html.lower())
        # Stated energy model numbers from the contract.
        for token in ("65 W", "180 W", "4 W", "900 J", "8 s", "50 requests/second"):
            self.assertIn(token, self.html, token)

    def test_required_controls_present_and_labelled(self):
        for control_id in ("play-btn", "restart-btn", "speed", "policy",
                           "batch-window", "carbon-toggle"):
            self.assertIn(f'id="{control_id}"', self.html, control_id)
        for control_id in ("speed", "policy", "batch-window", "carbon-toggle"):
            self.assertIn(f'for="{control_id}"', self.html, control_id)
        # Native, keyboard-accessible controls only.
        self.assertRegex(self.html, r'<button id="play-btn" type="button">')
        self.assertRegex(self.html, r'<input id="batch-window" type="range"')
        self.assertRegex(self.html, r'<input id="carbon-toggle" type="checkbox">')
        for policy in ("always-on", "sleepy", "sleepy-carbon"):
            self.assertIn(f'value="{policy}"', self.html, policy)
        self.assertIn("Batch window", self.html)
        self.assertIn("Carbon-aware", self.html)

    def test_counters_and_readouts_present(self):
        for element_id in ("clock", "demand", "carbon-now", "farm",
                           "batch-status", "batch-bar", "energy", "energy-vs",
                           "carbon", "carbon-vs", "latency-mean", "latency-p95",
                           "served", "dropped-detail", "wakes", "deferrals"):
            self.assertIn(f'id="{element_id}"', self.html, element_id)
        for label in ("Energy used", "Carbon emitted", "Mean latency",
                      "Requests served / dropped", "Server wakes"):
            self.assertIn(label, self.html, label)

    def test_status_in_words_not_colour_alone(self):
        for word in ('"Awake"', '"Waking…"', '"Asleep"'):
            self.assertIn(word, self.js, word)
        self.assertIn("not by colour alone", self.html)
        self.assertIn('data-state', self.js)

    def test_loading_state_first(self):
        self.assertIn('id="loading"', self.html)
        self.assertIn("Loading simulation", self.html)
        # Loading overlay is dismissed only after the first frame.
        self.assertIn("requestAnimationFrame", self.js)
        self.assertIn("els.loading.hidden = true", self.js)
        self.assertLess(self.html.index('id="loading"'),
                        self.html.index("<main>"))

    def test_reduced_motion_respected(self):
        self.assertIn("prefers-reduced-motion: reduce", self.html)
        self.assertIn('matchMedia("(prefers-reduced-motion: reduce)")', self.js)
        self.assertIn("starts paused", self.html)

    def test_accessibility_hooks(self):
        self.assertIn('aria-live="polite"', self.html)
        self.assertIn(":focus-visible", self.html)
        self.assertIn('role="img"', self.html)          # chart
        self.assertIn("aria-label", self.html)
        self.assertIn("<noscript>", self.html)
        self.assertIn('lang="en"', self.html)

    def test_simulation_mirrors_contract_rules(self):
        # ServerSpec defaults from CONTRACT.md.
        for token in ("idleW: 65", "busyW: 180", "sleepW: 4",
                      "wakeEnergyJ: 900", "wakeLatencyS: 8",
                      "capacityRps: 50", "sleepAfterS: 60", "nServers: 8"):
            self.assertIn(token, self.js, token)
        # Wake budgets, batching, drops, carbon deferral + deadline override.
        for token in ("feasibleWake", "budgetJ", "batchWindowS",
                      "droppedLowBudget", "droppedWait", "batchedRides",
                      "carbonThreshold", "deferrals", "overrides",
                      "maxWaitS", "mulberry32"):
            self.assertIn(token, self.js, token)

    def test_js_syntax_with_node(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not available")
        result = subprocess.run([node, "--check", str(JS_PATH)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_pure_model_functions_with_node(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not available")
        script = """
const m = require(process.argv[1]);
const assert = require('assert');
// Diurnal demand: night far below midday peak, evening peak present.
assert(m.demandRps(3*3600) < 30, 'night demand');
assert(m.demandRps(13*3600) > 240, 'midday peak');
assert(m.demandRps(20.5*3600) > 140, 'evening peak');
// Carbon curve stays inside the stated 240-480 g/kWh band.
for (let h = 0; h < 24; h++) {
  const c = m.carbonIntensity(h*3600);
  assert(c >= 239 && c <= 481, 'carbon band ' + c);
}
// Wake budgets: low-budget requests alone cannot afford a 900 J wake...
assert.strictEqual(m.feasibleWake([10, 10, 10], 900, 20), null);
assert.strictEqual(m.feasibleWake([300], 900, 20), null);
// ...but a batch pooling budgets can, each share within budget.
const v = m.feasibleWake([300,300,300,300,10], 900, 20);
assert(v && v.share <= 300, 'batched wake feasible');
// Determinism: same seed, same stream.
const a = m.mulberry32(42), b = m.mulberry32(42);
for (let i = 0; i < 100; i++) assert.strictEqual(a(), b());
console.log('pure model ok');
"""
        result = subprocess.run([node, "-e", script, str(JS_PATH)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("pure model ok", result.stdout)

    def test_no_credentials_or_backdating_hooks(self):
        combined = (self.html + self.js).lower()
        for token in ("password", "api_key", "apikey", "secret", "token="):
            self.assertNotIn(token, combined, token)


if __name__ == "__main__":
    unittest.main()
