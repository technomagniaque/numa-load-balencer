"""Cœurs IRQ verrouillés socket par socket, selon le nœud de chaque carte.

Cas réel : Dell R730, 2 × E5-2680 v3 (12 cœurs, sans SMT, entrelacés), deux complexes
PCIe (un par socket) : réseau tg3 + RAID megaraid_sas sur le nœud 0, NVMe sur le nœud 1.
Règles vérifiées :
  - chaque socket qui porte une carte réseau ou stockage pilotée par l'hôte, dont les
    IRQ sont déplaçables, garde HOST_IRQ_CORES cœurs pour elles (jamais de VM KVM) ;
  - les IRQ d'une carte vont sur les cœurs réservés DE SON socket ;
  - les files « une par cœur » gérées par le noyau (NVMe, megaraid) ne sont pas touchées ;
  - le nombre de cœurs réservés se règle (PNP_HOST_IRQ_CORES), sans rien coder en dur.

    python3 -m unittest tests.test_irq_par_socket -v
"""
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

NUMA_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(NUMA_DIR))
import numa_linux as linux  # noqa: E402

EVEN = tuple(range(0, 24, 2))
ODD = tuple(range(1, 24, 2))
ALL = tuple(range(24))


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def cpulist(cpus) -> str:
    return ",".join(str(c) for c in cpus)


def load_pve(env: dict):
    os.environ.update(env)
    loader = importlib.machinery.SourceFileLoader("pnp_r730", str(NUMA_DIR / "pve/pve-numa-place"))
    spec = importlib.util.spec_from_loader("pnp_r730", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pnp_r730"] = mod
    loader.exec_module(mod)
    return mod


class FakeR730Host:
    """sysfs/procfs du R730 : 2 nœuds de 12 cœurs, un complexe PCIe par socket."""

    def __init__(self, root: Path, mem0_kb=65846272, mem1_kb=16506880):
        self.root = root
        for n, cpus, dist, mem in ((0, EVEN, "10 21", mem0_kb), (1, ODD, "21 10", mem1_kb)):
            d = root / f"sys/devices/system/node/node{n}"
            write(d / "cpulist", cpulist(cpus) + "\n")
            write(d / "distance", dist + "\n")
            write(d / "meminfo", f"Node {n} MemTotal:       {mem} kB\n")
        for c in ALL:
            topo = root / f"sys/devices/system/cpu/cpu{c}/topology"
            write(topo / "core_cpus_list", f"{c}\n")
            write(topo / "physical_package_id", f"{c % 2}\n")
            write(topo / "core_id", f"{c // 2}\n")
        # un port racine par socket : deux complexes PCIe porteurs, pas d'IOH partagé
        self.device("pci0000:00", "0000:00:01.0", "0x060400", 0, "pcieport", (30,), msi=False)
        self.device("pci0000:80", "0000:80:01.0", "0x060400", 1, "pcieport", (31,), msi=False)
        self._next_irq = 100

    def device(self, root_bus, addr, cls, node, driver, irqs, msi=True, affs=None):
        write(self.root / f"sys/devices/{root_bus}/{addr}/class", cls + "\n")
        dev = self.root / f"sys/bus/pci/devices/{addr}"
        write(dev / "numa_node", f"{node}\n")
        write(dev / "class", cls + "\n")
        drv = self.root / f"sys/bus/pci/drivers/{driver}"
        drv.mkdir(parents=True, exist_ok=True)
        (dev / "driver").symlink_to(drv)
        if msi:
            for irq in irqs:
                write(dev / f"msi_irqs/{irq}", "msix\n")
        else:
            write(dev / "irq", f"{irqs[0]}\n")
        for i, irq in enumerate(irqs):
            aff = affs[i] if affs else (EVEN if node == 0 else ODD)
            write(self.root / f"proc/irq/{irq}/smp_affinity_list", cpulist(aff) + "\n")

    def nic(self, root_bus, addr, node, n_irqs=5):
        irqs = tuple(range(self._next_irq, self._next_irq + n_irqs))
        self._next_irq += n_irqs
        self.device(root_bus, addr, "0x020000", node, "tg3", irqs)
        return irqs

    def per_cpu_storage(self, root_bus, addr, node, driver, cls):
        """1 IRQ d'administration + 1 file par CPU, posées par le noyau (blk-mq)."""
        irqs = tuple(range(self._next_irq, self._next_irq + 1 + len(ALL)))
        self._next_irq += len(irqs)
        affs = [EVEN] + [(c,) for c in ODD + EVEN]
        self.device(root_bus, addr, cls, node, driver, irqs, affs=affs)
        return irqs

    def guest(self, kind, vmid, body):
        write(self.root / f"pve/{kind}/{vmid}.conf", body)

    def running(self, vmid, pid):
        write(self.root / f"run/qemu-server/{vmid}.pid", f"{pid}\n")
        (self.root / f"proc/{pid}").mkdir(parents=True, exist_ok=True)

    def aff(self, irq) -> str:
        return (self.root / f"proc/irq/{irq}/smp_affinity_list").read_text().strip()


def r730(root: Path):
    host = FakeR730Host(root)
    nic = host.nic("pci0000:00", "0000:01:00.0", 0)
    raid = host.per_cpu_storage("pci0000:00", "0000:03:00.0", 0, "megaraid_sas", "0x010400")
    nvme = host.per_cpu_storage("pci0000:80", "0000:83:00.0", 1, "nvme", "0x010802")
    host.guest("qemu-server", 104, "sockets: 1\ncores: 8\nmemory: 32768\nballoon: 16384\nnuma: 0\n")
    host.guest("qemu-server", 101, "sockets: 1\ncores: 8\nmemory: 14336\nballoon: 0\nnuma: 1\n")
    host.guest("lxc", 100, "cores: 2\nmemory: 8192\n")
    host.running(104, 2104)
    host.running(101, 2101)
    return host, nic, raid, nvme


def env(root: Path, **extra) -> dict:
    base = dict(PNP_SYSFS=str(root / "sys"), PNP_PROC=str(root / "proc"),
                PNP_PVE_DIR=str(root / "pve"), PNP_RUN_DIR=str(root / "run"),
                PNP_STATE=str(root / "state.json"), PNP_NODENAME="pve",
                PNP_HOST_IRQ_CORES="2")
    base.update(extra)
    return base


class DetectionTest(unittest.TestCase):
    def test_files_par_coeur_reconnues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host, nic, raid, nvme = r730(root)
            sysfs, proc = str(root / "sys"), str(root / "proc")
            self.assertTrue(linux.per_cpu_queues("0000:83:00.0", ALL, sysfs, proc))
            self.assertTrue(linux.per_cpu_queues("0000:03:00.0", ALL, sysfs, proc))
            self.assertFalse(linux.per_cpu_queues("0000:01:00.0", ALL, sysfs, proc))

    def test_sockets_a_verrouiller(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r730(root)
            got = linux.host_irq_nodes(ALL, str(root / "sys"), str(root / "proc"))
            # le NVMe (nœud 1) n'a que des files gérées par le noyau : rien à verrouiller
            self.assertEqual(got, {0: ("0000:01:00.0",)})
            self.assertFalse(linux.shared_pci_ioh(str(root / "sys")))


class PlanTest(unittest.TestCase):
    def setUp(self):
        saved = dict(os.environ)   # load_pve() modifie os.environ : ne rien laisser derrière
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))

    def plan(self, root, **extra):
        m = load_pve(env(root, **extra))
        nodes = m.read_topology()
        pairs = m.build_plan(nodes, m.load_guests(), spread=True)
        return m, nodes, pairs, {g.vmid: p for g, p in pairs}

    def test_coeurs_reseau_verrouilles_sur_le_socket_de_la_carte(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r730(root)
            m, nodes, pairs, by_id = self.plan(root)
            host_cpus = m.host_irq_cpus_for(nodes, pairs)
            self.assertEqual(host_cpus, (0, 2))
            self.assertEqual(by_id[104].node_ids, (0,))
            self.assertEqual(by_id[101].node_ids, (1,))
            for vmid in (101, 104):
                self.assertTrue(set(host_cpus).isdisjoint(by_id[vmid].cpus), vmid)
            self.assertEqual(len(by_id[104].cpus), 8)
            # les LXC gardent tout leur socket
            self.assertEqual(by_id[100].cpus, EVEN)

    def test_irq_reseau_sur_les_coeurs_reserves_stockage_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host, nic, raid, nvme = r730(root)
            m, nodes, pairs, _ = self.plan(root)
            changed, skipped = m.apply_pci_irqs(nodes, pairs)
            self.assertEqual([host.aff(i) for i in nic], ["0", "2", "0", "2", "0"])
            self.assertEqual(host.aff(raid[1]), "1")      # file par cœur : inchangée
            self.assertEqual(host.aff(nvme[5]), "9")
            self.assertEqual(host.aff(nvme[0]), cpulist(EVEN))
            self.assertEqual(skipped, 0)
            again = m.apply_pci_irqs(nodes, m.build_plan(nodes, m.load_guests(), spread=True))
            self.assertEqual(again, (0, 0))               # idempotent

    def test_carte_reseau_sur_chaque_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host, nic0, _, _ = r730(root)
            nic1 = host.nic("pci0000:80", "0000:82:00.0", 1)
            m, nodes, pairs, by_id = self.plan(root)
            self.assertEqual(m.host_irq_cpus_for(nodes, pairs), (0, 1, 2, 3))
            self.assertTrue({1, 3}.isdisjoint(by_id[101].cpus))
            m.apply_pci_irqs(nodes, pairs)
            self.assertEqual({host.aff(i) for i in nic0}, {"0", "2"})
            self.assertEqual({host.aff(i) for i in nic1}, {"1", "3"})

    def test_nombre_de_coeurs_reglable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r730(root)
            m, nodes, pairs, _ = self.plan(root, PNP_HOST_IRQ_CORES="1")
            self.assertEqual(m.host_irq_cpus_for(nodes, pairs), (0,))

    def test_zero_coeur_desactive_le_verrouillage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host, nic, _, _ = r730(root)
            m, nodes, pairs, by_id = self.plan(root, PNP_HOST_IRQ_CORES="0")
            self.assertFalse(m.host_irq_cpus_for(nodes, pairs))
            m.apply_pci_irqs(nodes, pairs)
            self.assertEqual(host.aff(nic[0]), cpulist(EVEN))   # rien d'écrit


if __name__ == "__main__":
    unittest.main()
