"""Tests de robustesse (campagne du 2026-11-30) : erreurs qui ne doivent plus être
masquées, processus ou fichiers qui disparaissent, état, mesures, application à chaud.

    python3 -B -m unittest discover -s tests -v
"""
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from test_kvm import FakeVirsh, domain, r710_sysfs  # noqa: E402
from test_pve import FakeHost, load_script, write  # noqa: E402
from test_xen import FakeXe  # noqa: E402

import numa_libvirt as lv  # noqa: E402

NUMA_DIR = HERE.parent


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


if __name__ == "__main__":
    unittest.main()
