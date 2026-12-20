"""Tests de la version 0.6.0 (2026-12-20) :

D1 — la mémoire d'un nœud n'est jamais promise deux fois : la RAM d'un invité VFIO
     (verrouillée) et la RAM réellement résidente comptent avant d'accorder « bind » ;
D2 — un socket virtuel = un socket physique : chaque vCPU d'une VM à plusieurs nœuds
     est épinglé sur les CPU du nœud hôte de son nœud NUMA virtuel.

Cas réel : Dell R710 (pve1) le 2026-12-20, NAS VFIO 30 Go sur le nœud 0, Zabbix 8 vCPU
en 2 sockets avec 8 Go liés (« bind ») sur ce même nœud 0 : 106 Mo libres.

    python3 -B -m unittest discover -s tests -v
"""
import io
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from test_r710 import r710_nodes, write  # noqa: E402
from test_robustesse import PveBase  # noqa: E402

import numa_core as core  # noqa: E402
import numa_linux as linux  # noqa: E402

Request, Placement = core.Request, core.Placement
HOST = {0: 316, 1: 919}   # réserve de l'hôte mesurée sur pve1 le 2026-12-20


def req(key, vcpus, mem, current, policy, resident=(), locked=False, **kw):
    return Request(key, vcpus, mem, (), tuple(current), True, False,
                   current_policy=policy, resident=tuple(resident), locked=locked, **kw)


def pve1_2026_12_20():
    return [
        req("qemu:101", 4, 30720, (0,), "preferred", ((0, 30514), (1, 185)), locked=True,
            passthrough=True, pci_shared=True),
        req("qemu:102", 8, 16384, (0, 1), "bind", ((0, 800), (1, 1987))),
        req("qemu:103", 4, 16384, (1,), "bind", ((1, 2482),)),
        req("lxc:100", 6, 16384, (1,), "preferred", ((1, 3000),)),
        req("lxc:106", 2, 1024, (1,), "bind", ((1, 200),)),
    ]


def committed(nodes, reqs, out):
    """RAM promise par nœud : réserve + RAM verrouillée (VFIO) + invités en bind."""
    used = {n.id: float(HOST.get(n.id, 0)) for n in nodes}
    for r in reqs:
        p = out[r.key]
        res = dict(r.resident)
        if r.locked:
            for nid, mb in res.items():
                used[nid] += mb
        elif p.policy == "bind":
            for n in p.nodes:
                used[n.id] += r.mem_mb / len(p.nodes)
    return used


class MemoireJamaisPromiseDeuxFois(unittest.TestCase):
    def test_zabbix_pas_lie_sur_le_noeud_du_nas(self):
        nodes, reqs = r710_nodes(), pve1_2026_12_20()
        out = core.plan(nodes, reqs, reserved_mb=HOST, spread=True)
        self.assertEqual(out["qemu:102"].node_ids, (0, 1))
        self.assertEqual(out["qemu:102"].policy, "preferred")

    def test_invariant_sur_chaque_noeud(self):
        nodes, reqs = r710_nodes(), pve1_2026_12_20()
        out = core.plan(nodes, reqs, reserved_mb=HOST, spread=True)
        for n in nodes:
            self.assertLessEqual(committed(nodes, reqs, out)[n.id], n.mem_mb * core.MEM_FIT,
                                 "nœud {} promis au-delà de MEM_FIT".format(n.id))

    def test_vfio_en_preferred_compte_quand_meme_en_premier(self):
        nodes = r710_nodes()
        reqs = [req("vfio", 4, 24000, (0,), "preferred", ((0, 24000),), locked=True,
                    passthrough=True, pci_shared=True),
                req("lie", 4, 12000, (0,), "bind")]
        out = core.plan(nodes, reqs, reserved_mb={0: 0, 1: 0}, spread=True)
        self.assertEqual(out["lie"].policy, "preferred")

    def test_memoire_residente_superieure_au_nominal(self):
        # un invité « preferred » de 4 Go a débordé : 20 Go résident sur le nœud 0
        nodes = r710_nodes()
        reqs = [req("deborde", 2, 4096, (1,), "preferred", ((0, 20000), (1, 2048))),
                req("lie", 2, 14000, (0,), "bind")]
        out = core.plan(nodes, reqs, reserved_mb={0: 0, 1: 0}, spread=True)
        self.assertEqual(out["lie"].policy, "preferred")

    def test_assez_de_place_reste_en_bind(self):
        nodes = r710_nodes()
        reqs = [req("vfio", 4, 8192, (0,), "preferred", ((0, 8192),), locked=True,
                    passthrough=True, pci_shared=True),
                req("lie", 2, 8192, (0,), "bind", ((0, 1000),))]
        out = core.plan(nodes, reqs, reserved_mb={0: 500, 1: 500}, spread=True)
        self.assertEqual(out["lie"].policy, "bind")

    def test_delai_ne_garde_pas_bind_au_dela_du_noeud(self):
        nodes = r710_nodes()
        reqs = [req("vfio", 4, 30000, (0,), "preferred", ((0, 30000),), locked=True,
                    passthrough=True, pci_shared=True),
                req("lie", 2, 8192, (0,), "bind", policy_cooldown=True)]
        out = core.plan(nodes, reqs, reserved_mb={0: 0, 1: 0}, spread=True)
        self.assertEqual(out["lie"].policy, "preferred")

    def test_delai_garde_bind_si_cela_tient(self):
        nodes = r710_nodes()
        reqs = [req("lie", 2, 8192, (0,), "bind", ((0, 8192),), policy_cooldown=True)]
        out = core.plan(nodes, reqs, reserved_mb={0: 0, 1: 0}, spread=True)
        self.assertEqual(out["lie"].policy, "bind")


class UnSocketVirtuelUnSocketPhysique(unittest.TestCase):
    def zabbix(self):
        n0, n1 = r710_nodes()
        return Placement("102", (n0, n1), "preferred", "test",
                         pinned_cpus=(0, 2, 5, 7, 8, 9, 10, 11))

    def test_carte_des_vcpu_de_zabbix(self):
        m = core.vcpu_cpu_map(self.zabbix(), 8)
        for v in range(4):
            self.assertEqual(m[v], (0, 2, 8, 10))
        for v in range(4, 8):
            self.assertEqual(m[v], (5, 7, 9, 11))

    def test_un_seul_noeud_pas_de_carte(self):
        n0, _ = r710_nodes()
        self.assertEqual(core.vcpu_cpu_map(Placement("x", (n0,), "bind", "t"), 4), {})

    def test_vcpu_impair_reparti_au_plus_pres(self):
        m = core.vcpu_cpu_map(self.zabbix(), 5)
        self.assertEqual(sorted(m), [0, 1, 2, 3, 4])
        self.assertEqual([m[v] for v in (0, 1, 2)], [(0, 2, 8, 10)] * 3)
        self.assertEqual([m[v] for v in (3, 4)], [(5, 7, 9, 11)] * 2)

    def test_meme_decoupage_que_les_noeuds_numa_de_proxmox(self):
        """vCPU du nœud virtuel i (split_guest) = vCPU épinglés sur le nœud hôte i."""
        case = PveBase("setUp")
        case.setUp()
        self.addCleanup(case.tearDown)
        p = self.zabbix()
        m = core.vcpu_cpu_map(p, 8)
        for i, (cpus, hosts, _) in enumerate(case.m.split_guest(8, 16384, p.node_ids)):
            first, _, last = cpus.partition("-")
            host_cpus = p.nodes[int(hosts)].cpus
            for v in range(int(first), int(last or first) + 1):
                self.assertTrue(set(m[v]) <= set(host_cpus))


class EpinglageParThread(PveBase):
    VM = ("sockets: 2\ncores: 4\nmemory: 16384\ntags: numa-auto\naffinity: 0,2,5,7-11\n"
          "numa: 1\nnuma0: cpus=0-3,hostnodes=0,memory=8192,policy=preferred\n"
          "numa1: cpus=4-7,hostnodes=1,memory=8192,policy=preferred\n")

    def setUp(self):
        super().setUp()
        self.host.vm(102, self.VM)
        write(self.root / "run/qemu-server/102.pid", "500\n")
        self.g = self.m.load_guest("qemu", str(self.root / "pve/qemu-server/102.conf"))
        n0, n1 = r710_nodes()
        self.p = Placement("102", (n0, n1), "preferred", "test",
                           pinned_cpus=(0, 2, 5, 7, 8, 9, 10, 11))

    def threads(self, allowed):
        """allowed(tid, comm) -> liste de CPU permise ; tid 500 = principal, 510+v = vCPU v."""
        tasks = [(500, "kvm"), (501, "worker")] + [(510 + v, "CPU {}/KVM".format(v)) for v in range(8)]
        for tid, comm in tasks:
            write(self.root / "proc/500/task/{}/comm".format(tid), comm + "\n")
            write(self.root / "proc/500/task/{}/status".format(tid),
                  "Cpus_allowed_list:\t{}\n".format(allowed(tid, comm)))

    def live(self):
        calls = []
        with redirect_stderr(io.StringIO()):
            ok = self.m.apply_live(self.p, self.g, run=lambda c: calls.append(c) or True, moved=False)
        return ok, calls

    def test_vcpu_epingles_chacun_sur_son_socket(self):
        self.threads(lambda tid, comm: "0,2,5,7-11")      # état laissé par Proxmox au démarrage
        ok, calls = self.live()
        self.assertTrue(ok)
        self.assertEqual(calls[0], ["taskset", "-a", "-cp", "0,2,5,7-11", "500"])
        per_thread = {c[-1]: c[-2] for c in calls[1:] if c[:2] == ["taskset", "-cp"]}
        for v in range(4):
            self.assertEqual(per_thread[str(510 + v)], "0,2,8,10")
        for v in range(4, 8):
            self.assertEqual(per_thread[str(510 + v)], "5,7,9,11")

    def test_deja_epingle_ne_relance_rien(self):
        def allowed(tid, comm):
            if comm.startswith("CPU "):
                return "0,2,8,10" if int(comm.split()[1].split("/")[0]) < 4 else "5,7,9,11"
            return "0,2,5,7-11"
        self.threads(allowed)
        self.assertEqual(self.live(), (True, []))

    def test_threads_pinned_avec_carte(self):
        self.threads(lambda tid, comm: "0,2,5,7-11")
        m = core.vcpu_cpu_map(self.p, 8)
        self.assertTrue(linux.threads_pinned("500", self.p.cpus, str(self.root / "proc")))
        self.assertFalse(linux.threads_pinned("500", self.p.cpus, str(self.root / "proc"), m))

    def test_vcpu_threads(self):
        self.threads(lambda tid, comm: "0-11")
        self.assertEqual(linux.vcpu_threads("500", str(self.root / "proc")),
                         {v: str(510 + v) for v in range(8)})


class RequeteProxmox(PveBase):
    def test_vfio_verrouille_et_memoire_residente(self):
        self.host.vm(101, "cores: 4\nmemory: 30720\ntags: numa-auto\nhostpci0: 0000:03:00.0\n")
        g = self.m.load_guest("qemu", str(self.root / "pve/qemu-server/101.conf"))
        r = self.m.to_request(g, self.m.read_topology(), resident={"101": {0: 30514, 1: 185}})
        self.assertTrue(r.locked)
        self.assertEqual(r.resident, ((0, 30514), (1, 185)))

    def test_sans_vfio_pas_verrouille(self):
        self.host.vm(103, "cores: 4\nmemory: 16384\n")
        g = self.m.load_guest("qemu", str(self.root / "pve/qemu-server/103.conf"))
        r = self.m.to_request(g, self.m.read_topology())
        self.assertFalse(r.locked)
        self.assertEqual(r.resident, ())


if __name__ == "__main__":
    unittest.main()
