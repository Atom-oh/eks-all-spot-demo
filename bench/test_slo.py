import unittest
import slo
run = lambda f, by=None: {"failed": f, **({"by_client": {z: {"sent": 1, "failed": n} for z, n in by.items()}} if by else {})}
class T(unittest.TestCase):
    def test_budget(self): self.assertAlmostEqual(slo.BUDGET, 21.6); self.assertAlmostEqual(slo.LIMIT, 10.8)
    def test_one_zone_is_not_hidden_by_the_average(self):
        a, z = slo.minutes(run(12000, {"a": 12000, "b": 0, "c": 0})); self.assertAlmostEqual(a, 1 / 3); self.assertAlmostEqual(z, 1)
    def test_entry(self): self.assertEqual(slo.entry(), (1 / 3, 1))
    def test_missing_is_reported(self): self.assertIn("bad_canary", slo.month({"surge": [run(36)]})[3])
    def test_zero_failures_by_zone_is_a_value(self): self.assertNotIn("zone by zone", slo.month({"zone": [run(0, {"a": 0})]})[3])
