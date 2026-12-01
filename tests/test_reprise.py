"""Tests de la reprise du 2026-12-01 : état purgé des invités disparus, mesures sans
valeur inventée, invité verrouillé sans changement, commandes coûteuses relancées
seulement quand il le faut, RAM qui a suivi la VM.

    python3 -B -m unittest discover -s tests -v
"""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from test_kvm import FakeVirsh, domain, r710_sysfs  # noqa: E402
from test_pve import load_script, write  # noqa: E402
from test_robustesse import PveBase  # noqa: E402

import numa_state as st  # noqa: E402
import numa_xen as xen  # noqa: E402

NUMA_DIR = HERE.parent


class Prune(unittest.TestCase):
    def test_forgets_missing_guests_keeps_internal_entries(self):
        state = {"100": {"ema": 1.0}, "999": {"ema": 3.0, "home": [1]},
                 "__host__": {"0": 100.0, "at": 5.0}}
        self.assertEqual(st.prune(state, ["100"]),
                         {"100": {"ema": 1.0}, "__host__": {"0": 100.0, "at": 5.0}})

    def test_pve_apply_drops_destroyed_vmid(self):
        case = PveBase("setUp")
        case.setUp()
        self.addCleanup(case.tearDown)
        case.host.ct(200, "cores: 2\nmemory: 2048\n")
        write(Path(case.m.STATE), json.dumps({"999": {"ema": 6.0, "moved": 1.0, "home": [3]},
                                              "200": {"ema": 0.5}}))
        with redirect_stderr(io.StringIO()):
            self.assertEqual(case.m.main(["apply", "--sample", "0"]), 0)
        saved = st.load(case.m.STATE)
        self.assertNotIn("999", saved)       # VMID détruit : un futur 999 repartira de zéro
        self.assertIn("200", saved)
        self.assertIn("__host__", saved)


class MeasureNeverInvents(unittest.TestCase):
    def run_measure(self, first, second, keys=()):
        reads = iter([first, second])
        clock = iter([0.0, 10.0])
        return st.measure(lambda: next(reads), 10, sleep=lambda s: None,
                          clock=lambda: next(clock), keys=keys)

    def test_started_during_sample_is_not_measured(self):
        self.assertEqual(self.run_measure({"a": 5.0}, {"a": 15.0, "b": 2.0}, ["a", "b"]),
                         {"a": 1.0})

    def test_restarted_during_sample_is_not_measured(self):
        # compteur revenu en arrière : nouveau processus QEMU, pas « 0 pCPU »
        self.assertEqual(self.run_measure({"a": 500.0}, {"a": 1.0}, ["a"]), {})

    def test_stopped_guest_is_zero(self):
        self.assertEqual(self.run_measure({"a": 5.0, "b": 1.0}, {"a": 15.0}, ["a", "b", "c"]),
                         {"a": 1.0, "b": 0.0, "c": 0.0})

    def test_unmeasured_guest_keeps_previous_average(self):
        smoothed = st.smooth({"a": {"ema": 4.0}}, self.run_measure({"a": 500.0}, {"a": 1.0}, ["a"]))
        self.assertEqual(st.usage(smoothed, "a"), 4.0)


class ReadFailuresAreErrors(unittest.TestCase):
    def test_xl_list_failure_raises(self):
        with self.assertRaises(xen.XlError):
            xen.domain_cpu_times(lambda cmd: None)

    def test_kvm_domstats_failure_stops_the_pass(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        r710_sysfs(root)
        m = load_script("knp_rep", NUMA_DIR / "kvm/kvm-numa-place", {})
        m.SYSFS, m.PROC, m.PIDS = str(root / "sys"), str(root / "proc"), str(root / "run")
        m.STATE = str(root / "state.json")
        v = FakeVirsh({"web": domain("web", 2)}, running=("web",))

        def run(cmd):
            return None if cmd[4] == "domstats" else v(cmd)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(m.main(["apply", "--sample", "1"], run=run), 1)
        self.assertIn("domstats", err.getvalue())
        self.assertFalse([c for c in v.calls if c[0] == "define"])


if __name__ == "__main__":
    unittest.main()
