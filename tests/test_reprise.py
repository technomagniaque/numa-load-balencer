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
import unittest.mock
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

# Ces essais vérifient le calcul « bind si ça tient » (PNP_MEM_POLICY=auto) ; le défaut
# « preferred » (0.7.0) est vérifié par test_mem_policy.py.
_AUTO_POLICY = unittest.mock.patch.dict("os.environ", {"PNP_MEM_POLICY": "auto"})


def setUpModule():
    _AUTO_POLICY.start()


def tearDownModule():
    _AUTO_POLICY.stop()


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


class LockedButAlreadyPlaced(PveBase):
    CT = "cores: 2\nmemory: 2048\n"

    def test_lock_without_pending_change_is_not_an_error(self):
        path = self.host.ct(300, self.CT)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.m.main(["apply", "--sample", "0"]), 0)   # placé
        path.write_text(path.read_text() + "lock: backup\n")              # vzdump démarre
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(self.m.main(["apply", "--sample", "0"]), 0)
        self.assertNotIn("verrouillé", err.getvalue())


class LiveCommandsOnlyWhenNeeded(PveBase):
    VM = ("cores: 2\nmemory: 2048\ntags: numa-auto\naffinity: 0-1\n"
          "numa: 1\nnuma0: cpus=0-1,hostnodes=0,memory=2048,policy=bind\n")

    def running_vm(self, body, cpus):
        self.host.vm(100, body)
        write(self.root / "run/qemu-server/100.pid", "4242\n")
        g, p = self.placed(100)
        for tid in (4242, 4243):
            write(self.root / "proc/4242/task/{}/status".format(tid),
                  "Cpus_allowed_list:\t{}\n".format(cpus(p)))
        return g, p

    def live(self, g, p, moved):
        calls, ram = [], set()
        err = io.StringIO()
        with redirect_stderr(err), unittest.mock.patch.object(
                self.m.shutil, "which", return_value="/usr/bin/migratepages"):
            ok = self.m.apply_live(p, g, run=lambda c: calls.append(c[0]) or True,
                                   moved=moved, ram_moved=ram)
        return ok, calls, ram, err.getvalue()

    def test_pinned_and_unchanged_runs_nothing(self):
        g, p = self.running_vm(self.VM, lambda p: self.m.format_cpulist(p.cpus))
        self.assertEqual(self.live(g, p, moved=False)[:3], (True, [], set()))

    def test_moved_vm_migrates_its_ram_and_reports_it(self):
        g, p = self.running_vm(self.VM, lambda p: self.m.format_cpulist(p.cpus))
        ok, calls, ram, _ = self.live(g, p, moved=True)
        self.assertEqual((ok, calls, ram), (True, ["migratepages"], {"100"}))

    def test_repinned_vm_migrates_too(self):
        g, p = self.running_vm(self.VM, lambda p: "0-63")
        self.assertEqual(self.live(g, p, moved=False)[1], ["taskset", "migratepages"])

    def test_vfio_message_only_when_something_changed(self):
        vfio = self.VM + "hostpci0: 0000:43:00.0\n"
        g, p = self.running_vm(vfio, lambda p: self.m.format_cpulist(p.cpus))
        self.assertNotIn("VFIO", self.live(g, p, moved=False)[3])
        ok, calls, ram, err = self.live(g, p, moved=True)
        self.assertIn("VFIO", err)
        self.assertEqual((calls, ram), ([], set()))     # jamais migratepages sous VFIO

    def test_unresolved_mapping_is_still_vfio(self):
        vfio = self.VM + "hostpci0: mapping=absente\n"
        g, p = self.running_vm(vfio, lambda p: "0-63")
        self.assertNotIn("migratepages", self.live(g, p, moved=True)[1])

    def test_lxc_cpuset_written_only_when_different(self):
        self.host.ct(200, "cores: 2\nmemory: 2048\n")
        g, p = self.placed(200)
        cg = self.root / "sys/fs/cgroup/lxc/200"
        write(cg / "cpuset.cpus", self.m.format_cpulist(p.cpus) + "\n")
        write(cg / "cpuset.mems", "0-3\n")
        ram = set()
        self.assertTrue(self.m.apply_live(p, g, ram_moved=ram))
        self.assertEqual((cg / "cpuset.mems").read_text(), self.m.format_cpulist(p.node_ids))
        self.assertEqual(ram, {"200"})
        before = (cg / "cpuset.cpus").stat().st_mtime_ns
        ram.clear()
        self.assertTrue(self.m.apply_live(p, g, ram_moved=ram))
        self.assertEqual(((cg / "cpuset.cpus").stat().st_mtime_ns, ram), (before, set()))


class RamOrigin(unittest.TestCase):
    def test_ram_that_followed_the_guest_leaves_no_origin(self):
        s = st.record_moves({}, {"a": ((1,), (2,)), "b": ((1,), (2,))}, {"a": "7", "b": "8"},
                            now=10.0, ram_moved={"a"})
        self.assertNotIn("home", s["a"])
        self.assertEqual(s["b"]["home"], [1])
        s = st.record_moves(s, {"b": ((2,), (3,))}, {"b": "8"}, now=20.0, ram_moved={"b"})
        self.assertNotIn("home", s["b"])            # ancienne origine effacée aussi

    def test_lxc_restart_forgets_origin(self):
        case = PveBase("setUp")
        case.setUp()
        self.addCleanup(case.tearDown)
        case.host.ct(300, "cores: 2\nmemory: 2048\n")
        cg = case.root / "sys/fs/cgroup/lxc/300"
        cg.mkdir(parents=True)
        g = case.m.load_guests()[0]
        first = case.m.boot_id(g)
        self.assertTrue(first.startswith("cg"))
        state = st.record_moves({}, {"300": ((1,), (2,))}, {"300": first}, now=1.0)
        self.assertEqual(st.home(state, "300", first), (1,))
        # arrêt puis redémarrage : nouveau cgroup. Sous cgroup v2 l'inode est l'id du
        # cgroup, jamais réutilisé ; ici on garde l'ancien répertoire pour l'imiter
        cg.rename(cg.with_name("300-ancien"))
        cg.mkdir()
        self.assertNotEqual(case.m.boot_id(g), first)
        self.assertEqual(st.home(state, "300", case.m.boot_id(g)), ())


class KvmLiveOnlyWhenNeeded(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        r710_sysfs(self.root)
        self.k = load_script("knp_live", NUMA_DIR / "kvm/kvm-numa-place", {})
        self.k.SYSFS, self.k.PROC = str(self.root / "sys"), str(self.root / "proc")
        self.k.PIDS = str(self.root / "run")

    def test_numatune_live_only_after_a_move_and_reported(self):
        tune = ("<numatune><memory mode='strict' nodeset='0'/></numatune>"
                "<metadata><np:place xmlns:np='urn:numa-place:1' mode='auto'/></metadata>")
        v = FakeVirsh({"web": domain("web", 2, extra=tune)}, running=("web",))
        nodes = self.k.linux.read_topology(self.k.SYSFS)
        (vm, p), = self.k.build_plan(nodes, self.k.load_vms(v), spread=True)
        self.assertEqual(p.policy, "bind")
        write(self.root / "run/web.pid", "77\n")
        write(self.root / "proc/77/task/77/status",
              "Cpus_allowed_list:\t{}\n".format(self.k.core.format_cpulist(p.cpus)))
        ram = set()
        with redirect_stderr(io.StringIO()):
            self.assertTrue(self.k.apply_live(vm, p, v, moved=False, ram_moved=ram))
        self.assertEqual(([c for c in v.calls if c[0] == "numatune"], ram), ([], set()))
        with redirect_stderr(io.StringIO()):
            self.assertTrue(self.k.apply_live(vm, p, v, moved=True, ram_moved=ram))
        self.assertEqual((len([c for c in v.calls if c[0] == "numatune"]), ram), (1, {"web"}))


class Dom0MemoryNeverEmpty(unittest.TestCase):
    def test_xl_failures_are_errors_and_nothing_is_cached(self):
        for failing in ("debug-keys", "dmesg"):
            run = lambda cmd, f=failing: None if cmd[1] == f else ""  # noqa: E731
            with self.assertRaises(xen.XlError):
                xen.dom0_memory_cached(run, {}, now=1.0)

    def test_dom0_missing_from_report_is_an_error(self):
        report = "(XEN) Memory location of each domain:\n(XEN) d5 (total: 10):\n(XEN)     Node 0: 10\n"
        with self.assertRaises(xen.XlError):
            xen.dom0_memory(lambda cmd: report if cmd[1] == "dmesg" else "")

    def test_xcpng_stops_when_dom0_memory_unknown(self):
        m = load_script("xnp_dom0", NUMA_DIR / "xcp-ng/xcpng-numa-place", {})
        from test_xen import FakeXe
        xe = FakeXe()

        def run(cmd):
            return None if cmd[:2] == ["xl", "debug-keys"] else xe(cmd)
        with tempfile.TemporaryDirectory() as tmp:
            m.STATE = str(Path(tmp) / "state.json")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(m.main(["apply", "--sample", "0"], run=run), 1)
            self.assertFalse(Path(m.STATE).exists())
        self.assertIn("debug-keys", err.getvalue())
        self.assertFalse([c for c in xe.calls if c[:2] == ["xe", "vm-param-set"]])


if __name__ == "__main__":
    unittest.main()
