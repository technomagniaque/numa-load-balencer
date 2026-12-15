"""numa_state — mémoire d'un passage à l'autre, partagée par les trois outils.

Garde, pour chaque invité, sa consommation CPU lissée (moyenne exponentielle)
et la date de son dernier déplacement. Le lissage évite de réagir à un pic de
quelques secondes ; le délai évite qu'une VM fasse des allers-retours entre nœuds.
Les fonctions rendent de nouveaux dictionnaires (aucune mutation). Python 3.6.
"""
import contextlib
import fcntl
import json
import os
import sys
import tempfile
import time
from typing import Callable, Dict, Iterable, Iterator, Mapping, Optional, Sequence, Tuple

ALPHA = 0.5          # poids de la nouvelle mesure dans la moyenne lissée
COOLDOWN_S = 600     # une VM déplacée ne rebouge pas avant 10 minutes
POLICY_COOLDOWN_S = 900  # basculement bind <-> preferred bloqué 15 minutes par invité

State = Dict[str, Dict[str, object]]


def load(path: str) -> State:
    """État du passage précédent ; {} au premier passage (fichier absent).

    Un fichier illisible ou corrompu repart aussi de {} (moyennes et délais perdus,
    rien de dangereux), mais on le dit : ce n'est pas un premier passage."""
    try:
        with open(path) as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        print("état illisible ({}), on repart de zéro : {}".format(path, exc), file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        print("état illisible ({}), on repart de zéro : pas un objet JSON".format(path),
              file=sys.stderr)
        return {}
    return data


def save(path: str, state: Mapping[str, Mapping[str, float]]) -> bool:
    """Écriture atomique (fichier temporaire, fsync, renommage). Rend False en cas
    d'échec (journalisé) : l'appelant sort alors en erreur, car sans état les délais
    après déplacement sont perdus et une VM pourrait faire des allers-retours."""
    directory = os.path.dirname(path) or "."
    tmp = None
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".state-")
        with os.fdopen(fd, "w") as fh:
            json.dump(state, fh, indent=1, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())   # coupure (onduleur) : jamais un état vide après renommage
        os.replace(tmp, path)
        return True
    except OSError as exc:
        print("état non sauvegardé ({}) : {}".format(path, exc), file=sys.stderr)
        if tmp is not None and os.path.exists(tmp):
            os.unlink(tmp)   # notre fichier temporaire, sinon il s'accumulerait
        return False


@contextlib.contextmanager
def locked(path: Optional[str]) -> Iterator[None]:
    """Verrou exclusif (flock) sur « path.lock » pendant un « apply ».

    Le timer et un « apply » lancé à la main pourraient sinon tourner en même temps :
    deux calculs sur le même état, deux séries de qm set / virsh define, et le
    dernier à sauver efface les déplacements notés par l'autre. Le second attend
    la fin du premier (un passage dure ~ --sample secondes). path None : sans verrou."""
    if path is None:
        yield
        return
    lock_path = path + ".lock"
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    with open(lock_path, "a") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def smooth(state: Mapping[str, Mapping[str, float]], samples: Mapping[str, float],
           alpha: float = ALPHA) -> State:
    """Intègre une mesure (pCPU par invité) dans la moyenne lissée."""
    out = {k: dict(v) for k, v in state.items()}
    for key, value in samples.items():
        prev = out.get(key, {}).get("ema")
        ema = value if prev is None else alpha * value + (1 - alpha) * prev
        out[key] = dict(out.get(key, {}), ema=round(ema, 3))
    return out


def usage(state: Mapping[str, Mapping[str, float]], key: str) -> Optional[float]:
    return state.get(key, {}).get("ema")


def in_cooldown(state: Mapping[str, Mapping[str, float]], key: str, now: float,
                cooldown: float = COOLDOWN_S) -> bool:
    moved = state.get(key, {}).get("moved")
    return moved is not None and now - moved < cooldown


def in_policy_cooldown(state: Mapping[str, Mapping[str, object]], key: str, now: float,
                       cooldown: float = POLICY_COOLDOWN_S) -> bool:
    """Vrai si la politique mémoire (bind <-> preferred) de l'invité a changé récemment."""
    changed = state.get(key, {}).get("policy_moved")
    return changed is not None and now - float(changed) < cooldown


def record_policy_changes(state: Mapping[str, Mapping[str, object]],
                          keys: Iterable[str], now: float) -> State:
    """Note la date du dernier basculement bind <-> preferred pour chaque invité concerné."""
    out = {k: dict(v) for k, v in state.items()}
    for key in keys:
        out[key] = dict(out.get(key, {}), policy_moved=now)
    return out


def mark_moved(state: Mapping[str, Mapping[str, float]], keys: Iterable[str], now: float) -> State:
    out = {k: dict(v) for k, v in state.items()}
    for key in keys:
        out[key] = dict(out.get(key, {}), moved=now)
    return out


def home(state: Mapping[str, Mapping[str, object]], key: str, boot: str = "") -> Tuple[int, ...]:
    """Nœud(s) où se trouve la RAM d'une VM évacuée, () si inconnu.

    Ignoré si la VM a redémarré depuis (identifiant de démarrage différent : domid
    Xen, PID QEMU) : sa RAM a alors été réallouée là où elle tourne."""
    entry = state.get(key, {})
    nodes = entry.get("home")
    if not nodes or (boot and entry.get("boot") not in (None, "", boot)):
        return ()
    return tuple(int(n) for n in nodes)


def record_moves(state: Mapping[str, Mapping[str, object]],
                 moves: Mapping[str, Tuple[Sequence[int], Sequence[int]]],
                 boots: Mapping[str, str], now: float,
                 ram_moved: Iterable[str] = ()) -> State:
    """Note chaque déplacement (avant, après) : date, et nœud d'origine de la RAM.

    Le premier déplacement retient l'origine ; le retour sur l'origine l'efface.
    Il n'y a pas d'origine à retenir — et une ancienne est effacée — quand la RAM
    est déjà là où va l'invité : invité arrêté (boot vide : sa RAM sera allouée au
    démarrage sur ses nouveaux nœuds), ou RAM déplacée avec lui (« ram_moved » :
    migratepages, cpuset.mems d'un LXC, virsh numatune --live). La retenir
    provoquerait plus tard un « retour près de sa RAM » inutile, donc une migration."""
    moved_ram = set(ram_moved)
    out = {k: dict(v) for k, v in state.items()}
    for key, (before, after) in moves.items():
        entry = dict(out.get(key, {}), moved=now)
        entry.pop("policy_moved", None)   # nouveau nœud : repart sans délai de politique
        boot = boots.get(key, "")
        origin = home(state, key, boot)
        if not boot or key in moved_ram or (origin and tuple(sorted(after)) == origin):
            entry.pop("home", None)
            entry.pop("boot", None)
        elif not origin:
            entry.update(home=sorted(before), boot=boot)
        out[key] = entry
    return out


def cached(state: Mapping[str, Mapping[str, object]], key: str, now: float, max_age: float,
           compute: Callable[[], Dict[int, int]]) -> Tuple[Dict[int, int], State]:
    """Mémoire par nœud (Mo) gardée sous « key » dans l'état, recalculée après max_age s.

    Sert à la réserve du dom0 Xen et de l'hôte Proxmox. Rend (valeur, nouvel état)."""
    entry = state.get(key, {})
    if entry and now - float(entry.get("at", 0.0)) < max_age:
        return {int(k): int(v) for k, v in entry.items() if k != "at"}, {k: dict(v) for k, v in state.items()}
    value = compute()
    fresh = {str(k): float(v) for k, v in value.items()}
    fresh["at"] = now
    out = {k: dict(v) for k, v in state.items()}
    out[key] = fresh
    return value, out


def prune(state: Mapping[str, Mapping[str, object]], keys: Iterable[str]) -> State:
    """Oublie les invités qui n'existent plus (clés absentes de « keys »).

    Sans cela, le fichier d'état grossit à chaque invité créé puis détruit, et un
    identifiant réutilisé (VMID Proxmox, nom libvirt) hériterait de la charge, du
    délai et du nœud d'origine de la RAM de l'ancien invité. Les entrées internes
    (« __host__ », « __dom0__ ») sont gardées."""
    keep = set(keys)
    return {k: dict(v) for k, v in state.items() if k in keep or k.startswith("__")}


def measure(read_times: Callable[[], Dict[str, float]], seconds: float,
            sleep: Optional[Callable[[float], None]] = None,
            clock: Optional[Callable[[], float]] = None,
            keys: Iterable[str] = ()) -> Dict[str, float]:
    """pCPU consommés par invité : écart de temps CPU cumulé sur « seconds » secondes.

    read_times() rend {clé: secondes CPU cumulées} des invités en marche. Un invité
    présent aux deux lectures est mesuré. Les autres ne reçoivent jamais une valeur
    inventée :
      - démarré pendant la mesure (absent de la 1re lecture) : pas de mesure ;
      - compteur revenu en arrière (invité redémarré pendant la mesure) : pas de mesure ;
      - parmi « keys », absent de la 2e lecture (arrêté) : 0.0, c'est la vraie valeur.
    Sans mesure, l'appelant garde la moyenne lissée précédente. Aucun invité en
    marche à la 1re lecture : on n'attend pas (au démarrage de l'hôte, le service
    passe avant les invités et ne retarde plus leur démarrage de « seconds » secondes)."""
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    first, t0 = read_times(), clock()
    if not first:
        return {k: 0.0 for k in keys}
    sleep(seconds)
    second, t1 = read_times(), clock()
    elapsed = max(t1 - t0, 1e-6)
    out = {k: 0.0 for k in keys if k not in second}
    for k, now_s in second.items():
        if k in first and now_s >= first[k]:
            out[k] = round((now_s - first[k]) / elapsed, 3)
    return out
