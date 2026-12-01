"""numa_xen — lecture de la topologie NUMA d'un hôte Xen via xl, partagée par
xcpng-numa-place (XCP-ng) et xen-numa-place (Debian + libvirt).

Le dom0 est PV : Linux n'y voit pas la topologie NUMA (numa_node = -1 partout).
On la demande donc à l'hyperviseur, avec « xl info -n », qui donne aussi le nœud
de chaque périphérique PCI (section « device topology »). Compatible Python 3.6.
"""
import os
import re
from typing import Dict, List, Optional, Sequence, Tuple

import numa_core as core
import numa_linux as linux
import numa_state as st

Runner = linux.Runner
run_cmd = linux.run_cmd   # commun à tous les outils (numa_linux)


def _sections(text: str) -> Dict[str, List[str]]:
    """Découpe « xl info -n » en sections (cpu_topology, device topology, numa_info)."""
    out = {}  # type: Dict[str, List[str]]
    current = None
    for line in text.splitlines():
        m = re.match(r"^(\w[\w ]*?)\s+:\s*(.*)$", line)
        if m:
            current = m.group(1).strip()
            out.setdefault(current, [])
        elif current is not None:
            out[current].append(line)
    return out


def parse_xl_info(text: str) -> Tuple[List[core.Node], Dict[str, int]]:
    """Rend (nœuds, {adresse PCI: nœud}) depuis la sortie de « xl info -n »."""
    sec = _sections(text)
    cpus_of = {}   # type: Dict[int, List[int]]
    cores_of = {}  # type: Dict[Tuple[int, int, int], List[int]]  (nœud, socket, cœur) -> threads
    for line in sec.get("cpu_topology", []):
        m = re.match(r"^\s*(\d+):\s+(\d+)\s+(\d+)\s+(\d+)\s*$", line)
        if m:
            cpu, core_id, socket, node = (int(x) for x in m.groups())
            cpus_of.setdefault(node, []).append(cpu)
            cores_of.setdefault((node, socket, core_id), []).append(cpu)
    mem_of = {}  # type: Dict[int, int]
    for line in sec.get("numa_info", []):
        m = re.match(r"^\s*(\d+):\s+(\d+)\s+(\d+)", line)
        if m:
            mem_of[int(m.group(1))] = int(m.group(2))  # memsize, en Mo
    nodes = []
    for n in sorted(cpus_of):
        if n not in mem_of:
            continue  # nœud sans RAM connue (ex. Xeon Phi : MCDRAM sans CPU, et l'inverse)
        threads = tuple(sorted(tuple(sorted(cpus)) for (nid, _, _), cpus in cores_of.items() if nid == n))
        nodes.append(core.Node(n, tuple(sorted(cpus_of[n])), len(threads), mem_of[n], threads))
    pci = {}  # type: Dict[str, int]
    for line in sec.get("device topology", []):
        m = re.match(r"^\s*([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7])\s+(\d+)\s*$", line, re.I)
        if m:
            pci[m.group(1).lower()] = int(m.group(2))
    return nodes, pci


def pci_node(addr: str, pci_nodes: Dict[str, int], sysfs: str = "/sys") -> Optional[int]:
    """Nœud d'une carte ; pour une VF SR-IOV absente de la topologie Xen
    (créée après le démarrage), celui de sa PF via le lien sysfs « physfn »."""
    if addr in pci_nodes:
        return pci_nodes[addr]
    physfn = os.path.join(sysfs, "bus/pci/devices", addr, "physfn")
    if os.path.exists(physfn):
        return pci_nodes.get(os.path.basename(os.path.realpath(physfn)))
    return None


class XlError(RuntimeError):
    """« xl » a échoué : sans topologie, on ne peut rien placer."""


def read_topology(run: Runner = run_cmd) -> Tuple[List[core.Node], Dict[str, int]]:
    """Topologie et nœud des cartes. Un échec de « xl info -n » lève XlError : le
    confondre avec « un seul nœud » ferait sortir l'outil en succès sans rien faire."""
    text = run(["xl", "info", "-n"])
    if not text:
        raise XlError("« xl info -n » a échoué : topologie NUMA inconnue")
    return parse_xl_info(text)


def parse_domain_memory(dmesg: str) -> Dict[int, Dict[int, int]]:
    """Mémoire par nœud de chaque domaine (Mo), depuis le dernier dump « xl debug-keys u »."""
    start = dmesg.rfind("Memory location of each domain")
    if start < 0:
        return {}
    out = {}  # type: Dict[int, Dict[int, int]]
    dom = None
    for line in dmesg[start:].splitlines():
        m = re.search(r"(?:Domain |\bd)(\d+) \(total: \d+\)", line)
        if m:
            dom = int(m.group(1))
            out[dom] = {}
            continue
        m = re.search(r"Node (\d+): (\d+)", line)
        if m and dom is not None:
            out[dom][int(m.group(1))] = int(m.group(2)) * 4 // 1024  # pages de 4 Kio
    return out


def domain_memory(run: Runner = run_cmd) -> Dict[int, Dict[int, int]]:
    """Mémoire par nœud de chaque domaine. Un échec de xl lève XlError : rendre {}
    ferait croire que le dom0 n'occupe aucune RAM (et ce {} restait en cache 1 h)."""
    if run(["xl", "debug-keys", "u"]) is None:
        raise XlError("« xl debug-keys u » a échoué : mémoire des domaines inconnue")
    text = run(["xl", "dmesg"])
    if text is None:
        raise XlError("« xl dmesg » a échoué : mémoire des domaines inconnue")
    return parse_domain_memory(text)


def domain_cpu_times(run: Runner = run_cmd, by_name: bool = False) -> Dict[str, float]:
    """Temps CPU cumulé (s) de chaque domaine, par domid (ou par nom), depuis « xl list ».

    Un échec de « xl list » lève XlError : toutes les VM sembleraient sinon arrêtées
    (0 pCPU), et la charge réelle serait remplacée par une valeur inventée."""
    text = run(["xl", "list"])
    if text is None:
        raise XlError("« xl list » a échoué : charge CPU des domaines inconnue")
    out = {}  # type: Dict[str, float]
    for line in text.splitlines()[1:]:
        parts = line.rsplit(None, 5)  # le nom peut contenir des espaces
        if len(parts) == 6 and parts[1].isdigit():
            try:
                out[parts[0] if by_name else parts[1]] = float(parts[5])
            except ValueError:
                continue
    return out


def dom0_memory(run: Runner = run_cmd) -> Dict[int, int]:
    """Mémoire du dom0 par nœud (Mo), à réserver dans le calcul du placement.

    Le dom0 absent du rapport (journal de Xen tronqué, format inattendu) est une
    erreur, pas une réserve nulle : le passage suivant réessaie, rien n'est mis en cache."""
    per_domain = domain_memory(run)
    if 0 not in per_domain:
        raise XlError("mémoire du dom0 absente de « xl dmesg » après « xl debug-keys u »")
    return {n: mb for n, mb in per_domain[0].items() if mb}


DOM0_KEY = "__dom0__"   # entrée du fichier d'état réservée à la mémoire du dom0
DOM0_MAX_AGE = 3600.0   # relue au plus une fois par heure


def dom0_memory_cached(run: Runner, state: Dict[str, Dict[str, float]], now: float,
                       max_age: float = DOM0_MAX_AGE
                       ) -> Tuple[Dict[int, int], Dict[str, Dict[str, float]]]:
    """Mémoire du dom0 par nœud, gardée en cache dans l'état.

    « xl debug-keys u » écrit un rapport dans le journal de Xen (xl dmesg) ; le
    relancer toutes les 30 s noierait ce journal, alors que la RAM du dom0
    (dom0_mem fixe) ne bouge pas. Rend (mémoire, nouvel état)."""
    return st.cached(state, DOM0_KEY, now, max_age, lambda: dom0_memory(run))


def pin_live(domain: str, cpus: Sequence[int], run: Runner = run_cmd) -> bool:
    """Épingle à chaud tous les vCPU d'un domaine (affinité dure)."""
    return run(["xl", "vcpu-pin", domain, "all", core.format_cpulist(cpus)]) is not None


def format_memory(per_node: Dict[int, int]) -> str:
    return " ".join("N{}={}M".format(k, v) for k, v in sorted(per_node.items()) if v) or "?"
