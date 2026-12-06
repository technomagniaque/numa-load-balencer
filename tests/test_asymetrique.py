"""Nœuds NUMA de RAM inégale (barrettes réparties inégalement entre les sockets).

Cas réel : Dell R730, 2 × Xeon E5-2680 v3 (12 cœurs, sans SMT, numérotation
entrelacée), nœud 0 = 64 Go, nœud 1 = 16 Go. Règle visée : le CPU décide, la RAM
est une limite (l'invité doit tenir en bind) et ne départage qu'à charge égale ;
les invités qui ne tiennent que sur peu de nœuds sont placés en premier.

    python3 -m unittest tests.test_asymetrique -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import numa_core as core  # noqa: E402

HOST = {0: 1918, 1: 1040}   # RAM de l'hôte hors invités, mesurée sur le R730 (Mo)


def bisocket(mem0_mb, mem1_mb):
    """2 sockets × 12 cœurs sans SMT, cœurs pairs sur le nœud 0, impairs sur le nœud 1."""
    return [core.Node(0, tuple(range(0, 24, 2)), 12, mem0_mb, distances=(10, 21)),
            core.Node(1, tuple(range(1, 24, 2)), 12, mem1_mb, distances=(21, 10))]


def r730():
    return bisocket(64303, 16120)


def guest(key, vcpus, mem_mb, usage=0.2, elastic=False, current=(), auto=False):
    return core.Request(key, vcpus, mem_mb, (), tuple(current), auto, False,
                        elastic=elastic, usage=usage)


def r730_guests(usage=0.2):
    """Invités du R730 après réduction de la VM 101 à 14 Go sans ballooning."""
    return [guest("qemu:104", 8, 16384, usage, elastic=True),   # Win11, 16-32 Go
            guest("qemu:101", 8, 14336, usage),                 # Zabbix
            guest("lxc:100", 2, 8192, usage),
            guest("lxc:106", 2, 1024, usage)]


def nodes_of(placements):
    return {k: p.node_ids for k, p in placements.items()}


class R730Test(unittest.TestCase):
    def test_vm_qui_tient_sur_le_petit_noeud_y_va(self):
        out = core.plan(r730(), r730_guests(), rebalance=True, reserved_mb=HOST)
        self.assertEqual(nodes_of(out), {"qemu:104": (0,), "qemu:101": (1,),
                                         "lxc:100": (0,), "lxc:106": (0,)})
        self.assertEqual(out["qemu:101"].policy, "bind")

    def test_ordre_des_invites_sans_effet(self):
        a = core.plan(r730(), r730_guests(), rebalance=True, reserved_mb=HOST)
        b = core.plan(r730(), list(reversed(r730_guests())), rebalance=True, reserved_mb=HOST)
        self.assertEqual(nodes_of(a), nodes_of(b))

    def test_sans_mesure_cpu(self):
        out = core.plan(r730(), r730_guests(usage=None), rebalance=True, reserved_mb=HOST)
        self.assertEqual(out["qemu:101"].node_ids, (1,))
        self.assertEqual(out["qemu:104"].node_ids, (0,))

    def test_bind_jamais_au_dela_du_noeud(self):
        out = core.plan(r730(), r730_guests(), rebalance=True, reserved_mb=HOST)
        for nid, node in enumerate(r730()):
            mem = HOST[nid] + sum(r.mem_mb for r in r730_guests()
                                  if out[r.key].node_ids == (nid,))
            self.assertLessEqual(mem, node.mem_mb * core.MEM_FIT)


class FutursInvitesTest(unittest.TestCase):
    """Nouveaux invités qui arrivent après le placement (passage normal, sans --rebalance)."""

    def placed(self):
        return [guest("qemu:104", 8, 16384, elastic=True, current=(0,), auto=True),
                guest("qemu:101", 8, 14336, current=(1,), auto=True),
                guest("lxc:100", 2, 8192, current=(0,), auto=True),
                guest("lxc:106", 2, 1024, current=(0,), auto=True)]

    def test_existants_conserves(self):
        out = core.plan(r730(), self.placed(), reserved_mb=HOST)
        self.assertEqual(out["qemu:101"].node_ids, (1,))
        self.assertEqual(out["qemu:104"].node_ids, (0,))

    def test_future_vm_trop_grosse_pour_le_petit_noeud(self):
        out = core.plan(r730(), self.placed() + [guest("qemu:110", 4, 8192, usage=None)],
                        reserved_mb=HOST)
        self.assertEqual(out["qemu:110"].node_ids, (0,))
        self.assertEqual(out["qemu:110"].policy, "bind")

    def test_futur_lxc_leger_va_sur_les_coeurs_libres(self):
        out = core.plan(r730(), self.placed() + [guest("lxc:120", 2, 256, usage=None)],
                        reserved_mb=HOST)
        self.assertEqual(out["lxc:120"].node_ids, (1,))
        self.assertEqual(out["lxc:120"].policy, "bind")


class ChangementDeBarrettesTest(unittest.TestCase):
    """Les tailles des nœuds viennent de la topologie lue à chaque passage, jamais du code."""

    def test_ram_reequilibree_40_40(self):
        out = core.plan(bisocket(40960, 40960), r730_guests(), rebalance=True, reserved_mb=HOST)
        self.assertNotEqual(out["qemu:104"].node_ids, out["qemu:101"].node_ids)

    def test_ram_inversee_16_64(self):
        out = core.plan(bisocket(16120, 64303), r730_guests(), rebalance=True,
                        reserved_mb={0: 1040, 1: 1918})
        self.assertEqual(out["qemu:104"].node_ids, (1,))
        self.assertEqual(out["qemu:101"].node_ids, (0,))


if __name__ == "__main__":
    unittest.main()
