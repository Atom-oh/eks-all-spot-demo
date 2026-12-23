import unittest
from metrics import *
B = [100, 500, 2000]
def sec(t, ok=100, bad=0, slow=0): return {"t": t, "sent": ok + bad + slow, "codes": {"200": ok + slow, "503": bad}, "hist": [ok, 0, slow, 0], "server": {"za|base|v1": ok + slow}}
class T(unittest.TestCase):
    def test_clean(self):
        s = [sec(t) for t in range(400)]; self.assertEqual((fail_pct(s), recovery(s, B, 10)), (0.0, 0))
    def test_outage(self):
        s = [sec(t, bad=50 if 20 <= t < 60 else 0) for t in range(400)]; self.assertEqual(recovery(s, B, 10), 40)
    def test_relapse(self):
        s = [sec(t, bad=50 if t in (20, 40) else 0) for t in range(400)]; self.assertEqual(recovery(s, B, 10), 21)
    def test_slow_only(self):
        s = [sec(t, slow=20 if 20 <= t < 60 else 0) for t in range(400)]; self.assertGreater(recovery(s, B, 10), 0)
    def test_late_blip_is_short(self):
        s = [sec(t, bad=50 if t == 75 else 0) for t in range(400)]; self.assertLessEqual(recovery(s, B, 10), 5)
    def test_never(self):
        s = [sec(t, bad=50 if t > 20 else 0) for t in range(400)]; self.assertIsNone(recovery(s, B, 10))
    def test_merge(self):
        m = merge([[sec(1)], [sec(1, bad=10)]]); self.assertEqual((m[0]["sent"], failed(m[0]), shares(m)["tier"]), (210, 10, {"base": 100.0}))
if __name__ == "__main__": unittest.main()
