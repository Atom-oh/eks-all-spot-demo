import collections, os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flow
Z = lambda x: {"1": "a", "2": "b", "3": "c"}.get(x.split(".")[0])
def rec(s, d, sp, dp, n, a, b, way="egress", st="OK"): return f"{s} {d} {sp} {dp} {n} {a} {b} {way} {st} - -"
class Flow(unittest.TestCase):
    def run_one(self, *lines):
        r = {"x": {"from": 100, "to": 200, "stop": 204, "addr": {"1.1": ["mesh", "load", "a"], "2.1": ["mesh", "web", "b"], "1.2": ["plain", "web", "a"], "3.9": ["monitoring", "prometheus", "c"]}, "n": collections.Counter()}}
        bad = flow.add(lines, r, Z); return flow.table(r["x"]["n"]), bad
    def test_only_the_sender_counts(self):
        t, _ = self.run_one(rec("2.1", "1.1", 8080, 40000, 1000, 110, 119), rec("2.1", "1.1", 8080, 40000, 1000, 110, 119, "ingress"))
        self.assertEqual(t["mesh"], {"same_zone": 0, "other_zone": 1000, "response": 1000})
    def test_edge_is_split_by_time(self):
        t, _ = self.run_one(rec("1.1", "2.1", 40000, 8080, 600, 70, 129)); self.assertEqual(t["mesh"], {"same_zone": 0, "other_zone": 300, "response": 0})
    def test_idle_tail_carries_nothing(self):
        t, _ = self.run_one(rec("2.1", "1.1", 8080, 40000, 1050, 100, 234)); self.assertEqual(t["mesh"]["response"], 1000)
    def test_outside_the_span_and_the_vpc(self):
        t, _ = self.run_one(rec("1.1", "2.1", 1, 8080, 600, 200, 260), rec("1.1", "9.9", 1, 443, 600, 110, 120)); self.assertTrue(all(not v for x in t.values() for v in x.values()))
    def test_kinds(self):
        t, bad = self.run_one(rec("1.1", "1.2", 5, 8080, 1, 110, 110), rec("1.1", "2.7", 5, 15012, 2, 110, 110), rec("1.1", "3.7", 5, 53, 4, 110, 110), rec("3.9", "2.1", 5, 9100, 8, 110, 110), rec("1.1", "1.9", 5, 10250, 16, 110, 110), rec("1.1", "1.9", 5, 1, "-", 110, 110, st="SKIPDATA"))
        self.assertEqual([t[k]["same_zone"] + t[k]["other_zone"] for k in flow.KIND], [0, 1, 2, 4, 8, 16]); self.assertEqual(bad, 1)
if __name__ == "__main__": unittest.main()
