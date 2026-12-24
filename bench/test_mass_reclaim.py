"""Reclaiming everything needs the consent of the account owner, also when fare.py is started by hand."""
import os, pathlib, subprocess, sys, tempfile, unittest
from unittest import mock
from test_fare_diary import LAB
import fare

class Consent(unittest.TestCase):
    def test_only_the_two_mass_faults_ask(self):
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("MASS_RECLAIM", None)
            self.assertEqual([f for f in fare.FAULTS if not fare.mass_reclaim_ok(f)], ["all-before", "all"])
            os.environ["MASS_RECLAIM"] = "yes"; self.assertFalse(fare.mass_reclaim_ok("all"))
            os.environ["MASS_RECLAIM"] = "approved"; self.assertTrue(fare.mass_reclaim_ok("all"))
    def test_the_command_stops_before_it_changes_anything(self):
        with tempfile.TemporaryDirectory() as d:
            for tool in ("kubectl", "aws"):   # stand-ins that only write down how they were called
                with open(f"{d}/{tool}", "w") as f: f.write(f'#!/bin/sh\necho "{tool} $*" >> "{d}/calls"\n')
                os.chmod(f"{d}/{tool}", 0o755)
            env = {q: v for q, v in (os.environ | LAB).items() if q != "MASS_RECLAIM"} | {"PATH": f"{d}:{os.environ['PATH']}", "WORK": d}
            for a in (["sale", "--arm", "2", "--fault", "all"], ["reclaim", "--fault", "all"]):
                r = subprocess.run([sys.executable, fare.__file__, *a], env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 1); self.assertIn("MASS_RECLAIM=approved", r.stderr)
            log = pathlib.Path(d, "calls"); calls = log.read_text().splitlines() if log.exists() else []
            self.assertEqual([c for c in calls if not c.startswith("kubectl get ")], [])

if __name__ == "__main__": unittest.main()
