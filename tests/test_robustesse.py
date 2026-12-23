"""Tests de robustesse (campagne du 2026-11-30) : erreurs qui ne doivent plus être
masquées, processus ou fichiers qui disparaissent, état, mesures, application à chaud.

    python3 -B -m unittest discover -s tests -v
"""
import io
import os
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
from test_pve import FakeHost, load_script, write  # noqa: E402
from test_xen import FakeXe  # noqa: E402

import fcntl  # noqa: E402

import numa_libvirt as lv  # noqa: E402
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


class VirshFailures(unittest.TestCase):
    """Un échec de virsh arrête le passage au lieu d'inventer une VM (1 vCPU, 0 Mo)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        r710_sysfs(self.root)
        self.m = load_script("knp_rob", NUMA_DIR / "kvm/kvm-numa-place", {})
        self.m.SYSFS = str(self.root / "sys")
        self.m.PROC = str(self.root / "proc")
        self.m.PIDS = str(self.root / "run")
        self.m.STATE = str(self.root / "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_dumpxml_failure_raises_instead_of_fake_domain(self):
        v = FakeVirsh({"web": domain("web", 2)})
        failing = lambda *a: None if a[0] == "dumpxml" else v(["virsh", "-q", "-c", "qemu:///system"] + list(a))  # noqa: E731
        with self.assertRaises(lv.LibvirtError):
            lv.load_domain(failing, "web", self.m.SYSFS)

    def test_list_failure_raises(self):
        with self.assertRaises(lv.LibvirtError):
            lv.load_domains(lambda *a: None, self.m.SYSFS)

    def test_empty_host_is_not_an_error(self):
        self.assertEqual(lv.load_domains(lambda *a: "\n", self.m.SYSFS), [])

    def test_main_stops_without_defining_anything(self):
        v = FakeVirsh({"web": domain("web", 2)})

        def run(cmd):
            return None if cmd[4] == "dumpxml" else v(cmd)
        err = io.StringIO()
        with redirect_stderr(err):
            rc = self.m.main(["apply", "--sample", "0"], run=run)
        self.assertEqual(rc, 1)
        self.assertIn("illisible", err.getvalue())
        self.assertFalse([c for c in v.calls if c[0] == "define"])
        self.assertFalse(os.path.exists(self.m.STATE))

    def test_kvm_leaves_irqs_alone_when_irqbalance_runs(self):
        """Parité avec pve-numa-place : pas de bataille avec irqbalance."""
        dev = self.root / "sys/bus/pci/devices/0000:05:00.0"
        write(dev / "msi_irqs/40", "")
        write(self.root / "proc/irq/40/smp_affinity_list", "0-23\n")
        write(self.root / "run/gpu.pid", "4242\n")
        (self.root / "proc/4242").mkdir(parents=True)
        write(self.root / "proc/77/comm", "irqbalance\n")
        v = FakeVirsh({"gpu": __import__("test_kvm").GPU}, running=("gpu",))
        nodes = self.m.linux.read_topology(self.m.SYSFS)
        pairs = self.m.build_plan(nodes, self.m.load_vms(v), spread=True)
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.m.apply_pci_irqs(nodes, pairs), (0, 0))
        self.assertIn("irqbalance", err.getvalue())
        self.assertEqual((self.root / "proc/irq/40/smp_affinity_list").read_text(), "0-23\n")
        (self.root / "proc/77/comm").write_text("bash\n")
        self.assertEqual(self.m.apply_pci_irqs(nodes, pairs)[0], 1)   # sans irqbalance : écrite


class XeFailures(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.m = load_script("xnp_rob", NUMA_DIR / "xcp-ng/xcpng-numa-place", {})
        self.m.SYSFS = self.tmp.name
        self.m.STATE = os.path.join(self.tmp.name, "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_param_get_failure_raises(self):
        xe = FakeXe()

        def run(cmd):
            if cmd[:2] == ["xe", "vm-param-get"] and "param-name=VCPUs-max" in cmd:
                return None
            return xe(cmd)
        with self.assertRaises(self.m.XeError):
            self.m.load_vms(run)

    def test_main_returns_1_and_sets_no_mask(self):
        xe = FakeXe()

        def run(cmd):
            return None if cmd[:2] == ["xe", "vm-list"] else xe(cmd)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.m.main(["apply", "--sample", "0"], run=run), 1)
        self.assertFalse([c for c in xe.calls if c[1] == "vm-param-set"])

    def test_pool_without_inventory_uuid_is_an_error(self):
        xe = FakeXe()

        def run(cmd):
            return "h1,h2" if cmd[:2] == ["xe", "host-list"] else xe(cmd)
        self.m.INVENTORY = os.path.join(self.tmp.name, "absent")
        with self.assertRaises(self.m.XeError):
            self.m.load_vms(run)


class PveBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.host = FakeHost(self.root)
        self.m = load_script("pnp_rob", NUMA_DIR / "pve/pve-numa-place", dict(
            PNP_SYSFS=str(self.root / "sys"), PNP_PROC=str(self.root / "proc"),
            PNP_PVE_DIR=str(self.root / "pve"), PNP_RUN_DIR=str(self.root / "run"),
            PNP_NODENAME="pve1", PNP_STATE=str(self.root / "state.json")))
        self.m.STATE = str(self.root / "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def placed(self, vmid):
        nodes = self.m.read_topology()
        pairs = self.m.build_plan(nodes, self.m.load_guests(), spread=True)
        return next((g, p) for g, p in pairs if g.vmid == vmid)


class PveConfRaces(PveBase):
    """Invités supprimés ou modifiés pendant le passage."""

    def test_conf_deleted_before_read_is_skipped(self):
        with redirect_stderr(io.StringIO()):
            self.assertIsNone(self.m.load_guest("lxc", str(self.root / "pve/lxc/999.conf")))

    def test_lxc_conf_changed_meanwhile_is_not_overwritten(self):
        path = self.host.ct(200, "cores: 2\nmemory: 2048\n")
        g, p = self.placed(200)
        path.write_text("cores: 2\nmemory: 4096\n")            # pct set pendant le passage
        with redirect_stderr(io.StringIO()):
            self.assertIsNone(self.m._write_conf(p, g, run=None))
        self.assertEqual(path.read_text(), "cores: 2\nmemory: 4096\n")

    def test_lxc_conf_deleted_meanwhile_is_not_recreated(self):
        path = self.host.ct(201, "cores: 2\nmemory: 2048\n")
        g, p = self.placed(201)
        path.unlink()                                            # pct destroy pendant le passage
        with redirect_stderr(io.StringIO()):
            self.assertIsNone(self.m._write_conf(p, g, run=None))
        self.assertFalse(path.exists())

    def test_lxc_conf_written_atomically_without_leftover(self):
        path = self.host.ct(202, "cores: 2\nmemory: 2048\n")
        g, p = self.placed(202)
        self.assertTrue(self.m._write_conf(p, g, run=None))
        self.assertIn("lxc.cgroup2.cpuset.cpus:", path.read_text())
        self.assertEqual(sorted(os.listdir(path.parent)), ["202.conf"])


class MovesOnlyWhenApplied(PveBase):
    """Un déplacement non écrit (invité verrouillé, qm set en échec) n'est pas retenu."""

    CT = ("cores: 2\nmemory: 2048\ntags: numa-auto\n"
          "lxc.cgroup2.cpuset.cpus: 24-25\nlxc.cgroup2.cpuset.mems: 3\n")

    def run_apply(self):
        with redirect_stderr(io.StringIO()):
            return self.m.main(["apply", "--sample", "0", "--rebalance"])

    def test_failed_apply_records_no_move(self):
        self.host.ct(300, self.CT + "lock: backup\n")
        self.assertEqual(self.run_apply(), 1)
        self.assertNotIn("moved", self.m.st.load(self.m.STATE).get("300", {}))

    def test_successful_apply_records_move(self):
        self.host.ct(300, self.CT)
        (self.root / "sys/fs/cgroup/lxc/300").mkdir(parents=True)   # conteneur en marche
        self.assertEqual(self.run_apply(), 0)       # sans --live : sa RAM reste sur le nœud 3
        entry = self.m.st.load(self.m.STATE)["300"]
        self.assertIn("moved", entry)
        self.assertEqual(entry["home"], [3])

    def test_stopped_guest_has_no_ram_origin(self):
        self.host.ct(300, self.CT)                   # arrêté : RAM allouée au démarrage
        self.assertEqual(self.run_apply(), 0)
        entry = self.m.st.load(self.m.STATE)["300"]
        self.assertIn("moved", entry)
        self.assertNotIn("home", entry)


class LivePinningSkipsNoOps(PveBase):
    """taskset / vcpupin ne sont relancés que si un thread n'a pas les bons CPU."""

    VM = ("cores: 2\nmemory: 2048\nhostpci0: 0000:43:00.0\n"
          "tags: numa-auto\naffinity: 16-23\n"
          "numa: 1\nnuma0: cpus=0-1,hostnodes=2,memory=2048,policy=bind\n")

    def threads(self, *allowed):
        for tid, cpus in enumerate(allowed, start=4242):
            write(self.root / "proc/4242/task/{}/status".format(tid),
                  "Name:\tqemu\nCpus_allowed_list:\t{}\n".format(cpus))

    def apply(self):
        self.host.vm(100, self.VM)
        write(self.root / "run/qemu-server/100.pid", "4242\n")
        calls = []
        g, p = self.placed(100)
        with redirect_stderr(io.StringIO()):
            ok = self.m.apply_one(p, g, live=True, run=lambda c: calls.append(c) or True)
        return ok, calls

    def test_all_threads_in_place_no_taskset(self):
        self.threads("16-23", "16-23", "16-23")
        self.assertEqual(self.apply(), (True, []))

    def test_one_thread_elsewhere_reapplies(self):
        self.threads("16-23", "0-63")
        ok, calls = self.apply()
        self.assertEqual(calls, [["taskset", "-a", "-cp", "16-23", "4242"]])

    def test_taskset_failure_is_reported_unless_vm_stopped(self):
        self.host.vm(100, self.VM)
        write(self.root / "run/qemu-server/100.pid", "4242\n")
        (self.root / "proc/4242").mkdir(parents=True)
        g, p = self.placed(100)
        with redirect_stderr(io.StringIO()):
            self.assertFalse(self.m.apply_live(p, g, run=lambda c: False))

            def stops(cmd):
                (self.root / "proc/4242").rmdir()      # la VM s'arrête pendant taskset
                return False
            self.assertTrue(self.m.apply_live(p, g, run=stops))

    def test_kvm_skips_vcpupin_when_threads_in_place(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        r710_sysfs(root)
        k = load_script("knp_pin", NUMA_DIR / "kvm/kvm-numa-place", {})
        k.SYSFS, k.PROC, k.PIDS = str(root / "sys"), str(root / "proc"), str(root / "run")
        v = FakeVirsh({"web": domain("web", 2)}, running=("web",))
        nodes = k.linux.read_topology(k.SYSFS)
        (vm, p), = k.build_plan(nodes, k.load_vms(v), spread=True)
        write(root / "run/web.pid", "77\n")
        for tid in (77, 78, 79):
            write(root / "proc/77/task/{}/status".format(tid),
                  "Cpus_allowed_list:\t{}\n".format(k.core.format_cpulist(p.cpus)))
        with redirect_stderr(io.StringIO()):
            self.assertTrue(k.apply_live(vm, p, v))
        self.assertFalse([c for c in v.calls if c[0] in ("vcpupin", "emulatorpin")])


class StateFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "s.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file_is_silent_first_run(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(st.load(self.path), {})
        self.assertEqual(err.getvalue(), "")

    def test_corrupt_file_is_reported(self):
        write(Path(self.path), "{tronqué")
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(st.load(self.path), {})
        self.assertIn("illisible", err.getvalue())

    def test_save_roundtrip_and_failure_leaves_no_temp(self):
        self.assertTrue(st.save(self.path, {"a": {"ema": 1.0}}))
        self.assertEqual(st.load(self.path), {"a": {"ema": 1.0}})
        with redirect_stderr(io.StringIO()), \
                unittest.mock.patch("os.replace", side_effect=OSError("disque plein")):
            self.assertFalse(st.save(self.path, {"a": {"ema": 2.0}}))
        self.assertEqual(sorted(os.listdir(self.tmp.name)), ["s.json"])

    def test_lock_is_exclusive_and_released(self):
        with st.locked(self.path):
            with open(self.path + ".lock") as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with open(self.path + ".lock") as other:
            fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)   # libéré
        with st.locked(None):
            pass

    def test_measure_does_not_sleep_when_nothing_runs(self):
        slept = []
        self.assertEqual(st.measure(lambda: {}, 10, sleep=slept.append), {})
        self.assertEqual(slept, [])
        reads = iter([{"a": 1.0}, {"a": 3.0}])
        clock = iter([0.0, 2.0])
        self.assertEqual(st.measure(lambda: next(reads), 2, sleep=slept.append,
                                    clock=lambda: next(clock)), {"a": 1.0})
        self.assertEqual(slept, [2])


class XlFailure(unittest.TestCase):
    def test_xl_failure_is_an_error_not_a_single_node(self):
        with self.assertRaises(xen.XlError):
            xen.read_topology(lambda cmd: None)
        m = load_script("xnp_xl", NUMA_DIR / "xcp-ng/xcpng-numa-place", {})
        tmp = tempfile.TemporaryDirectory()      # jamais le vrai /var/lib/numa-place
        self.addCleanup(tmp.cleanup)
        m.STATE = os.path.join(tmp.name, "state.json")
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(m.main(["apply"], run=lambda cmd: None), 1)
        self.assertIn("xl info", err.getvalue())


class PackagingVersion(unittest.TestCase):
    def test_no_tag_no_version_is_an_error(self):
        sys.path.insert(0, str(NUMA_DIR / "packaging"))
        import build_deb
        with unittest.mock.patch("subprocess.check_output", side_effect=OSError("git absent")):
            with self.assertRaises(SystemExit) as cm:
                build_deb.git_version()
        self.assertIn("--version", str(cm.exception.code))


if __name__ == "__main__":
    unittest.main()
