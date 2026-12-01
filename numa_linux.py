"""numa_linux — lecture de la topologie et de la mémoire d'un hôte Linux nu (sysfs, /proc),
partagée par pve-numa-place (Proxmox) et kvm-numa-place (KVM + libvirt).

Fonctionne sur x86 (EPYC, Xeon, Xeon Phi), ARM et POWER : les frères SMT viennent des
listes calculées par le noyau, pas d'hypothèses sur la numérotation. Compatible Python 3.6.
"""
import glob
import os
import re
import subprocess
import sys
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numa_core as core

Runner = Callable[[List[str]], Optional[str]]


def run_cmd(cmd: List[str]) -> Optional[str]:
    """Lance une commande ; rend sa sortie, ou None (erreur journalisée) si elle échoue."""
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True, check=False)
    except OSError as exc:
        print("échec {} : {}".format(" ".join(cmd), exc), file=sys.stderr)
        return None
    if res.returncode != 0:
        print("échec {} : {}".format(" ".join(cmd), res.stderr.strip()), file=sys.stderr)
        return None
    return res.stdout


def read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def siblings(cpus: Iterable[int], sysfs: str = "/sys") -> Dict[int, Tuple[int, ...]]:
    """Frères SMT de chaque CPU, tels que le noyau les calcule (x86, ARM, POWER, hybrides).

    core_cpus_list (noyaux récents) ou thread_siblings_list ; à défaut, regroupement
    par (paquet, core_id), qui n'est pas unique sur certains ARM."""
    out = {}      # type: Dict[int, Tuple[int, ...]]
    by_core = {}  # type: Dict[tuple, List[int]]
    for c in cpus:
        topo = "{}/devices/system/cpu/cpu{}/topology".format(sysfs, c)
        listed = read(topo + "/core_cpus_list") or read(topo + "/thread_siblings_list")
        if listed and listed.strip():
            out[c] = core.parse_cpulist(listed)
            continue
        key = ((read(topo + "/physical_package_id") or "").strip(),
               (read(topo + "/core_id") or str(c)).strip())
        by_core.setdefault(key, []).append(c)
    for group in by_core.values():
        for c in group:
            out[c] = tuple(group)
    return out


def read_topology(sysfs: str = "/sys") -> List[core.Node]:
    nodes = []
    paths = glob.glob(sysfs + "/devices/system/node/node[0-9]*")
    for d in sorted(paths, key=lambda p: int(p.rsplit("node", 1)[1])):
        nid = int(d.rsplit("node", 1)[1])
        cpus = core.parse_cpulist(read(d + "/cpulist") or "")
        m = re.search(r"MemTotal:\s+(\d+)\s*kB", read(d + "/meminfo") or "")
        if cpus and m:   # nœud sans CPU (MCDRAM, CXL…) : ignoré
            threads = core.group_siblings(cpus, siblings(cpus, sysfs))
            # matrice de distances : c est elle qui definit « 1 saut NUMA ». Absente
            # (ARM ancien, Xen sans cpu_topology), on retombera sur l adjacence des numeros.
            dist = tuple(int(x) for x in (read(d + "/distance") or "").split() if x.isdigit())
            nodes.append(core.Node(nid, cpus, len(threads), int(m.group(1)) // 1024,
                                   threads, dist))
    return nodes


def pci_node(addr: str, sysfs: str = "/sys") -> Optional[int]:
    """Nœud d'une carte PCI (ou d'une VF : le noyau renseigne aussi numa_node pour elles)."""
    raw = read("{}/bus/pci/devices/{}/numa_node".format(sysfs, addr))
    if raw is None or int(raw) < 0:
        return None
    return int(raw)


def shared_pci_ioh(sysfs: str = "/sys") -> bool:
    """Vrai si tous les périphériques PCIe passent par un seul IOH partagé entre sockets
    (ex. Intel 5520 / 5500 sur Dell R710 : un seul complexe racine d'E/S, tous les
    numa_node à -1). Faux dès qu'un périphérique a un nœud NUMA connu ou que plusieurs
    complexes racine portent des E/S (EPYC, Xeon bi-socket à PCIe intégré)."""
    pci_devs = glob.glob(sysfs + "/bus/pci/devices/*")
    if not pci_devs:
        return False
    for d in pci_devs:
        raw = read(d + "/numa_node")
        if raw is not None:
            try:
                if int(raw.strip()) >= 0:
                    return False
            except ValueError:
                pass
    io_roots = set()
    for rb in glob.glob(sysfs + "/devices/pci*"):
        for dev in glob.glob(rb + "/[0-9a-f][0-9a-f][0-9a-f][0-9a-f]:*"):
            cls = (read(dev + "/class") or "").strip().lower()
            # 0x0600xx = pont hôte (ex. bus uncore fe/ff des Xeon 5500/5600)
            if cls and not cls.startswith("0x0600"):
                io_roots.add(rb)
    return len(io_roots) == 1


def pci_driver(addr: str, sysfs: str = "/sys") -> Optional[str]:
    """Nom du pilote noyau lié à une carte PCI, ou None si aucun."""
    try:
        return os.path.basename(os.readlink("{}/bus/pci/devices/{}/driver".format(sysfs, addr)))
    except OSError:
        return None


def pci_irqs(addr: str, sysfs: str = "/sys") -> Tuple[int, ...]:
    """IRQ actives d'une carte PCI : MSI/MSI-X (msi_irqs/*), sinon IRQ classique (> 0)."""
    dev = "{}/bus/pci/devices/{}".format(sysfs, addr)
    msi_dir = dev + "/msi_irqs"
    if os.path.isdir(msi_dir):
        try:
            irqs = sorted(int(name) for name in os.listdir(msi_dir) if name.isdigit())
        except OSError:
            irqs = []
        if irqs:
            return tuple(irqs)
    raw = read(dev + "/irq")
    if raw is not None:
        try:
            irq = int(raw.strip())
            if irq > 0:
                return (irq,)
        except ValueError:
            pass
    return ()


def host_pci_devices(sysfs: str = "/sys", exclude: Iterable[str] = ()) -> List[str]:
    """Cartes PCI pilotées par l'hôte (hors vfio-pci et hors exclude) ayant au moins une IRQ."""
    skip = set(exclude)
    out = []  # type: List[str]
    for path in sorted(glob.glob(sysfs + "/bus/pci/devices/*")):
        addr = os.path.basename(path)
        if addr in skip:
            continue
        drv = pci_driver(addr, sysfs)
        if not drv or drv == "vfio-pci":
            continue
        if pci_irqs(addr, sysfs):
            out.append(addr)
    return out


def plan_pci_irqs(nodes: Sequence[core.Node],
                  pci_placements: Mapping[str, Tuple[int, ...]],
                  shared_ioh: bool,
                  sysfs: str = "/sys",
                  host_irq_cpus: Optional[Tuple[int, ...]] = None) -> Dict[int, Tuple[int, ...]]:
    """Calcule l'affinité cible (/proc/irq/<n>/smp_affinity_list) des IRQ PCIe.

    - Chaque carte en passthrough (pci_placements[addr] = CPU exacts de sa VM) voit
      ses IRQ VFIO dirigées vers les cœurs de SA VM (round-robin si multi-files MSI-X),
      même avec plusieurs VM passthrough réparties sur différents sockets ou cœurs.
    - Pour les cartes PCIe hôtes non-passthrough (qede, bnx2, ata_piix, ioatdma…) :
      * si `host_irq_cpus` est fourni (issu de core.isolate_vm_cores), toutes leurs
        IRQ vont EXCLUSIVEMENT sur ces cœurs dédiés (aucune VM KVM dessus) ;
        si `host_irq_cpus == ()`, aucun cœur libre hors VM n'existe : on n'envoie
        pas d'IRQ hôte sur un cœur de VM ;
      * si `host_irq_cpus is None` et `shared_ioh=True`, repli sur les sockets sans
        VM passthrough.
    """
    out = {}  # type: Dict[int, Tuple[int, ...]]

    # 1) IRQ VFIO : chaque carte passthrough vers les cœurs exacts de sa VM
    for addr, raw_cpus in sorted(pci_placements.items()):
        cpus = tuple(sorted(set(raw_cpus)))
        if not cpus:
            continue
        irqs = pci_irqs(addr, sysfs)
        for i, irq in enumerate(irqs):
            desired = (cpus[i % len(cpus)],) if len(irqs) > 1 else cpus
            if irq in out:
                out[irq] = tuple(sorted(set(out[irq]) | set(desired)))
            else:
                out[irq] = desired

    # 2) IRQ PCIe hôtes non-passthrough : strictement hors cœurs VM KVM
    target_host_cpus = ()  # type: Tuple[int, ...]
    if host_irq_cpus is not None:
        target_host_cpus = tuple(sorted(set(host_irq_cpus)))
    elif shared_ioh and pci_placements:
        pt_nodes = {nid for cpus in pci_placements.values()
                    for nid in core.nodes_of_cpus(cpus, nodes)}
        host_nodes = [n for n in nodes if n.id not in pt_nodes]
        if host_nodes:
            target_host_cpus = tuple(sorted(c for n in host_nodes for c in n.cpus))

    if target_host_cpus:
        for addr in host_pci_devices(sysfs, exclude=pci_placements.keys()):
            irqs = pci_irqs(addr, sysfs)
            for i, irq in enumerate(irqs):
                if irq in out:  # ne jamais écraser une IRQ VFIO
                    continue
                out[irq] = (target_host_cpus[i % len(target_host_cpus)],) if len(irqs) > 1 else target_host_cpus
    return out


def irqbalance_running(proc: str = "/proc") -> bool:
    """Vrai si un processus irqbalance tourne : il réécrirait en boucle les affinités d'IRQ
    posées ici (et nous les siennes). Lecture de /proc/<pid>/comm, sans dépendre de systemd."""
    for comm in glob.glob(proc + "/[0-9]*/comm"):
        if (read(comm) or "").strip() == "irqbalance":
            return True
    return False


def threads_pinned(pid: str, cpus: Sequence[int], proc: str = "/proc") -> bool:
    """Vrai si TOUS les threads du processus ont déjà exactement ces CPU permis.

    Lu dans /proc/PID/task/*/status (Cpus_allowed_list) : évite de relancer à chaque
    passage les commandes d'épinglage (taskset, virsh vcpupin…) sur une VM déjà en
    place. Un thread disparu entre-temps (status illisible) compte comme non épinglé."""
    tasks = glob.glob("{}/{}/task/*/status".format(proc, pid))
    if not tasks:
        return False
    wanted = tuple(sorted(set(cpus)))
    for status in tasks:
        m = re.search(r"Cpus_allowed_list:\s*(\S+)", read(status) or "")
        if not m or core.parse_cpulist(m.group(1)) != wanted:
            return False
    return True


def apply_pci_irqs(irq_plan: Mapping[int, Tuple[int, ...]],
                   proc: str = "/proc") -> Tuple[int, int]:
    """Applique l'affinité d'IRQ planifiée (idempotent).

    Rend (modifiées, ignorées_managées). Les IRQ gérées par le noyau (ex. files
    NVMe blk-mq qui renvoient EIO) sont ignorées proprement sans faire échouer l'appel.
    """
    changed = 0
    skipped = 0
    for irq, cpus in sorted(irq_plan.items()):
        path = "{}/irq/{}/smp_affinity_list".format(proc, irq)
        cur = read(path)
        if cur is None:
            continue
        wanted = tuple(sorted(set(cpus)))
        if cur.strip() and core.parse_cpulist(cur) == wanted:
            continue
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(core.format_cpulist(wanted) + "\n")
            changed += 1
        except OSError:
            skipped += 1
    return changed, skipped


def node_meminfo(nid: int, sysfs: str = "/sys") -> Dict[str, int]:
    text = read("{}/devices/system/node/node{}/meminfo".format(sysfs, nid)) or ""
    return {k: int(v) // 1024 for k, v in re.findall(r"Node \d+ (\w+):\s+(\d+) kB", text)}


def host_memory_mb(nodes: Iterable[core.Node], guest_memory: Iterable[Dict[int, int]],
                   sysfs: str = "/sys") -> Dict[int, int]:
    """RAM prise par l'hôte hors invités, par nœud (Mo).

    Mémoire utilisée du nœud, sans le cache de pages (récupérable), moins la RAM
    des invités en marche sur ce nœud (guest_memory : un {nœud: Mo} par invité).
    Reste : services, noyau, et surtout l'ARC de ZFS, que le placement doit laisser libre."""
    in_guests = {}  # type: Dict[int, int]
    for per_node in guest_memory:
        for nid, mb in per_node.items():
            in_guests[nid] = in_guests.get(nid, 0) + mb
    out = {}
    for n in nodes:
        info = node_meminfo(n.id, sysfs)
        if "MemFree" not in info:   # meminfo incomplet : ne rien réserver plutôt que tout
            out[n.id] = 0
            continue
        used = info["MemTotal"] - info["MemFree"] - info.get("FilePages", 0)
        out[n.id] = max(0, used - in_guests.get(n.id, 0))
    return out


def numa_maps_mb(pid: str, proc: str = "/proc") -> Dict[int, int]:
    """RAM d'un processus par nœud (Mo), d'après /proc/PID/numa_maps."""
    per_node = {}  # type: Dict[int, int]
    for line in (read("{}/{}/numa_maps".format(proc, pid)) or "").splitlines():
        m = re.search(r"kernelpagesize_kB=(\d+)", line)
        page_kb = int(m.group(1)) if m else 4
        for nid, pages in re.findall(r"\bN(\d+)=(\d+)", line):
            per_node[int(nid)] = per_node.get(int(nid), 0) + int(pages) * page_kb
    return {k: v // 1024 for k, v in per_node.items()}


def cgroup_numa_mb(numa_stat_path: str) -> Dict[int, int]:
    """RAM d'un cgroup v2 par nœud (Mo), d'après memory.numa_stat (anon + file)."""
    per_node = {}  # type: Dict[int, int]
    for line in (read(numa_stat_path) or "").splitlines():
        if line.split(" ", 1)[0] in ("anon", "file"):
            for nid, size in re.findall(r"N(\d+)=(\d+)", line):
                per_node[int(nid)] = per_node.get(int(nid), 0) + int(size)
    return {k: v // 2**20 for k, v in per_node.items()}
