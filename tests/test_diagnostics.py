import datetime as dt
import unittest

from gpupeek import demo
from gpupeek.diagnostics import Diagnostics


class Comparison(unittest.TestCase):
    def setUp(self):
        self.tracker = Diagnostics()
        self.snapshot = demo.example()
        self.node = next(n for n in self.snapshot["nodes"] if n["name"] == "worker-03")
        self.snapshot["nodes"] = [self.node]

    def observe(self, seconds):
        self.snapshot["time"] = dt.datetime.fromtimestamp(
            1800000000 + seconds, dt.timezone.utc
        ).isoformat()
        self.tracker.observe(self.snapshot)
        return self.snapshot["diagnostics"]["groups"]

    def test_persistent_gap_requires_three_readings_of_the_same_assignment(self):
        (first,) = self.observe(0)
        self.assertEqual((first["peerPct"], first["low"], first["gapPct"]), (91, 2, 67))
        self.assertEqual(self.observe(1)[0]["readings"], 1)
        self.assertFalse(self.observe(60)[0]["persistent"])
        self.assertTrue(self.observe(120)[0]["persistent"])
        self.node["jobs"][0]["uid"] = "replacement"
        self.assertEqual(self.observe(180)[0]["readings"], 1)
        self.node["devices"][1]["uuid"] = "new-board"
        self.assertEqual(self.observe(240)[0]["readings"], 1)
        self.assertEqual(self.observe(600)[0]["readings"], 1)
        self.node["devices"][2]["util"] = 0.94
        self.assertFalse(self.observe(660)[0]["candidate"])
        self.node["devices"][2]["util"] = 0.24
        self.assertEqual(self.observe(720)[0]["readings"], 1)

    def test_incomplete_or_mixed_groups_do_not_advise(self):
        for key in ("pending", "provisional", "uncertain", "shared", "stale"):
            self.node[key] = True
            self.assertEqual(self.observe(0), [], key)
            del self.node[key]
        for key in ("conflict", "mig", "stale", "model"):
            self.node["devices"][0][key] = True
            self.assertEqual(self.observe(0), [], key)
            del self.node["devices"][0][key]
        self.node["devices"][0].pop("util")
        self.assertEqual(self.observe(30), [])
        self.assertEqual(self.snapshot["diagnostics"]["skipped"], 1)
        self.node["devices"].pop()
        self.assertEqual(self.observe(60), [])

    def test_partial_does_not_count_and_unverified_interrupts(self):
        self.observe(0)
        self.snapshot["partial"] = 1
        self.observe(60)
        del self.snapshot["partial"]
        self.assertEqual(self.observe(120)[0]["readings"], 2)
        self.node["verified"] = False
        self.assertEqual(self.observe(180), [])
        self.node["verified"] = True
        self.assertEqual(self.observe(240)[0]["readings"], 1)

    def test_repeat_timestamp_or_unconfirmed_label_cannot_build_a_streak(self):
        self.snapshot["standalone"] = True
        self.node["jobs"] = []
        self.node["verified"] = False
        for t in (0, 60, 120):
            self.assertFalse(self.observe(t)[0]["identified"])
        for d in self.node["devices"]:
            d.update(podUid="same-uid", sampleAt=1800000180)
        for t in (180, 210, 240):
            self.assertEqual(self.observe(t)[0]["readings"], 1)
        self.node["devices"][0]["podUid"] = "other-uid"
        self.assertEqual(self.observe(300), [])

    def test_quiet_peers_are_not_an_alert(self):
        for d in self.node["devices"]:
            d["util"] = 0.49
        self.node["devices"][1]["util"] = 0
        self.assertFalse(self.observe(0)[0]["candidate"])
