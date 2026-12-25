import json, os, sys, tempfile, unittest
H = os.path.dirname(os.path.abspath(__file__)); W = tempfile.mkdtemp(); os.environ["WORK"] = W; os.makedirs(f"{W}/scaling"); sys.path.insert(0, H)
import reduce
B = [100, 500, 1000]
def sec(t, ok, bad=0, hist=None): return {"t": t, "sent": ok + bad, "codes": {"200": ok} | ({"partial": bad} if bad else {}), "hist": hist or [ok, 0, 0, 0]}
class Latency(unittest.TestCase):
    def test_upper_edge_of_the_bucket(self):
        self.assertEqual(reduce.quantile([98, 1, 1, 0], B, .5), 100); self.assertEqual(reduce.quantile([98, 1, 1, 0], B, .99), 500); self.assertEqual(reduce.quantile([0, 0, 0, 0], B, .99), None)
    def test_slower_than_the_last_bucket_has_no_number(self): self.assertIsNone(reduce.quantile([1, 0, 0, 9], B, .99))
class Search(unittest.TestCase):
    """Two old nodes and one new one that gets its copy at +20 s, answers from +21 s and is dropped after the load went down at +100 s."""
    def setUp(self):
        t0 = 1000; N = {"i0": {"name": "old-a"}, "i1": {"name": "old-b"}, "i2": {"name": "fresh"}}; probe = []
        for t in range(-10, 120):
            at = (t0 + t) * 1000; have = ["old-a", "old-b"] + ["fresh"] * (t >= 20); rows = [{"shard": str(s), "prirep": "s", "state": "STARTED", "node": n} for n in have for s in range(3)]
            stats = {"indices": {"offers": {"shards": {str(s): [{"routing": {"node": i}, "search": {"query_total": 100 * (t + 10) if i != "i2" else 100 * (t - 20), "query_current": 0}} for i, n in N.items() if n["name"] in have] for s in range(3)}}}}
            nodes = {"nodes": {i: {"name": n["name"], "thread_pool": {"search": {"queue": 7 if n["name"] == "fresh" and t == 25 else 0, "active": 1}}} for i, n in N.items() if n["name"] in have or t >= 15}}
            ars = {"nodes": {"i0": {"adaptive_selection": {i: {"outgoing_searches": 4, "rank": "1.0"} if t >= 23 or i != "i2" else {} for i in N if t >= 21 or i != "i2"}}}}
            probe += [{"what": w, "t0_ms": at, "t1_ms": at + 10, "body": b} for w, b in (("shards", rows), ("queries", stats), ("nodes", nodes), ("ars:data-a", ars))]
        json.dump({"case": "default", "rep": 1, "low": 10, "high": 20, "start": t0 - 60, "t0": t0, "t1": t0 + 100, "t2": t0 + 120, "done": t0 + 20, "warm": None, "old": ["old-a", "old-b"], "want": {"search-a": [[t0 - 5, 1], [t0 + 5, 2]]}, "pods": {"old-a": {"seen": 1, "zone": "a"}, "old-b": {"seen": 1, "zone": "b"}, "fresh": {"seen": t0 + 5, "node": "ip-1", "ready": t0 + 18, "zone": "a"}}, "nodes": {"ip-1": {"seen": t0 + 8, "ready": t0 + 14, "type": "r6g.large", "capacity": "on-demand", "zone": "a"}},
                   "cpu": {"fresh": [[(t0 + t) * 1000, t * 1000000, t * 10, t * 5, 0] for t in range(10, 100)]}, "load": [{"bounds": B, "seconds": {"search": [sec(t0 + t, 20, 5 if 21 <= t < 23 else 0) for t in range(-60, 120)], "write": []}}], "probe": probe}, open(f"{W}/scaling/search-default-1.json", "w"))
        self.old, reduce.H = reduce.H, tempfile.mkdtemp(); os.makedirs(f"{reduce.H}/results"); out, sys.stdout = sys.stdout, open(os.devnull, "w")
        try: reduce.reduce("search-default-1")
        finally: sys.stdout.close(); sys.stdout = out
        self.text = open(f"{reduce.H}/results/search-default-1.json").read(); self.o = json.loads(self.text); reduce.H = self.old
    def test_order_of_a_new_node(self):
        n = self.o["new_nodes"]["n1"]; self.assertEqual([n[x] for x in ("pod_wanted", "node_seen", "node_ready", "in_cluster", "pod_ready", "first_copy_started", "all_copies_started", "first_query")], [5, 8, 14, 15, 18, 20, 20, 21]); self.assertEqual(n["ars_known"], {"data-a": 23})
    def test_cpu_and_queue_after_the_first_copy(self): self.assertEqual({x: self.o["new_nodes"]["n1"]["first_60s"][x] for x in ("cores", "throttled_pct", "queue_max")}, {"cores": 1.0, "throttled_pct": 50.0, "queue_max": 7})
    def test_failures_are_counted_where_they_happened(self): self.assertEqual((self.o["growing"]["failed"], self.o["shrinking"]["failed"], self.o["calm"]["failed"]), (10, 0, 0)); self.assertEqual([x[0] for x in self.o["bad_seconds"]], [21, 22])
    def test_what_waits_counts_as_sent(self): x = next(x for x in self.o["share_pct"] if x[0] == 23); self.assertEqual((x[1]["n1"], x[3]["n1"], x[4]["n1"]), (33.3, 33.3, 4)); self.assertGreater(x[2]["n1"], x[1]["n1"])
    def test_no_name_of_a_node_or_pod(self): self.assertFalse([x for x in ("ip-1", "fresh", "old-a") if x in self.text])
if __name__ == "__main__": unittest.main()
