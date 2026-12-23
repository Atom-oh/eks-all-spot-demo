import unittest, ami
R = lambda a, *v: [{"ami": a, "pod_ready": x} for x in v]
class T(unittest.TestCase):
    def test_rule(self):
        self.assertIsNone(ami.decide(R("al2023", *[30] * 12) + R("bottlerocket", *[20] * 9)))
        self.assertEqual(ami.decide(R("al2023", *[30] * 12) + R("bottlerocket", *[30] * 12)), "bottlerocket")
        self.assertEqual(ami.decide(R("al2023", *[30] * 12) + R("bottlerocket", *[31] * 12)), "al2023")
    def test_balance(self):
        for t in ami.TYPES: self.assertEqual(sorted(o[0] for x, o in ami.PAIRS if x == t), sorted(ami.AMIS))
    def test_seconds(self): self.assertEqual([ami.seconds(x) for x in ("3.728s", "812ms", "1m2.5s")], [3.728, .812, 62.5])
if __name__ == "__main__": unittest.main()
