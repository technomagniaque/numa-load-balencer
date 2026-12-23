# Changelog — numa-load-balencer (`numa-place`)

## 0.7.0 (2026-12-23)

Cas réel du Dell R710 (`pve1`) le 2026-12-23 : la VM 103 était liée (`bind`) au nœud 1. Ce nœud
plein, le noyau a tué le plus gros processus de l'hôte, le NAS (VM 101, 30 Go sur le nœud 0), avec
26 Go de swap libres (`oom-kill:constraint=CONSTRAINT_MEMORY_POLICY,nodemask=1`).

- **`PNP_MEM_POLICY` (`preferred` par défaut, ou `auto`)** : mêmes nœuds et mêmes CPU qu'avant, mais
  la mémoire n'est plus jamais liée strictement. Un nœud plein déborde sur l'autre. `auto` rend
  l'ancien calcul (`bind` si la RAM tient) ; réglage dans `/etc/default/pve-numa-place`.
- Un conteneur LXC en marche qui avait un `cpuset.mems` strict est libéré à chaud (tous les
  nœuds du parent ; le noyau refuse une liste vide tant que le conteneur tourne).
  Une VM KVM garde sa politique jusqu'à son prochain démarrage (QEMU la fixe au lancement).
- Outils concernés : `pve-numa-place` et `kvm-numa-place`. Xen : inchangé.
- Tests : `tests/test_mem_policy.py`.

## 0.6.0 (2026-12-20)

Cas réel du Dell R710 (`pve1`) le 2026-12-20 : la VM 102 (8 vCPU, 2 sockets) avait 8 Go liés
(`bind`) sur le nœud 0, où la VM 101 (VFIO) occupait déjà 30 Go verrouillés : 106 Mo libres.

- **La mémoire d'un nœud n'est plus jamais promise deux fois** (`numa_core.py`, `pve-numa-place`) :
  - la RAM réellement résidente de chaque invité en marche (`/proc/PID/numa_maps`, cgroup des CT)
    compte avant toute décision, y compris la RAM d'un invité `preferred` qui a débordé ;
  - la RAM d'une VM VFIO (verrouillée, nouveau champ `Request.locked`) passe en premier, même
    si la VM est déjà en `preferred` (avant : elle passait après les invités en `bind`) ;
  - le délai anti-oscillation ne garde plus `bind` sur un nœud promis au-delà de sa RAM physique.
- **Un socket virtuel = un socket physique** (règle d'Étienne, 2026-12-20) : pour une VM KVM sur
  plusieurs nœuds, chaque thread de vCPU (`CPU n/KVM`) est épinglé sur les CPU de son nœud
  (`core.vcpu_cpu_map`, même découpage que les `numaN` de Proxmox) ; les autres threads QEMU gardent
  l'union. Le plan affiche la carte (`vCPU 0-3 -> cpus 0,2,8,10 ; 4-7 -> cpus 5,7,9,11`).
- Tests : `tests/test_memoire_sockets.py` (cas réel de `pve1`, invariant mémoire par nœud, VFIO,
  débordement, délai, carte des vCPU, épinglage par thread). Deux tests de `test_hysteresis.py`
  gardent le délai sous la RAM physique du nœud.
- Pas encore fait : épinglage par vCPU pour `kvm-numa-place` (`virsh vcpupin`) et Xen.

## 0.5.1 (2026-12-15)

- **Anti-oscillation `bind` ↔ `preferred`** (`numa_core.py`, `numa_state.py`, `numa_linux.py`,
  `pve-numa-place`, `kvm-numa-place`) :
  - Priorité de liaison mémoire stable pour les invités déjà en `bind` sur leur(s) nœud(s),
    évitant que des inversions mineures de charge CPU au repos (ex. `CT 100` vs `VM 103`) ne
    réécrivent les configurations en boucle.
  - Marge d'hystérésis réglable autour de `MEM_FIT` (défaut `512 Mio`, `PNP_MEM_HYSTERESIS_MB` /
    `--mem-hysteresis`).
  - Délai minimal par invité entre deux changements `bind` ↔ `preferred` (défaut `900 s` = 15 min,
    `PNP_POLICY_COOLDOWN_S` / `--policy-cooldown`, champ `policy_moved` dans l'état JSON).
  - Option `--version` ajoutée à `pve-numa-place` et `kvm-numa-place`.
  - Aucune écriture de configuration si la politique calculée est identique à l'actuelle.
  - Tests unitaires (`tests/test_hysteresis.py`) reproduisant le cas réel `pve1` (nœud 1 à ~300 Mio,
    `CT 100` + `VM 103` sur 20 passages : 0 écriture), ainsi que les vrais déséquilibres.

## 0.5.0 (2026-12-05)

- Placement sur nœuds à RAM asymétrique (CPU d'abord parmi les nœuds où la RAM tient en `bind`,
  contraintes les plus fortes placées en premier ; repli sur l'ancien score si la RAM déborde).
- Réservation par socket des cœurs d'IRQ réseau/stockage (`PNP_HOST_IRQ_CORES`, défaut `2`,
  `EnvironmentFile=-/etc/default/...`), détection des files par CPU gérées par le noyau.

## 0.4.1 (2026-12-01)

- Durcissement systemd (`TimeoutStartSec=5min`), verrou d'état exclusif (`flock`), purge des
  invités disparus, écriture atomique des configs LXC si modifiées, `taskset`/`numatune --live`
  uniquement si nécessaire.

## 0.4.0 (2026-11-23)

- Prise en charge Dell R710 (2 sockets × 6 cœurs, Intel 5520 IOH partagé) : seuils `MEM_FIT=0.98`,
  `OVERLOAD=0.80`, `PCI_EXTREME=5/6`, `PCI_RETURN=4/6`, isolation des cœurs VM KVM et IRQ VFIO/hôtes.

## 0.3.2 (2026-11-04)

- Règle du die PCIe limitée aux VM KVM (pas d'ancrage sur LXC), refus de deviner un die inconnu.

## 0.3.1 (2026-10-20)

- Comptage de toute la RAM d'une VM passthrough et maintien de ses vCPU sur le nœud de la carte.

## 0.3.0 (2026-10-19)

- Ajout de `kvm-numa-place` (KVM + libvirt) et des paquets `.deb` et `.rpm`.
