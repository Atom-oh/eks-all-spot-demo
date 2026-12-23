import unittest
from searchreport import verdict
R = lambda **q: {"load_ok": True, "rps": 100, "search": {"failed": 0}, "lost": 0, "acked": 10, "data_restarts": 0, "data_left_cluster": [], "worst_10s_p99_ms": 100} | q
class T(unittest.TestCase):
    def runs(self, **q): return {t: [R(**q.get(t, {})) for _ in range(3)] for t in ("one", "all", "nospot")}
    def test_clean(self): self.assertTrue(verdict(self.runs())["ok"])
    def test_missing(self): r = self.runs(); r["all"].pop(); self.assertIsNone(verdict(r)["ok"])
    def test_one_lost_write_in_one_run_fails(self): r = self.runs(); r["one"][0] = R(lost=1); v = verdict(r); self.assertFalse(v["ok"]); self.assertFalse(v["writes"])
    def test_budget(self):   # 100 rps * 30 days * 0.05 % = 129,600; half of it is 64,800
        self.assertTrue(verdict(self.runs(one={"search": {"failed": 1080}}))["searches"]); self.assertFalse(verdict(self.runs(one={"search": {"failed": 1081}}))["searches"])
    def test_on_demand(self): self.assertFalse(verdict(self.runs(all={"worst_10s_p99_ms": 1500}))["on_demand"]); self.assertTrue(verdict(self.runs(one={"worst_10s_p99_ms": 1500}))["on_demand"])
if __name__ == "__main__": unittest.main()
