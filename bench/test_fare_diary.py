"""A new node can get the private IP, and so the name, of a node that was reclaimed. It must not count as the old one."""
import os, unittest
from unittest import mock
LAB = {"ZONE_A": "ap-northeast-2a", "ZONE_B": "ap-northeast-2b", "ZONE_C": "ap-northeast-2c", "NODE_FIS": "{}", "FIS": "{}", "AWS_REGION": "ap-northeast-2", "NAME": "test"}
for q, v in LAB.items(): os.environ.setdefault(q, v)
import fare

def node(t, w, name="n1", c="spot"): return {"t": t, "k": "node", "n": name, "w": w, "z": fare.E["ZONE_A"], "r": "app", "c": c, "i": "m"}
def pod(t, w, name, on=None): return {"t": t, "k": "pod", "n": name, "w": w, "s": "query", "z": "a", "r": "main", **({"o": on} if on else {})}

class ReusedName(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(fare, "prices", lambda types: {"m": {"on-demand": 2.0, "spot": {"a": 1.0}}}); p.start(); self.addCleanup(p.stop)
        self.diary = [node(0, "new"), node(10, "ready"), pod(11, "new", "old"), pod(12, "bound", "old", "n1"), pod(20, "ready", "old"),
                      pod(150, "term", "old"), node(220, "gone"),
                      node(500, "new"), node(510, "ready"), pod(511, "new", "later"), pod(512, "bound", "later", "n1"), pod(520, "ready", "later"),
                      pod(1200, "term", "later"), node(1300, "gone")]
    def test_only_pods_of_the_reclaimed_node_count(self):
        m = fare.story_of(self.diary, 0, 1400, 100, {"n1"})["move"]
        self.assertEqual((m["pods_hit"], m["last_sigterm_s"]), (1, 60))
    def test_both_nodes_are_paid_for(self):
        s = fare.story_of(self.diary, 0, 1400, 100, {"n1"})
        self.assertEqual(len(s["nodes"]), 2); self.assertAlmostEqual(s["cost"]["spot_node_min"], (220 + 800) / 60, 3)
    def test_a_pod_removed_after_its_node_still_counts(self):
        d = [e for e in self.diary if not (e["n"] == "old" and e["w"] == "term")] + [pod(230, "gone", "old")]
        self.assertEqual(fare.story_of(d, 0, 1400, 100, {"n1"})["move"]["last_sigterm_s"], 140)

if __name__ == "__main__": unittest.main()
