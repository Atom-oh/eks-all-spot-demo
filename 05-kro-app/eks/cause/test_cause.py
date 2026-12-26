"""python3 -m unittest, in this folder. AWS and Kubernetes are stand-ins."""
import collections, json, os, sys, unittest
from unittest import mock
H = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, f"{H}/../../../bench")
from test_fare_diary import LAB   # sets the environment and answers the calls that fare.py makes while it is loaded
for q, v in {"WORK": "/nonexistent", "IMAGE": "i", "TABLE": "t", "QUEUE": "q"}.items(): os.environ.setdefault(q, v)
import analyse, reclaim as run

BASE = {"code": 503, "why": "via_upstream", "flags": "-", "ms": 1, "leaving_s": None, "off_list_s": None}
class Kind(unittest.TestCase):
    def test_every_candidate(s):
        for want, change in {"full": {}, "C": {"leaving_s": 3}, "D": {"leaving_s": 12, "flags": "UC", "why": "reset"}, "E": {"code": 504, "flags": "UT", "why": "timeout"}, "G": {"off_list_s": 2}, "nobody": {"flags": "UH", "why": "no_healthy_upstream"}}.items():
            s.assertEqual(analyse.kind(BASE | change), want)
    def test_slow_answer(s): s.assertEqual(analyse.kind(BASE | {"code": 0, "why": "", "flags": "DC", "ms": 2000}), "E")

class Order(unittest.TestCase):
    def test_numbers(s): s.assertEqual(collections.Counter(a for a, _ in run.order()), {"before": 3, "after": 3, "deadline": 3, "no-kill": 2}); s.assertEqual(len(set(run.order())), 11)
    def test_as_written_down(s): s.assertIn(", ".join(a for a, _ in run.order()), open(f"{H}/../../CRITERIA.md").read())

class Safe(unittest.TestCase):
    def go(s, spot=5, zones="abc", tags=None, life="spot", done=0):
        t = [{"Key": q, "Value": v} for q, v in ({"Project": run.E["NAME"], f"kubernetes.io/cluster/{run.E['NAME']}": "owned"} | (tags or {})).items()]
        I = {"Reservations": [{"Instances": [{"Tags": t, "InstanceLifecycle": life, "Placement": {"AvailabilityZone": z}} for z in zones]}]}
        with mock.patch.object(run.fare, "aws", return_value=I), mock.patch.object(run.fare, "nodes", return_value=[{"metadata": {"labels": {"karpenter.sh/capacity-type": "spot"}}}] * spot), mock.patch.object(run, "strikes", return_value=done): run.refuse_unless_safe(["i"] * 3)
    def test_allowed(s): s.go()
    def test_refused(s):
        for q in ({"spot": 3}, {"zones": "aab"}, {"tags": {"Project": "other"}}, {"life": None}, {"done": 13}):
            with s.assertRaises(PermissionError): s.go(**q)

class App(unittest.TestCase):
    def test_only_the_query_deadline_changes(s):
        env = {"IMAGE": "i", "TABLE": "t", "ZONE_A": "1", "ZONE_B": "2", "ZONE_C": "3"}
        with mock.patch.dict(run.P5.E, env): a, b = run.app("v1", 50).splitlines(), run.app("v1", 70).splitlines()
        s.assertEqual([(x.strip(), y.strip()) for x, y in zip(a, b) if x != y], [("- {name: query, min: 3, max: 40, longestRequestSeconds: 50}", "- {name: query, min: 3, max: 40, longestRequestSeconds: 70}")])
if __name__ == "__main__": unittest.main()
