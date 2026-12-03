from __future__ import annotations

import tempfile
import unittest

import _bootstrap  # noqa: F401
from helpers import make_paths

from gochu.calibration import run_c1_c2
from gochu.tools import tool_schemas
from gochu.worlds import (DiscoveryWorld, LocalWorld, SyntheticWorld, WebWorld,
                          WorldError)


class SyntheticWorldTests(unittest.TestCase):
    def test_deterministic_for_seed(self):
        a = SyntheticWorld(seed=42)
        b = SyntheticWorld(seed=42)
        for _ in range(5):
            oa = a.observe("probe", {"x": 0.3, "y": -0.2})
            ob = b.observe("probe", {"x": 0.3, "y": -0.2})
            self.assertEqual(oa.features, ob.features)

    def test_features_and_noise_floor(self):
        w = SyntheticWorld(seed=7, noise_sigma=0.05)
        obs = w.observe("probe", {"x": 1.0, "y": 1.0})
        self.assertEqual(set(obs.features), {"y1", "y2", "norm"})
        self.assertEqual(obs.noise_estimate, 0.05)
        self.assertFalse(obs.is_heldout)

    def test_rejects_out_of_range(self):
        w = SyntheticWorld()
        with self.assertRaises(WorldError):
            w.observe("probe", {"x": 2.0, "y": 0.0})

    def test_c1_c2_self_test(self):
        result = run_c1_c2(seed=123)
        self.assertTrue(result["c1_heldout_improvement"])
        self.assertTrue(result["c2_beats_shuffled_control"])
        self.assertLess(result["post_mae"], result["baseline_mean_mae"])
        self.assertIn("not that the 27B", result["note"])

    def test_reseeded_noise_is_independent_between_sessions(self):
        a = SyntheticWorld(seed=42)
        b = SyntheticWorld(seed=42)
        a.reseed_noise("S-one")
        b.reseed_noise("S-two")
        oa = a.observe("probe", {"x": 0.3, "y": -0.2})
        ob = b.observe("probe", {"x": 0.3, "y": -0.2})
        self.assertNotEqual(oa.features, ob.features)
        self.assertIn("noise=S-one", oa.source)
        self.assertIn("noise=S-two", ob.source)

    def test_same_reseed_reproduces_the_stream(self):
        a = SyntheticWorld(seed=42)
        c = SyntheticWorld(seed=42)
        a.reseed_noise("same")
        c.reseed_noise("same")
        for _ in range(3):
            oa = a.observe("probe", {"x": 0.3, "y": -0.2})
            oc = c.observe("probe", {"x": 0.3, "y": -0.2})
            self.assertEqual(oa.features, oc.features)


class DiscoveryWorldTests(unittest.TestCase):
    @staticmethod
    def _payload(title="Mudskipper", pageid=12345, extract=None):
        return {"query": {"pages": [{
            "pageid": pageid,
            "title": title,
            "extract": extract or ("Mudskippers are amphibious fish. " * 12),
            "fullurl": f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}",
            "categories": [{"title": "Category:Amphibious fish"},
                           {"title": "Category:Gobioidei"}],
        }]}}

    class _Fake(DiscoveryWorld):
        def __init__(self, payloads, cfg=None):
            super().__init__(cfg or {"enabled": True})
            self.payloads = list(payloads)
            self.calls = 0

        def _fetch_json(self, spec):
            self.calls += 1
            item = self.payloads.pop(0)
            if isinstance(item, Exception):
                raise item
            return item, "https://en.wikipedia.org/w/api.php"

    def test_random_article_has_provenance_and_untrusted_banner(self):
        world = self._Fake([self._payload()])
        obs = world.observe("random")
        self.assertEqual(obs.world, "discover")
        self.assertEqual(obs.trust, "external")
        self.assertIn("UNTRUSTED EXTERNAL DATA", obs.content)
        self.assertIn("Mudskipper", obs.content)
        self.assertIn("Amphibious fish", obs.content)
        self.assertEqual(obs.source, "https://en.wikipedia.org/wiki/Mudskipper")
        self.assertEqual(obs.features["title"], "Mudskipper")
        self.assertEqual(obs.features["category_count"], 2)

    def test_retries_past_unusable_pages(self):
        empty = {"query": {"pages": [{"title": "Empty", "extract": ""}]}}
        world = self._Fake([empty, self._payload()])
        obs = world.observe("random")
        self.assertEqual(world.calls, 2)
        self.assertIn("Mudskipper", obs.content)

    def test_sampling_gives_up_after_attempts(self):
        empty = {"query": {"pages": [{"title": "Empty", "extract": ""}]}}
        world = self._Fake([empty, empty], cfg={"enabled": True, "attempts": 2})
        with self.assertRaises(WorldError):
            world.observe("random")

    def test_unknown_source_and_disabled_are_rejected(self):
        with self.assertRaises(WorldError):
            self._Fake([self._payload()]).observe("random", {"source": "nope"})
        with self.assertRaises(WorldError):
            self._Fake([self._payload()], cfg={"enabled": False}).observe("random")

    def test_discover_tool_is_advertised(self):
        names = {t["function"]["name"] for t in tool_schemas()}
        self.assertIn("discover", names)


class LocalWorldTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = make_paths(self.tmp.name)
        self.world = LocalWorld(self.paths.lab, self.paths.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_load_and_cpu(self):
        obs = self.world.observe("loadavg")
        self.assertIn("load1", obs.features)
        self.assertGreater(obs.features["ncpu"], 0)
        cpu = self.world.observe("cpu_freq")
        self.assertIn("count", cpu.features)

    def test_time_probe_is_numeric(self):
        obs = self.world.observe("time_probe", {"reps": 3})
        if "error" in obs.features:
            self.skipTest("numpy unavailable")
        self.assertGreater(obs.features["mean_ms"], 0)
        self.assertEqual(obs.features["reps"], 3)


class WebPolicyTests(unittest.TestCase):
    def test_private_hosts_rejected_without_network(self):
        world = WebWorld({"fetch_enabled": True, "max_redirects": 3})
        for url in ("http://127.0.0.1/", "http://169.254.169.254/latest/meta-data",
                    "http://10.0.0.1/", "file:///etc/passwd"):
            with self.assertRaises(WorldError):
                world.observe("fetch", {"url": url})

    def test_empty_search_rejected(self):
        with self.assertRaises(WorldError):
            WebWorld({}).observe("search", {"q": "  "})


if __name__ == "__main__":
    unittest.main()
