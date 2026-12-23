"""Tests de la version 0.7.0 (2026-12-23) : PNP_MEM_POLICY, « preferred » par défaut.

Cas réel : Dell R710 (pve1) le 2026-12-23 à 14 h 38. La VM 103 était liée (« bind ») au nœud 1, plein ;
le noyau a tué la VM 101 (NAS, 30 Go, nœud 0) avec 26 Go de swap et du cache libres
(oom-kill:constraint=CONSTRAINT_MEMORY_POLICY,nodemask=1).

    python3 -B -m unittest discover -s tests -v
"""
import io
import os
import sys
import unittest
import unittest.mock
from contextlib import redirect_stderr
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from test_memoire_sockets import HOST, pve1_2026_12_20  # noqa: E402
from test_pve import fake_qm  # noqa: E402
from test_r710 import r710_nodes  # noqa: E402
from test_robustesse import PveBase  # noqa: E402

import numa_core as core  # noqa: E402
import numa_linux as linux  # noqa: E402


class SettingTest(unittest.TestCase):
    def test_default_is_preferred(self):
        self.assertEqual(linux.mem_policy_setting({}), "preferred")

    def test_auto_and_case(self):
        self.assertEqual(linux.mem_policy_setting({"PNP_MEM_POLICY": " Auto "}), "auto")

    def test_invalid_value_warns_and_stays_safe(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(linux.mem_policy_setting({"PNP_MEM_POLICY": "bind"}), "preferred")
        self.assertIn("PNP_MEM_POLICY", err.getvalue())


class CoreTest(unittest.TestCase):
    def test_no_guest_is_ever_bound(self):
        for rebalance in (False, True):
            out = core.plan(r710_nodes(), pve1_2026_12_20(), reserved_mb=HOST, spread=True,
                            rebalance=rebalance, mem_policy="preferred")
            self.assertNotIn("bind", {p.policy for p in out.values()})

    def test_same_nodes_and_cpus_as_auto(self):
        args = (r710_nodes(), pve1_2026_12_20())
        auto = core.plan(*args, reserved_mb=HOST, spread=True)
        pref = core.plan(*args, reserved_mb=HOST, spread=True, mem_policy="preferred")
        self.assertIn("bind", {p.policy for p in auto.values()})   # sinon l'essai ne prouve rien
        self.assertEqual({k: (p.node_ids, p.cpus) for k, p in auto.items()},
                         {k: (p.node_ids, p.cpus) for k, p in pref.items()})


class PveTest(PveBase):
    def setUp(self):
        super().setUp()
        env = {k: v for k, v in os.environ.items() if k != "PNP_MEM_POLICY"}
        patch = unittest.mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def guests(self):
        self.host.vm(200, "cores: 2\nmemory: 2048\n")
        self.host.ct(201, "cores: 2\nmemory: 1024\n")

    def pairs(self):
        nodes = self.m.read_topology()
        return self.m.build_plan(nodes, self.m.load_guests())

    def test_vm_and_ct_configs_never_say_bind(self):
        self.guests()
        for g, p in self.pairs():
            self.assertEqual(p.policy, "preferred")
            if g.kind == "qemu":
                self.assertIn("policy=preferred", self.m.qemu_changes(p, g)["numa0"])
            else:
                self.assertNotIn("cpuset.mems", self.m.lxc_new_conf(p, g))

    def test_running_ct_is_released_from_its_old_strict_node(self):
        """Une liste vide est refusée par le noyau quand le conteneur tourne (ENOSPC, constaté sur
        pve1 le 2026-12-23) : on écrit donc tous les nœuds permis par le parent."""
        self.guests()
        parent = Path(self.m.SYSFS) / "fs/cgroup/lxc"
        cg = parent / "201"
        cg.mkdir(parents=True)
        (parent / "cpuset.mems.effective").write_text("0-1\n")
        (cg / "cpuset.cpus").write_text("0\n")
        (cg / "cpuset.mems").write_text("1\n")
        g, p = next((g, p) for g, p in self.pairs() if g.vmid == 201)
        self.assertTrue(self.m.apply_live(p, g, run=fake_qm))
        self.assertEqual((cg / "cpuset.mems").read_text().strip(), "0-1")
        # second passage : rien à réécrire
        self.assertIs(self.m._release_mems(str(cg)), False)

    def test_unrestricted_ct_is_left_alone(self):
        cg = Path(self.m.SYSFS) / "fs/cgroup/lxc/202"
        cg.mkdir(parents=True)
        (cg / "cpuset.mems").write_text("\n")
        self.assertIs(self.m._release_mems(str(cg)), False)
        self.assertEqual((cg / "cpuset.mems").read_text(), "\n")

    def test_unknown_parent_nodes_is_reported(self):
        cg = Path(self.m.SYSFS) / "fs/cgroup/lxc/203"
        cg.mkdir(parents=True)
        (cg / "cpuset.mems").write_text("1\n")
        with redirect_stderr(io.StringIO()):
            self.assertIsNone(self.m._release_mems(str(cg)))


if __name__ == "__main__":
    unittest.main()
