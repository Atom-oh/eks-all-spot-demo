import unittest, usage as u
class T(unittest.TestCase):
    def test_absent_is_not_zero(self): self.assertIsNone(u.summary([])); self.assertEqual(u.summary([0, 0]), {"max": 0, "p95": 0})
    def test_request(self): self.assertEqual(u.summary([.1, .2], .4)["max_of_request"], .5)
    def test_size(self): self.assertEqual([u.size(x) for x in ("400m", "128Mi", "2")], [.4, 128 * 2**20, 2])
    def test_group(self): self.assertEqual([u.group(x) for x in ("query-a-54c6f78874-pxjfd", "book-b-temp-7c8-x", "guard-7f-x", "data-a-0")], ["query", "book-temp", "guard-7f-x", "data"])
    def test_split(self): self.assertEqual(u.split([("load-a", "ap-northeast-2a", 10), ("load-a", "ap-northeast-2b", 1), ("x", "ap-northeast-2b", 5)]), {"same_zone": 10, "other_zone": 1, "unknown": 5})
if __name__ == "__main__": unittest.main()
