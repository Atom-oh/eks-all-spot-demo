import unittest
from report import *
def rs(f, r, usd=1): return [{"fail_pct": x, "recovery_s": y, "cost": {"usd": usd}} for x, y in zip(f, r)]
A = rs([5, 6, 5, 7, 6], [60, 70, 65, 80, 60])
class T(unittest.TestCase):
    def test_clear_win(self): self.assertTrue(verdict(A, rs([1] * 5, [10] * 5), 0)[0])
    def test_too_small(self): self.assertFalse(verdict(A, rs([4.5, 5, 4.6, 6, 5], [55, 60, 60, 70, 55]), 0)[0])
    def test_three_of_five_is_not_enough(self): self.assertFalse(verdict(A, rs([1, 1, 1, 9, 9], [10, 10, 10, 90, 90]), 0)[0])
    def test_too_expensive(self): self.assertFalse(verdict(A, rs([1] * 5, [10] * 5, 1.2), 0)[0])
    def test_noise_blocks_failures_only(self): self.assertFalse(verdict(A, rs([1] * 5, [60, 70, 65, 80, 60]), 0.6)[0])
    def test_never_recovered(self): self.assertTrue(verdict(rs([5] * 5, [None] * 5), rs([5] * 5, [100] * 5), 0)[0])
    def test_worse(self): self.assertEqual((worse(A, rs([6.05] * 5, [66] * 5)), worse(A, rs([8] * 5, [90] * 5))), ([], ["fail_pct", "recovery_s"]))
if __name__ == "__main__": unittest.main()
