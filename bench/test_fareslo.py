import unittest
from fareslo import *
class T(unittest.TestCase):
    def test_most(self):
        n = 540 * 30 * 86400   # half of the budget: 349,920
        self.assertEqual(most(0, 34992, 0, n), 10); self.assertEqual(most(0, 34993, 0, n), 9); self.assertEqual(most(349921, 1, 0, n), -1)
        self.assertIsNone(most(0, 0, 0, n)); self.assertIsNone(most(0, 100, 400_000, n)); self.assertEqual(most(0, 35092, 400_000, n), 10)
    def test_after(self):
        d = {"query": {"per_10s": [[50, 10, 0, 100], [60, 10, 0, 100], [70, 0, 0, 100], [80, 50, 0, 100]]}}
        self.assertEqual(after(d, "query", 60, 80), 100)
    def test_entry(self): self.assertEqual(entry("query"), 540 / 3 * S["switch_s"])
if __name__ == "__main__": unittest.main()
