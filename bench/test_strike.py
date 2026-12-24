"""The experiment may only hit the nodes of this run, also after an earlier run that failed half way. AWS is a stand-in here."""
import copy, json, os, unittest
from unittest import mock
from test_fare_diary import LAB
import fare, strike

class Cloud:
    """Instances with tags, and FIS that takes every running instance whose tags match, like the real one."""
    def __init__(s, n=9):
        s.i = {f"i-{x}": {"Project": "test", "karpenter.sh/nodepool": "app"} for x in range(n)}; s.hit = []; s.deaf = set(); s.stopped = []
        s.t = {"base": {"id": "base", "description": "d", "roleArn": "r", "tags": {"Name": "x"}, "actions": {"go": {}}, "stopConditions": [{"source": "alarm"}],
                        "targets": {"nodes": {"selectionMode": "ALL", "resourceTags": {"Project": "test", "karpenter.sh/nodepool": "app", strike.TAG: "reclaim"}}}}}
    def aws(s, *a):
        opt = lambda q: a[a.index(q) + 1]
        if a[1] == "describe-instances": return {"Reservations": [{"Instances": [{"InstanceId": i, "Tags": [{"Key": q, "Value": v} for q, v in t.items()]} for i, t in s.i.items() if strike.TAG in t]}]}
        if a[1] == "get-experiment-template": return {"experimentTemplate": copy.deepcopy(s.t[opt("--id")])}
        if a[1] == "create-experiment-template": t = json.loads(opt("--cli-input-json")); s.t["copy"] = t; return {"experimentTemplate": {"id": "copy"}}
        if a[1] == "list-experiment-resolved-targets": return {"resolvedTargets": [{"targetInformation": {"resourceArn": f"arn:aws:ec2:x:1:instance/{i}"}} for i in s.hit]}
        raise AssertionError(a)
    def sh(s, _, service, call, *a):
        opt = lambda q: a[a.index(q) + 1]
        if call == "create-tags":
            q, v = opt("--tags").split(","); ids = a[a.index("--resources") + 1:a.index("--tags")]
            for i in ids:
                if i not in s.deaf: s.i[i][q[4:]] = v[6:]
        elif call == "delete-tags":
            for i in a[a.index("--resources") + 1:a.index("--tags")]: s.i[i].pop(strike.TAG, None)
        elif call == "delete-experiment-template": del s.t[opt("--id")]
        elif call == "stop-experiment": s.stopped.append(opt("--id"))
        else: raise AssertionError(call)
    def start(s, t):
        want = s.t[t]["targets"]["nodes"]["resourceTags"]; s.hit = sorted(i for i, g in s.i.items() if want.items() <= g.items()); return "exp", 100.0

class Strike(unittest.TestCase):
    def setUp(self):
        self.c = Cloud(); self.three = ["i-0", "i-3", "i-6"]
        for q, v in (("aws", self.c.aws), ("sh", self.c.sh), ("log", lambda *a: None)):
            p = mock.patch.object(strike, q, v); p.start(); self.addCleanup(p.stop)
        p = mock.patch.dict(strike.E, {"NAME": "test", "AWS_REGION": "x"}); p.start(); self.addCleanup(p.stop)
    def clean(self): self.assertEqual(([i for i, t in self.c.i.items() if strike.TAG in t], list(self.c.t)), ([], ["base"]))
    def test_hits_the_chosen_and_leaves_nothing(self):
        self.assertEqual(strike.strike("base", self.three, self.c.start), ("exp", 100.0)); self.assertEqual(self.c.hit, self.three); self.clean()
    def test_an_experiment_that_does_not_start_leaves_no_tag_and_the_next_test_hits_three(self):
        def broken(t): raise SystemExit("experiment failed")
        with self.assertRaises(SystemExit): strike.strike("base", list(self.c.i), broken)
        self.clean(); strike.strike("base", self.three, self.c.start); self.assertEqual(self.c.hit, self.three)
    def test_a_test_of_three_stops_while_tags_of_a_killed_run_are_left(self):
        for old in ("reclaim", "run-1-abc"):
            for i in self.c.i: self.c.i[i][strike.TAG] = old
            with self.assertRaisesRegex(strike.Refused, "9 running instances still carry"): strike.strike("base", self.three, self.c.start)
            self.assertEqual(self.c.hit, []); self.assertEqual({t[strike.TAG] for t in self.c.i.values()}, {old})   # not ours to remove
    def test_a_run_at_the_same_time_stops_it(self):
        real = strike.copy_of
        def meanwhile(*a): self.c.i["i-1"][strike.TAG] = "run-2-other"; return real(*a)
        with mock.patch.object(strike, "copy_of", meanwhile), self.assertRaisesRegex(strike.Refused, "another run"): strike.strike("base", self.three, self.c.start)
        self.assertEqual(self.c.hit, []); self.assertEqual([i for i, t in self.c.i.items() if strike.TAG in t], ["i-1"]); self.assertEqual(list(self.c.t), ["base"])
    def test_a_chosen_node_that_is_gone_stops_it(self):
        self.c.deaf = {"i-3"}
        with mock.patch.object(strike.time, "sleep"), mock.patch.object(strike.verify, "__defaults__", (0,)), self.assertRaisesRegex(strike.Refused, "only 2 of 3"): strike.strike("base", self.three, self.c.start)
        self.assertEqual(self.c.hit, []); self.clean()
    def test_a_template_without_the_tag_is_refused(self):
        del self.c.t["base"]["targets"]["nodes"]["resourceTags"][strike.TAG]
        with self.assertRaises(strike.Refused): strike.strike("base", self.three, self.c.start)
        self.assertEqual(self.c.hit, []); self.clean()

    def test_fis_takes_other_instances_than_the_chosen(self):
        self.c.i["i-3"]["karpenter.sh/nodepool"] = "search"   # FIS also looks at the pool, so it finds only two
        with self.assertRaisesRegex(strike.Refused, "FIS took 2 instances"): strike.strike("base", self.three, self.c.start)
        self.assertEqual(self.c.stopped, ["exp"]); self.clean()
    def test_ctrl_c_while_the_targets_are_looked_up_stops_the_experiment(self):
        with mock.patch.object(strike, "resolved", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt): strike.strike("base", self.three, self.c.start)
        self.assertEqual(self.c.stopped, ["exp"]); self.clean()
    def test_a_clean_up_that_fails_is_said_again_at_the_end(self):
        def sh(*a):
            if "delete-tags" in a: raise RuntimeError("throttled")
            return self.c.sh(*a)
        with mock.patch.object(strike, "sh", sh), mock.patch.object(strike.atexit, "register") as last: strike.strike("base", self.three, self.c.start)
        self.assertIn("NOT DONE, do it by hand: aws ec2 delete-tags", last.call_args[0][1])

class Inject(unittest.TestCase):
    def test_the_shared_function_asks_too(self):
        with mock.patch.dict(os.environ), mock.patch.object(fare, "choose") as choose, mock.patch.object(fare, "strike") as hit, mock.patch.object(fare, "log"):
            os.environ.pop("MASS_RECLAIM", None)
            for f in ("all", "all-before"):
                rec = {}; fare.inject(f, "a", rec); self.assertIn("MASS_RECLAIM=approved", rec["error"])
            choose.assert_not_called(); hit.assert_not_called()
    def test_no_capacity_ends_when_the_reclaim_is_refused(self):
        with mock.patch.object(fare, "choose", return_value=(["n"], ["i-0"], 1)), mock.patch.object(fare, "strike", side_effect=strike.Refused("no")), mock.patch.object(fare, "NF", {"reclaim": "r", "no_capacity_anywhere": "i"}), \
             mock.patch.object(fare, "experiment", return_value=("exp-ice", 1.0)), mock.patch.object(fare, "quietly") as stop, mock.patch.object(fare, "log"):
            rec = {}; fare.inject("three+nocap", "a", rec)
            self.assertIn("Refused", rec["error"]); stop.assert_called_once_with("fis", "stop-experiment", "--id", "exp-ice")

if __name__ == "__main__": unittest.main()
