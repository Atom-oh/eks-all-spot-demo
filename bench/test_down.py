"""99-down.sh with stand-ins for terraform, aws and kubectl. Each of them writes down how it was called; nothing real is touched."""
import base64, json, os, pathlib, subprocess, tempfile, unittest
ROOT = pathlib.Path(__file__).resolve().parent.parent
END = "https://ABC.ap-northeast-2.eks.amazonaws.com"; CA = base64.b64encode(b"our ca").decode()
TOOL = r'''#!/usr/bin/env -S python3 -IS
import json, os, sys
d = os.environ["WORK"]; tool = os.path.basename(sys.argv[0]); a = sys.argv[1:]; c = json.load(open(d + "/case.json")); line = " ".join([tool, *a])
open(d + "/calls", "a").write(line + "\n")
if tool == "sleep": sys.exit()
if tool == "terraform":
    which = "ipv6" if a[0].endswith("ipv6") else "cluster"; f = f"{d}/{which}.state"
    if "pull" in a:
        if which in c.get("unreadable", []): sys.exit("Error: state")
        print(open(f).read() if os.path.exists(f) else "")
    if "destroy" in a:
        if c.get("destroy_fails"): print("Error: DependencyViolation"); sys.exit(1)
        open(f, "w").write(json.dumps({"version": 4, "outputs": {}, "resources": []}))
if tool == "kubectl":
    if "config" in a: print(json.dumps(c["kubeconfig"]))
if tool == "aws":
    if "get-caller-identity" in a: print(c.get("account", "1111"))
    for q, v in c.get("answers", {}).items():
        if q in line: print(v)
'''
def resource(typ, mode="managed", **a): return {"mode": mode, "type": typ, "name": "x", "instances": [{"attributes": a}]}
def arn(x): return f"arn:aws:ec2:ap-northeast-2:1111:{x}"
FULL = {"version": 4, "outputs": {"name": {"value": "lab"}, "region": {"value": "ap-northeast-2"}, "vpc_id": {"value": "vpc-1"}},
        "resources": [resource("aws_subnet", arn=arn("subnet/s")), resource("aws_nat_gateway", id="nat-1", vpc_id="vpc-1"), resource("aws_eks_cluster", arn=arn("cluster/lab"), endpoint=END, certificate_authority=[{"data": CA}])]}
PARTIAL = {"version": 4, "outputs": {}, "resources": [resource("aws_vpc", "data", id="vpc-1"), resource("aws_eip", arn=arn("elastic-ip/e"), tags_all={"Project": "lab"})]}
EMPTY = {"version": 4, "outputs": {}, "resources": []}
def kubeconfig(end=END, ca=CA): return {"clusters": [{"cluster": {"server": "https://127.0.0.1:16443", "tls-server-name": end.split("//")[1], "certificate-authority-data": ca}}]}
CHANGES = ("delete", "destroy", "terminate-instances")

class Down(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup); self.d = pathlib.Path(t.name); (self.d / "bin").mkdir()   # lib.sh puts $WORK/bin first
        for n in ("terraform", "aws", "kubectl", "sleep"): p = self.d / "bin" / n; p.write_text(TOOL); p.chmod(0o755)
        (self.d / "kubeconfig").write_text("x")
    def remembered(self, account="1111"): (self.d / "down.env").write_text(f"ACCOUNT={account} NAME=lab AWS_REGION=ap-northeast-2 VPC=vpc-1 NAT=nat-1\n")
    def run_it(self, cluster=None, ipv6=None, **case):
        for n, s in (("cluster", cluster), ("ipv6", ipv6)):
            if s is not None: (self.d / f"{n}.state").write_text(json.dumps(s))
        (self.d / "case.json").write_text(json.dumps({"kubeconfig": kubeconfig()} | case))
        r = subprocess.run(["bash", str(ROOT / "scripts/99-down.sh")], env=os.environ | {"WORK": str(self.d)}, capture_output=True, text=True, timeout=60)
        self.calls = (self.d / "calls").read_text().splitlines(); self.out = r.stdout + r.stderr; (self.d / "calls").unlink(); return r.returncode
    def changes(self, tool=""): return [c for c in self.calls if c.startswith(tool) and any(w in c.split() or w + "-" in c for w in CHANGES)]

    def test_removes_all_and_the_second_run_only_looks(self):
        self.assertEqual(self.run_it(FULL), 0, self.out); self.assertTrue(any("delete nodepool --all" in c for c in self.changes("kubectl"))); self.assertTrue(self.changes("terraform"))
        self.assertTrue(all(c.startswith(f"kubectl --kubeconfig {self.d}/kubeconfig ") for c in self.calls if c.startswith("kubectl")))
        self.assertEqual(self.run_it(), 0, self.out); self.assertEqual(self.changes(), []); self.assertEqual([c for c in self.calls if c.startswith("kubectl")], []); self.assertIn("only checking", self.out)
    def test_an_empty_state_deletes_nothing_even_when_something_is_left(self):
        self.remembered(); self.assertEqual(self.run_it(EMPTY, answers={"describe-instances": "i-other"}), 1); self.assertEqual(self.changes(), []); self.assertIn("LEFT  instances: i-other", self.out)
    def test_an_empty_state_without_a_memory_is_no_success(self): self.assertEqual(self.run_it(EMPTY), 1); self.assertEqual(self.changes(), [])
    def test_the_kubeconfig_of_another_cluster(self):
        for k in (kubeconfig(end="https://OTHER.ap-northeast-2.eks.amazonaws.com"), kubeconfig(ca="b3RoZXI=")):
            self.assertEqual(self.run_it(FULL, kubeconfig=k), 0, self.out); self.assertEqual(self.changes("kubectl"), []); self.assertIn("SKIPPED", self.out); self.assertTrue(self.changes("terraform"))
    def test_another_account(self):
        self.assertEqual(self.run_it(FULL, account="9999"), 1); self.assertEqual(self.changes(), [])
        self.remembered("9999"); self.assertEqual(self.run_it(EMPTY), 1); self.assertEqual(self.changes(), [])
    def test_an_apply_that_stopped_half_way(self):
        self.assertEqual(self.run_it(PARTIAL), 0, self.out); self.assertEqual(self.changes("kubectl"), []); self.assertEqual(len(self.changes("terraform")), 1)
    def test_a_destroy_that_fails_and_then_works(self):
        self.assertEqual(self.run_it(FULL, destroy_fails=True), 1); self.assertNotIn("nothing left", self.out); self.assertIn("terraform/cluster still has 3 resources", self.out)
        self.assertEqual(self.run_it(), 0, self.out); self.assertEqual(len(self.changes("terraform")), 1)
    def test_a_state_that_cannot_be_read(self):
        self.remembered()
        for w in ("cluster", "ipv6"): self.assertEqual(self.run_it(FULL, unreadable=[w]), 1); self.assertEqual(self.changes(), []); self.assertIn(f"terraform/{w} cannot be read", self.out)
    def test_a_kept_ipv6_range_is_no_success(self):
        v6 = {"version": 4, "outputs": {}, "resources": [resource("aws_vpc_ipv6_cidr_block_association", id="a")]}
        self.assertEqual(self.run_it(FULL, v6, answers={"Ipv6CidrBlockAssociationSet": "subnet-other"}), 1); self.assertIn("IPv6 range was kept", self.out); self.assertEqual([c for c in self.changes("terraform") if "ipv6" in c], [])
    def test_only_instances_of_this_vpc_and_cluster(self):
        self.run_it(FULL, answers={"tag-key,Values=karpenter.sh/nodepool": "i-ours"}); q = next(c for c in self.calls if "tag-key,Values=karpenter.sh/nodepool" in c)
        for w in ("tag:Project,Values=lab", "vpc-id,Values=vpc-1", "tag:kubernetes.io/cluster/lab,Values=owned"): self.assertIn(w, q)
        self.assertEqual([c.split()[4] for c in self.calls if "terminate-instances" in c], ["i-ours"])
    def test_the_tagging_api_still_lists_what_is_gone(self):
        self.remembered(); old = "\t".join(arn(x) for x in ("fleet/fleet-1", "instance/i-1", "natgateway/nat-1")) + "\tarn:aws:fis:ap-northeast-2:1111:experiment/EXP1"
        self.assertEqual(self.run_it(EMPTY, answers={"resourcegroupstaggingapi": old}), 0, self.out)
        self.assertEqual(self.run_it(EMPTY, answers={"resourcegroupstaggingapi": old + "\tarn:aws:sns:ap-northeast-2:1111:topic"}), 1); self.assertIn("LEFT  anything else with the tag: arn:aws:sns", self.out); self.assertNotIn("fleet-1", self.out)
        for q in ("describe-spot-instance-requests", "describe-fleets", "list-experiments", "describe-security-group-rules"): self.assertEqual(self.run_it(EMPTY, answers={q: "x-1"}), 1, q); self.assertEqual(self.changes(), [])
    def test_a_process_id_that_now_belongs_to_something_else(self):
        p = subprocess.Popen(["/bin/sleep", "60"]); self.addCleanup(p.wait); self.addCleanup(p.kill)
        for n in ("cost.pid", "tunnel.pid"): (self.d / n).write_text(str(p.pid))
        self.assertEqual(self.run_it(FULL), 0, self.out); self.assertIsNone(p.poll())

if __name__ == "__main__": unittest.main()
