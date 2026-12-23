# numa-load-balencer — placement et équilibrage NUMA des VM (Proxmox, XCP-ng, Xen + libvirt)

Développé et testé sur : EPYC 7551P (4 nœuds de 8 cœurs / 16 threads), P40 et Chelsio T6225-CR en passthrough.
Sur `xcp-ng-epyc` (XCP-ng 8.3, Xen 4.17, Python 3.6.8), le SMT est désactivé : 8 pCPU par nœud,
la P40 (`0000:61:00.0`) est sur le nœud 3. Sortie réelle de `xl info -n` : `tests/fixtures/`.

Place les vCPU **et** la mémoire de chaque VM/CT sur le(s) même(s) nœud(s) NUMA :

- invité avec passthrough (GPU, VF SR-IOV) → nœud de la carte ;
- invité sans passthrough → nœud le moins chargé **en CPU parmi ceux où sa RAM tient** (liaison
  stricte, `MEM_FIT`), la part de RAM ne départageant qu'à charge égale ; puis conservé. Les nœuds
  de RAM inégale (barrettes réparties inégalement, ex. 64 Go / 16 Go) sont ainsi tous utilisés :
  un invité qui tient sur le petit nœud y va quand ses cœurs sont libres. Les invités qui ne
  tiennent que sur peu de nœuds sont placés en premier. Si la RAM ne tient **nulle part**, elle
  redevient un critère à poids égal avec le CPU, pour viser le plus faible débordement ;
- invité plus grand qu'un nœud → plusieurs nœuds **contigus**, alignés (0-1, 2-3) ;
- **SMT : jamais deux threads d'un même cœur dans une VM** (par défaut). Chaque nœud est découpé en
  « voies » : la voie *j* réunit le *j*-ième thread de chaque cœur, et une VM reçoit une seule voie.
  Ses vCPU ne se disputent donc jamais un cœur, et les frères d'un cœur vont à des VM différentes.
  Marche en SMT1, SMT2, SMT4 (Xeon Phi), SMT8, et avec des cœurs hybrides (P/E, big.LITTLE : la voie 1
  ne contient que les cœurs qui ont un 2ᵉ thread). Une VM a au plus autant de vCPU que de cœurs dans
  sa fenêtre de nœuds ; au-delà, elle prend des nœuds contigus de plus. `--smt-share` revient au
  placement sur nœuds entiers (threads frères possibles dans une même VM) ;
- `--cores-only` : un nœud contient ses cœurs physiques (8), pas ses threads (16) ;
  une VM à 16 vCPU prend alors 2 nœuds contigus ;
- invités épinglés à la main, ou marqués `numa-manual` → non modifiés, mais comptés dans la charge.
- **cœurs verrouillés pour les IRQ réseau et stockage, socket par socket** (Proxmox et KVM) : à
  chaque passage, l'outil lit le nœud (`numa_node`) de chaque carte réseau (classe `0x02`) ou
  stockage (`0x01`) pilotée par l'hôte. Chaque socket qui en porte garde `PNP_HOST_IRQ_CORES`
  cœurs (2 par défaut) : aucune VM KVM n'y est épinglée, et les IRQ de chaque carte vont sur les
  cœurs réservés **de son socket**. Les conteneurs LXC gardent tout leur socket. Les files « une
  par CPU » posées par le noyau (NVMe, megaraid_sas, mpt3sas… : IRQ managées, chaque CPU seul dans
  l'affinité d'une file) sont reconnues et laissées telles quelles : elles refusent l'écriture, et
  la fin d'une E/S arrive déjà sur le cœur qui l'a lancée. Sur un IOH PCIe unique partagé (cartes
  à `numa_node = -1`, ex. Intel 5520 du R710), règle d'origine : cœurs pris sur le socket sans VM
  passthrough. Réglage : `PNP_HOST_IRQ_CORES=N` dans `/etc/default/pve-numa-place` (ou
  `/etc/default/kvm-numa-place`) ; `0` désactive le verrouillage.
- **équilibrage sur la charge réelle** : à chaque passage (toutes les 30 s), la consommation CPU
  de chaque invité est mesurée (`--sample 10` s) et lissée dans `/var/lib/numa-place/*-state.json`.
  Une VM « chaude » (≥ 50 % de ses vCPU et ≥ 2 pCPU) garde ses nœuds ; une petite VM dont les nœuds
  dépassent 80 % est **évacuée à chaud** vers les nœuds les moins chargés, si le gain dépasse 1 pCPU,
  puis ne rebouge pas pendant 10 min. `--sample 0` revient au calcul sur les vCPU nominaux.
- **jamais de liaison stricte par défaut** (0.7.0) : `PNP_MEM_POLICY=preferred`. Avec `bind`, un
  nœud plein fait tuer le plus gros processus de l'hôte, même si l'autre nœud et le swap sont
  libres. `PNP_MEM_POLICY=auto` (`/etc/default/pve-numa-place` ou `kvm-numa-place`) rend l'ancien
  calcul, décrit dans les points suivants.
- **hystérésis `bind` ↔ `preferred`** (mode `auto`) : lorsque plusieurs invités partagent un nœud près de la
  limite `MEM_FIT` (98 % de la RAM du nœud), les invités déjà en `bind` conservent leur priorité sur
  les invités en `preferred` indépendamment des micro-fluctuations CPU. Sur un même nœud, un
  changement `bind` → `preferred` n'a lieu que si la RAM engagée dépasse `min(MEM_FIT + 512 Mio,
  100 % du nœud)`, et un retour `preferred` → `bind` exige au moins `512 Mio` sous `MEM_FIT`, avec
  un délai minimal par invité de **15 min** (`900 s`) entre deux basculements. Aucune écriture de
  configuration n'est faite si la politique calculée est identique à l'actuelle.
  - Réglages persistants dans `/etc/default/pve-numa-place` (ou `/etc/default/kvm-numa-place`) :
    `PNP_MEM_HYSTERESIS_MB=512` (marge en Mio, `0` désactive la bande) et
    `PNP_POLICY_COOLDOWN_S=900` (délai minimal en secondes, `0` désactive le délai).
  - Surcharges ponctuelles en ligne de commande : `--mem-hysteresis MIO`, `--policy-cooldown S`,
    et `--version`.
- **un socket virtuel = un socket physique** (0.6.0, Proxmox) : une VM sur plusieurs nœuds voit
  autant de sockets NUMA, et chaque vCPU est épinglé sur les CPU du nœud hôte de son socket virtuel
  (threads `CPU n/KVM`), là où se trouve sa mémoire ; `affinity` (Proxmox) reste l'union pour les
  autres threads QEMU.
- **mémoire jamais promise deux fois** (0.6.0) : avant d'accorder `bind`, la RAM réellement
  résidente des invités et la RAM verrouillée des VM VFIO sont comptées ; un invité qui ne tient
  pas passe en `preferred`.
- **retour près de la RAM** : sous Xen, l'évacuation ne déplace que les vCPU ; la RAM reste sur le
  nœud d'origine (retenu dans le fichier d'état). Quand ce nœud redescend sous 60 % (seuil plus bas
  que les 80 % d'évacuation), la VM y revient. Si elle a redémarré entre-temps (domid ou PID
  différent), sa RAM a été réallouée et l'origine est oubliée.
- **ballooning** : seule la mémoire garantie compte (`memory-dynamic-min`, `<currentMemory>`,
  `balloon:`) ; une VM à ballooning n'est jamais liée strictement (`policy=preferred`).

| Fichier | Rôle | Python |
|---|---|---|
| `numa_core.py` | calcul du placement, commun à tous les outils | 3.6+ |
| `numa_linux.py` | hôte Linux nu : topologie sysfs, frères SMT, nœud des cartes PCI, RAM par nœud | 3.6+ |
| `numa_libvirt.py` | domaines libvirt : lecture (vCPU, ballooning, hostdev, VF) et écriture XML | 3.6+ |
| `numa_xen.py` | topologie et nœud des cartes PCI via `xl info -n` | 3.6+ |
| `numa_state.py` | consommation lissée et délai après déplacement (fichier d'état) | 3.6+ |
| `pve/pve-numa-place` | Proxmox VE 8/9 : KVM (`affinity`, `numaN hostnodes`) et LXC (`cpuset`) | 3.9+ |
| `xcp-ng/xcpng-numa-place` | XCP-ng 8.3 : `VCPUs-params:mask` + tag `numa-auto` | 3.6+ |
| `xen-libvirt/xen-numa-place` | Debian 13 dom0 + libvirt (libxl) : `<vcpu cpuset>` + `<metadata>` | 3.6+ |
| `kvm/kvm-numa-place` | KVM + libvirt (virt-manager, Cockpit) : `<vcpu cpuset>` + `<numatune>`, `virsh vcpupin` à chaud | 3.6+ |

## Matériel pris en charge

La topologie n'est jamais supposée : elle est lue sur l'hôte.

| Source | Ce qui est lu |
|---|---|
| Proxmox / Linux (sysfs) | nœuds `node*/cpulist`, RAM `node*/meminfo`, frères SMT `core_cpus_list` ou `thread_siblings_list` (repli : paquet + `core_id`) |
| Xen / XCP-ng (`xl info -n`) | CPU → (cœur, socket, nœud), RAM par nœud, nœud de chaque carte PCI |

Testé (tests unitaires) sur : EPYC Zen 1 (4 nœuds, SMT désactivé ou SMT2), Dell R710 2× Xeon Westmere
6 cœurs SMT2 (numérotation entrelacée des sockets), Dell R730 2× Xeon E5-2680 v3 12 cœurs sans SMT
avec RAM inégale (64 Go / 16 Go) et un complexe PCIe par socket (réseau + RAID sur l'un, NVMe sur l'autre), Xeon Phi SMT4 avec nœud MCDRAM sans CPU,
SMT8, cœurs hybrides, ARM sans SMT. Sous Xen sur ARM, la topologie NUMA n'est fournie que par les
versions récentes de Xen : sans `cpu_topology`, l'outil voit un seul nœud et ne fait rien.

## Paquets (.deb et RPM)

| Paquet | Pour | Contenu |
|---|---|---|
| `numa-place-common` (.deb) | Debian, Ubuntu, Proxmox | modules communs dans `/usr/lib/numa-place` |
| `pve-numa-place` (.deb) | Proxmox VE 8/9 | outil KVM + LXC, service + timer |
| `xen-numa-place` (.deb) | Debian 13 dom0 Xen + libvirt | outil Xen, `numa_xen.py`, service + timer |
| `kvm-numa-place` (.deb) | Debian/Ubuntu + KVM + libvirt (virt-manager) | outil KVM, service + timer |
| `kvm-numa-place-*.el9` / `.el10` (RPM) | Rocky / Alma / RHEL 9 et 10 + KVM + libvirt | tout en un, service + timer |
| `xcpng-numa-place-*.xcpng8.3` (RPM) | XCP-ng 8.3 | tout en un (charge gzip, lisible par rpm 4.11), service + timer |

Les timers sont installés **sans être activés** : relire `… plan`, puis
`systemctl enable --now kvm-numa-place.timer kvm-numa-place.service` (ou `pve-…`, `xen-…`, `xcpng-…`).

```bash
dnf install ./kvm-numa-place-*.el9.noarch.rpm        # Rocky 9 (el10 : Rocky 10)
yum install ./xcpng-numa-place-*.xcpng8.3.noarch.rpm # XCP-ng 8.3
```

```bash
apt install ./numa-place-common_*_all.deb ./pve-numa-place_*_all.deb
```

**Releases GitHub** : pousser un tag `numa-place-vX.Y.Z` lance `.github/workflows/numa-place-deb.yml`
(Debian 13 : tests, construction, `dpkg-deb`/`lintian`, essai d'installation) et publie la
Release `numa-place X.Y.Z` avec les trois `.deb` et `SHA256SUMS`.
Construction locale, sans dpkg. Même commit → mêmes `.deb` au bit près, quelle que soit la machine
(gzip écrit en blocs « stockés » : la sortie d'un vrai compresseur varie selon zlib / zlib-ng). Vérifier une Release :

```bash
python3 packaging/build_deb.py --out dist
```

Sans `--version`, la version vient du dernier tag `numa-place-v*` (`git describe`) ; hors d'un clone
avec ses tags (archive, clone superficiel), la construction s'arrête et demande `--version X.Y.Z`
plutôt que de produire des paquets numérotés `0.0.0`.

```bash
gh release download numa-place-vX.Y.Z -p SHA256SUMS -D dist && git checkout numa-place-vX.Y.Z && \
  SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) python3 packaging/build_deb.py --version X.Y.Z --out dist && \
  (cd dist && sha256sum -c SHA256SUMS)
```

## Installation (sur l'hôte, en root)

Copier le dépôt sur l'hôte, puis, selon la plateforme (`pve`, `xcp-ng` ou `xen-libvirt`) :

```bash
install -d /usr/local/lib/numa-place && install -m644 numa_core.py numa_state.py numa_linux.py numa_libvirt.py numa_xen.py /usr/local/lib/numa-place/
```

```bash
install -m755 pve/pve-numa-place /usr/local/lib/numa-place/ && ln -sf /usr/local/lib/numa-place/pve-numa-place /usr/local/sbin/
```

Toujours relire le plan avant d'appliquer :

```bash
pve-numa-place plan
```

```bash
pve-numa-place apply
```

Automatique (au démarrage, avant les invités, puis toutes les 30 s ; un passage dure ~ `--sample` s) :

```bash
cp pve/pve-numa-place.service pve/pve-numa-place.timer /etc/systemd/system/ && systemctl enable --now pve-numa-place.timer pve-numa-place.service
```

Même chose avec `xcpng-numa-place` (dossier `xcp-ng/`) ou `xen-numa-place` (dossier `xen-libvirt/`).

## Vérifier

```bash
pve-numa-place status
```

- Proxmox : CPU autorisés (`/proc/PID/status`) et RAM par nœud (`numa_maps`, `memory.numa_stat`).
- Xen / XCP-ng : affinité et RAM par nœud du domaine (`xl debug-keys u` + `xl dmesg`).

## À savoir

- La mémoire n'est placée qu'au **démarrage** de la VM. `--live` déplace les vCPU tout de suite,
  et la RAM des conteneurs LXC (cgroup v2) ; la RAM d'une VM avec passthrough est verrouillée par VFIO.
- Xen / XCP-ng : la mémoire suit l'affinité dure des vCPU (affinité de nœud déduite par Xen).
  Sur XCP-ng, si la politique NUMA de l'hôte est `best_effort`, vérifier avec `status` que la RAM
  est bien sur les nœuds du mask.
- Réserve mémoire : sous Xen, la RAM du dom0 par nœud (cache 1 h) ; sous Proxmox, la RAM de
  l'hôte hors invités (services, ARC ZFS) = utilisée − cache de pages − RAM des invités (cache 5 min).
- Proxmox : les changements en attente (`[PENDING]`, VM en marche) comptent comme placement actuel.
- Xen : le dom0 PV ne voit pas NUMA (`numa_node = -1`) ; le nœud des cartes vient de `xl info -n`.
  Une VF SR-IOV créée après le démarrage n'y figure pas : son nœud est celui de sa PF (lien sysfs `physfn`).
- Chelsio T6 : les VF sont sous les PF 0-3 (`41:00.0`…), pas sous la PF4 qui porte le réseau.
  Un pool libvirt `<forward mode='hostdev'><pf dev=…/>` ne les trouve donc pas : lister les VF
  par `<address type='pci' …/>` dans le pool (lu par `xen-numa-place`).
- Passthrough et SR-IOV (Xen 4.17 à 4.21) : invité HVM ou PV seulement, pas PVH ; dom0 PV obligatoire.
- Proxmox, IRQ PCIe (`--live`) : si **irqbalance** tourne, `pve-numa-place` n'écrit **aucune**
  affinité d'IRQ (les deux se réécriraient en boucle) et le signale dans le journal et dans `plan`.
  Pour qu'il gère les IRQ : `systemctl disable --now irqbalance`. Les IRQ gérées par le noyau
  (files NVMe blk-mq, écriture refusée par EIO) sont ignorées et comptées à part.

## Tests

```bash
python3 -m unittest discover -s tests -v
```
