import unittest
from farereport import *
def S(f, arm=1, rep=1, **k): return {"scenario": "sale", "arm": arm, "story": "a", "fault": "", "rep": rep, "file": "x", "query": {"sent": 1000, "failed": f}, "book": {"sent": 0, "failed": 0}} | k
def C(label, room, rep, f, cut, term, delay=60, file="x", fault=""): return {"scenario": "reclaim", "label": label, "room": room, "rep": rep, "fault": fault, "temp_prefers": "on-demand", "file": file, "queue_delay_s": delay, "query": {"sent": 100000, "failed": f}, "book": {"sent": 0, "failed": 0}, "long": {"cut": cut}, "move": {"last_sigterm_s": term}}
class T(unittest.TestCase):
    def test_better(self):
        self.assertTrue(better([1, 1, 1], [2, 2, 2], 30, .5)); self.assertFalse(better([1, 1, 3], [2, 2, 2], 30, .5)); self.assertFalse(better([1.6, 1.6, 1.6], [2, 2, 2], 30, .1)); self.assertFalse(better([.1, .1, .1], [.3, .3, .3], 30, .5)); self.assertIsNone(better([1], [2], 30, .5)); self.assertFalse(better([0, 0, 0], [0, 0, 0], 30, .1))
    def test_arm(self):
        R = lambda *v: [S(f, a, r) for a, f in enumerate(v, 1) for r in (1, 2, 3)]
        self.assertEqual(arms(R(100, 40, 10, 0))[2]["arm"], 3); self.assertEqual(arms(R(100, 40, 39, 0))[2]["arm"], 2); self.assertEqual(arms(R(100, 99, 10, 0))[2]["arm"], 1); self.assertIsNone(arms(R(100, 40, 10, 0)[:5])[2]["arm"])
    def test_strong(self):
        R = lambda two, five: [S(two, 2, r) for r in (1, 2, 3)] + [S(five, 5, r) for r in (1, 2, 3)]
        self.assertTrue(strong(R(8, 1))[2]); self.assertFalse(strong(R(8, 4))[2]); self.assertIsNone(strong(R(8, 1)[:5])[2]); self.assertEqual(arms(R(8, 1))[2]["arm"], None)
    def test_ready_at(self):
        r = {"ready": {"query-a": [[100, 5], [470, 15], [490, 27]], "query-b": [[90, 15]], "book-a": [[0, 3]]}}
        self.assertEqual((ready_at(r, "query", 0), ready_at(r, "query", 20), ready_at(r, "query", -470)), (30, 42, 0))
    def test_kc(self):
        R = lambda f, cut, term: [C(l, x, r, 0 if l == "K" else f, 50 if l == "K" else cut, 90 if l == "K" else term) for l in "KC" for x in (False, True) for r in (1, 2, 3)]
        self.assertEqual(kc(R(0, 10, 90))[1], "better"); self.assertEqual(kc(R(500, 10, 90))[1], "worse"); self.assertEqual(kc(R(0, 50, 50))[1], "only more time to spare"); self.assertEqual(kc(R(0, 50, 85))[1], "no difference"); self.assertIsNone(kc(R(0, 10, 90)[:5])[1])
    def test_delay(self):
        R = lambda dead30, alive30: [C("C", False, 1, 0, c, 0, d, "C-q-1", f) for f, d, c in (("guard-off", 60, 40), ("guard-off", 30, dead30), ("three", 60, 5), ("three", 30, alive30))]
        self.assertEqual(delay(R(10, 5))[1], 30); self.assertEqual(delay(R(40, 5))[1], 60); self.assertEqual(delay(R(10, 6))[1], 60)
    def test_breakeven(self):
        self.assertAlmostEqual(breakeven(1000, 0, 1, .001), .5); self.assertIsNone(breakeven(0, 0, 1, 1)); self.assertEqual(breakeven(1000, 0, 0, 1), 0); self.assertIsNone(breakeven(100, 5, 1, .001))
if __name__ == "__main__": unittest.main()
