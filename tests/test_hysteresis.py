"""Tests d'hystérésis et de délai anti-oscillation (bind <-> preferred) de numa-place.

Reproduit notamment le cas réel observé sur pve1 (R710 : nœud 1 à ~300 Mo de
réserve hôte / près du seuil MEM_FIT, CT 100 + VM 103 dont la consommation CPU
légère oscille) sur 20 passages simulés : 0 réécriture de configuration attendue,
tout en corrigeant un vrai déséquilibre.

    python3 -B -m unittest tests.test_hysteresis -v
"""
import io
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
NUMA_DIR = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(NUMA_DIR))

import numa_core as core  # noqa: E402
import numa_linux as linux  # noqa: E402
import numa_state as st  # noqa: E402
from test_pve import fake_qm, write  # noqa: E402
from test_r710 import FakeR710Host, load_pve, r710_nodes  # noqa: E402

# Ces essais vérifient le calcul « bind si ça tient » (PNP_MEM_POLICY=auto) ; le défaut
# « preferred » (0.7.0) est vérifié par test_mem_policy.py.
_AUTO_POLICY = unittest.mock.patch.dict("os.environ", {"PNP_MEM_POLICY": "auto"})


def setUpModule():
    _AUTO_POLICY.start()


def tearDownModule():
    _AUTO_POLICY.stop()


def pve1_nodes():
    """Topologie réelle mesurée sur pve1 (32179 Mo / 32133 Mo, 2x6 cœurs sans SMT)."""
    return [
        core.Node(0, (0, 2, 4, 6, 8, 10), 6, 32179, tuple((c,) for c in (0, 2, 4, 6, 8, 10)), (10, 20)),
        core.Node(1, (1, 3, 5, 7, 9, 11), 6, 32133, tuple((c,) for c in (1, 3, 5, 7, 9, 11)), (20, 10)),
    ]


def _req(key, vcpus, mem_mb, current=(1,), policy="bind", usage=0.04,
         elastic=False, passthrough=False, pci_shared=False, policy_cooldown=False):
    return core.Request(
        key, vcpus, mem_mb, (), tuple(current), True, False,
        elastic=elastic, usage=usage, passthrough=passthrough, pci_shared=pci_shared,
        current_policy=policy, policy_cooldown=policy_cooldown,
    )


class HysteresisCoreTest(unittest.TestCase):
    def test_constantes_et_version(self):
        self.assertEqual(core.VERSION, "0.7.0")
        self.assertEqual(core.MEM_HYSTERESIS_MB, 512)
        self.assertEqual(st.POLICY_COOLDOWN_S, 900)

    def test_pve1_ct100_vm103_zero_changement_sur_20_passages(self):
        """Cas réel pve1 : CT 100 (bind) et VM 103 (preferred) s'inversent en CPU au repos,
        avec N1 ~ 300 Mo hôte : 0 changement de politique sur 20 passages."""
        nodes = pve1_nodes()
        for i in range(20):
            # Alternance CPU réaliste : tantôt CT 100 > VM 103, tantôt VM 103 > CT 100,
            # et CT 106 qui passe aussi au-dessus/en-dessous de CT 100 / VM 103.
            u100 = 0.02 + 0.06 * ((i % 3) == 0)
            u103 = 0.02 + 0.07 * ((i % 2) == 1)
            u106 = 0.03 + 0.05 * ((i % 4) == 2)
            host_n1 = 240 + (i % 5) * 25  # 240..340 Mo (~300 Mo)
            reqs = [
                _req("101", 4, 30720, current=(0,), policy="preferred", usage=0.08,
                     passthrough=True, pci_shared=True),
                _req("102", 4, 12288, current=(1,), policy="bind", usage=0.49),
                _req("100", 6, 16384, current=(1,), policy="bind", usage=u100),
                _req("106", 2, 1024, current=(1,), policy="bind", usage=u106),
                _req("103", 4, 16384, current=(1,), policy="preferred", usage=u103),
            ]
            out = core.plan(nodes, reqs, reserved_mb={0: 1017, 1: host_n1})
            self.assertEqual(out["102"].policy, "bind", f"passage {i}")
            self.assertEqual(out["100"].policy, "bind", f"passage {i}")
            self.assertEqual(out["106"].policy, "bind", f"passage {i}")
            self.assertEqual(out["103"].policy, "preferred", f"passage {i}")

    def test_noeud1_300_mo_libres_fluctuation_frontiere_zero_changement(self):
        """Nœud 1 à ~300 Mo libres autour de MEM_FIT : +/- 200 Mo sur 20 passages -> 0 bascule."""
        nodes = pve1_nodes()
        limit_n1 = 32133 * core.MEM_FIT  # 31490.34 Mo
        # 12288 + 16384 + 2518 = 31190 Mo -> exactement ~300 Mo sous MEM_FIT quand host=0,
        # et oscillation autour du seuil quand host varie de 100 à 500 Mo.
        for initial_pol in ("bind", "preferred"):
            for i in range(20):
                host_n1 = 100 + (i % 5) * 100  # total 31290..31690 Mo (traverse 31490.34)
                self.assertLess(abs((31190 + host_n1) - limit_n1), core.MEM_HYSTERESIS_MB)
                reqs = [
                    _req("102", 4, 12288, current=(1,), policy="bind", usage=0.4),
                    _req("100", 6, 16384, current=(1,), policy="bind", usage=0.05),
                    _req("103", 4, 2518, current=(1,), policy=initial_pol, usage=0.03),
                ]
                out = core.plan(nodes, reqs, reserved_mb={0: 1000, 1: host_n1})
                self.assertEqual(
                    out["103"].policy, initial_pol,
                    f"initial={initial_pol}, passage={i}, host_n1={host_n1}",
                )

    def test_vrai_desequilibre_corrige_dans_les_deux_sens(self):
        nodes = pve1_nodes()
        # 1) Libération franche (> 512 Mo sous MEM_FIT) : preferred -> bind
        reqs_free = [
            _req("102", 4, 12288, current=(1,), policy="bind", usage=0.4),
            _req("103", 4, 16384, current=(1,), policy="preferred", usage=0.03),
        ]
        # 12288 + 16384 + 300 = 28972 <= 31490.34 - 512 = 30978.34
        out_free = core.plan(nodes, reqs_free, reserved_mb={0: 1000, 1: 300})
        self.assertEqual(out_free["103"].policy, "bind")

        # 2) Dépassement franc (> 512 Mo au-dessus de MEM_FIT) : bind -> preferred
        reqs_over = [
            _req("102", 4, 12288, current=(1,), policy="bind", usage=0.4),
            _req("100", 6, 16384, current=(1,), policy="bind", usage=0.05),
            _req("103", 4, 2000, current=(1,), policy="bind", usage=0.03),
        ]
        # 30672 + 1400 = 32072 > min(31490.34 + 512, 32133) = 32002.34 -> preferred
        out_over = core.plan(nodes, reqs_over, reserved_mb={0: 1000, 1: 1400})
        self.assertEqual(out_over["103"].policy, "preferred")

        # 3) Surcharge CPU réelle : l'évacuation vers un autre nœud fonctionne toujours
        reqs_cpu = [
            _req("102", 4, 12288, current=(1,), policy="bind", usage=3.8),
            _req("106", 2, 1024, current=(1,), policy="bind", usage=1.2),
        ]
        out_cpu = core.plan(nodes, reqs_cpu, reserved_mb={0: 1000, 1: 300})
        self.assertEqual(out_cpu["106"].node_ids, (0,))

    def test_delai_cooldown_bloque_retour_pendant_15_min(self):
        nodes = pve1_nodes()
        reqs_cool = [
            _req("102", 4, 12288, current=(1,), policy="bind", usage=0.4),
            _req("103", 4, 16384, current=(1,), policy="preferred", usage=0.03,
                 policy_cooldown=True),
        ]
        out_cool = core.plan(nodes, reqs_cool, reserved_mb={0: 1000, 1: 300})
        self.assertEqual(out_cool["103"].policy, "preferred")

        reqs_done = [
            _req("102", 4, 12288, current=(1,), policy="bind", usage=0.4),
            _req("103", 4, 16384, current=(1,), policy="preferred", usage=0.03,
                 policy_cooldown=False),
        ]
        out_done = core.plan(nodes, reqs_done, reserved_mb={0: 1000, 1: 300})
        self.assertEqual(out_done["103"].policy, "bind")

    def test_hysteresis_zero_revient_au_seuil_strict(self):
        nodes = pve1_nodes()
        # 12288 + 18900 + 302 = 31490.0 <= 31490.34 (marge 0.34 Mo < 512)
        reqs = [
            _req("102", 4, 12288, current=(1,), policy="bind", usage=0.4),
            _req("103", 4, 18900, current=(1,), policy="preferred", usage=0.03),
        ]
        out_h = core.plan(nodes, reqs, reserved_mb={0: 1000, 1: 302}, mem_hysteresis_mb=512)
        self.assertEqual(out_h["103"].policy, "preferred")
        out_0 = core.plan(nodes, reqs, reserved_mb={0: 1000, 1: 302}, mem_hysteresis_mb=0)
        self.assertEqual(out_0["103"].policy, "bind")

    def test_ballooning_reste_toujours_preferred(self):
        nodes = pve1_nodes()
        reqs = [_req("103", 4, 4096, current=(1,), policy="bind", usage=0.03, elastic=True)]
        out = core.plan(nodes, reqs, reserved_mb={0: 1000, 1: 300})
        self.assertEqual(out["103"].policy, "preferred")

    def test_r730_asymetrique_reste_stable_pres_du_seuil(self):
        """Vérifie le cas R730 (64 Go / 16 Go) : aucune régression et stabilité à 300 Mo près."""
        r730 = [
            core.Node(0, tuple(range(0, 24, 2)), 12, 64303, distances=(10, 21)),
            core.Node(1, tuple(range(1, 24, 2)), 12, 16120, distances=(21, 10)),
        ]
        # Nœud 1 : 12288 + 3200 + 200 = 15688 (marge ~110 Mo sous 15797.6, oscille +/- 150 Mo)
        for i in range(20):
            host_n1 = 100 + (i % 4) * 100  # 100..400 Mo
            reqs = [
                _req("104", 8, 16384, current=(0,), policy="preferred", usage=0.2, elastic=True),
                _req("101", 8, 12288, current=(1,), policy="bind", usage=0.4),
                _req("107", 2, 3200, current=(1,), policy="bind", usage=0.05),
            ]
            out = core.plan(r730, reqs, reserved_mb={0: 1918, 1: host_n1})
            self.assertEqual(out["101"].policy, "bind", f"passage {i}")
            self.assertEqual(out["107"].policy, "bind", f"passage {i}")
            self.assertEqual(out["104"].policy, "preferred", f"passage {i}")


class HysteresisStateAndEnvTest(unittest.TestCase):
    def test_policy_cooldown_et_record_moves(self):
        s = st.record_policy_changes({}, ["103"], now=1000.0)
        self.assertTrue(st.in_policy_cooldown(s, "103", now=1000.0 + 899.0))
        self.assertFalse(st.in_policy_cooldown(s, "103", now=1000.0 + 900.0))
        # Un changement de nœud efface le délai de politique de l'ancien nœud
        s2 = st.record_moves(s, {"103": ((1,), (0,))}, {"103": "42"}, now=1100.0)
        self.assertFalse(st.in_policy_cooldown(s2, "103", now=1105.0))

    def test_reglages_environnement_valides_et_invalides(self):
        self.assertEqual(linux.mem_hysteresis_setting({}), 512)
        self.assertEqual(linux.policy_cooldown_setting({}), 900)
        self.assertEqual(linux.mem_hysteresis_setting({"PNP_MEM_HYSTERESIS_MB": "256"}), 256)
        self.assertEqual(linux.policy_cooldown_setting({"PNP_POLICY_COOLDOWN_S": "1200"}), 1200)
        self.assertEqual(linux.mem_hysteresis_setting({"PNP_MEM_HYSTERESIS_MB": "-10"}), 0)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(linux.mem_hysteresis_setting({"PNP_MEM_HYSTERESIS_MB": "abc"}), 512)
            self.assertEqual(linux.policy_cooldown_setting({"PNP_POLICY_COOLDOWN_S": "xyz"}), 900)
        self.assertIn("PNP_MEM_HYSTERESIS_MB", err.getvalue())
        self.assertIn("PNP_POLICY_COOLDOWN_S", err.getvalue())


class PveHysteresisEndToEndTest(unittest.TestCase):
    def _setup_pve1(self, root: Path, with_ct100: bool = True):
        host = FakeR710Host(root)
        # Ajuste la RAM des nœuds à celle mesurée sur pve1 (32179 / 32133 Mo, ~1000 / 300 Mo hôte)
        for n, kb, free_kb in ((0, 32951476, 31415296), (1, 32904284, 32083968)):
            write(root / f"sys/devices/system/node/node{n}/meminfo",
                  f"Node {n} MemTotal:       {kb} kB\n"
                  f"Node {n} MemFree:        {free_kb} kB\n"
                  f"Node {n} FilePages:      512000 kB\n")
        host.vm(101, "sockets: 1\ncores: 4\nmemory: 30720\nballoon: 0\nnuma: 1\n"
                     "affinity: 0,2,4,6\nhostpci0: 0000:06:00.6,pcie=1\nhostpci1: 0000:03:00.0,pcie=1\n"
                     "numa0: cpus=0-3,hostnodes=0,memory=30720,policy=preferred\ntags: numa-auto\n")
        host.vm(102, "sockets: 1\ncores: 4\nmemory: 12288\nballoon: 0\nnuma: 1\n"
                     "affinity: 5,7,9,11\n"
                     "numa0: cpus=0-3,hostnodes=1,memory=12288,policy=bind\ntags: numa-auto\n")
        host.vm(103, "sockets: 1\ncores: 4\nmemory: 16384\nnuma: 1\n"
                     "affinity: 5,7,9,11\n"
                     "numa0: cpus=0-3,hostnodes=1,memory=16384,policy=preferred\ntags: community-script;numa-auto\n")
        if with_ct100:
            host.ct(100, "cores: 6\nmemory: 16384\ntags: numa-auto\n"
                         "lxc.cgroup2.cpuset.cpus: 1,3,5,7,9,11\nlxc.cgroup2.cpuset.mems: 1\n")
        host.ct(106, "cores: 2\nmemory: 1024\ntags: numa-auto\n"
                     "lxc.cgroup2.cpuset.cpus: 1,3,5,7,9,11\nlxc.cgroup2.cpuset.mems: 1\n")
        for vmid, pid, cpus in ((101, 1001, "0,2,4,6"), (102, 1002, "5,7,9,11"), (103, 1003, "5,7,9,11")):
            write(root / f"run/qemu-server/{vmid}.pid", f"{pid}\n")
            write(root / f"proc/{pid}/task/{pid}/status", f"Name:\tqemu\nCpus_allowed_list:\t{cpus}\n")
            write(root / f"proc/{pid}/stat", f"{pid} (kvm) " + " ".join(["S"] + ["0"] * 10 + ["100", "0"] + ["0"] * 5) + "\n")
        for ctid in ((100, 106) if with_ct100 else (106,)):
            write(root / f"sys/fs/cgroup/lxc/{ctid}/cpu.stat", "usage_usec 1000000\n")
            write(root / f"sys/fs/cgroup/lxc/{ctid}/cpuset.cpus", "1,3,5,7,9,11\n")
            write(root / f"sys/fs/cgroup/lxc/{ctid}/cpuset.mems", "1\n")
        return host

    def test_20_passages_pve1_zero_ecriture_aucun_qm_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._setup_pve1(root)
            state_path = root / "state.json"
            m = load_pve(dict(
                PNP_SYSFS=str(root / "sys"), PNP_PROC=str(root / "proc"),
                PNP_PVE_DIR=str(root / "pve"), PNP_RUN_DIR=str(root / "run"),
                PNP_NODENAME="pve", PNP_STATE=str(state_path),
            ))
            m.STATE = str(state_path)

            confs = [
                root / "pve/qemu-server/101.conf",
                root / "pve/qemu-server/102.conf",
                root / "pve/qemu-server/103.conf",
                root / "pve/lxc/100.conf",
                root / "pve/lxc/106.conf",
            ]
            mtimes_before = {p: p.stat().st_mtime_ns for p in confs}

            qm_calls = []
            ticks = {"101": 100, "102": 100, "103": 100}
            usecs = {"100": 1000000, "106": 1000000}
            tck = os.sysconf("SC_CLK_TCK")

            for i in range(20):
                # Force un recalcul host_memory_mb régulier (~300 Mo sur N1)
                host_n1 = 240 + (i % 5) * 25
                mem_free_1 = (32904284 // 1024 - 500 - host_n1) * 1024
                write(root / "sys/devices/system/node/node1/meminfo",
                      f"Node 1 MemTotal:       32904284 kB\n"
                      f"Node 1 MemFree:        {mem_free_1} kB\n"
                      f"Node 1 FilePages:      512000 kB\n")

                # Simule les mesures CPU avec bascule d'ordre CT 100 <-> VM 103
                # Passages pairs : CT 100 > VM 103 ; passages impairs : VM 103 > CT 100
                inc_100 = int((0.12 if i % 2 == 0 else 0.01) * 10 * 1e6)
                inc_103 = int((0.01 if i % 2 == 0 else 0.14) * 10 * tck)
                inc_106 = int((0.09 if i % 3 == 0 else 0.01) * 10 * 1e6)
                inc_102 = int(0.49 * 10 * tck)
                inc_101 = int(0.08 * 10 * tck)

                sample_step = {"step": 0}

                def fake_read(path, _orig=m._read, _i100=inc_100, _i103=inc_103,
                              _i106=inc_106, _i102=inc_102, _i101=inc_101, _s=sample_step):
                    if path.endswith("/1001/stat"):
                        t = ticks["101"] + (_i101 if _s["step"] else 0)
                        return f"1001 (kvm) " + " ".join(["S"] + ["0"] * 10 + [str(t), "0"] + ["0"] * 5) + "\n"
                    if path.endswith("/1002/stat"):
                        t = ticks["102"] + (_i102 if _s["step"] else 0)
                        return f"1002 (kvm) " + " ".join(["S"] + ["0"] * 10 + [str(t), "0"] + ["0"] * 5) + "\n"
                    if path.endswith("/1003/stat"):
                        t = ticks["103"] + (_i103 if _s["step"] else 0)
                        return f"1003 (kvm) " + " ".join(["S"] + ["0"] * 10 + [str(t), "0"] + ["0"] * 5) + "\n"
                    if path.endswith("/lxc/100/cpu.stat"):
                        u = usecs["100"] + (_i100 if _s["step"] else 0)
                        return f"usage_usec {u}\n"
                    if path.endswith("/lxc/106/cpu.stat"):
                        u = usecs["106"] + (_i106 if _s["step"] else 0)
                        return f"usage_usec {u}\n"
                    return _orig(path)

                def fake_sleep(_sec):
                    sample_step["step"] = 1

                def fake_run(cmd):
                    qm_calls.append(cmd)
                    return fake_qm(cmd)

                now = 1000.0 + i * 60.0  # 20 passages sur 20 minutes (> cooldown 15 min)
                with redirect_stderr(io.StringIO()), \
                        mock.patch.object(m, "_read", side_effect=fake_read), \
                        mock.patch("time.sleep", side_effect=fake_sleep), \
                        mock.patch.object(m, "_run", side_effect=fake_run), \
                        mock.patch("time.monotonic", side_effect=[0.0, 10.0]), \
                        mock.patch("time.time", return_value=now):
                    rc = m.main(["apply", "--live", "--sample", "10"])
                self.assertEqual(rc, 0, f"passage {i}")
                ticks["101"] += inc_101
                ticks["102"] += inc_102
                ticks["103"] += inc_103
                usecs["100"] += inc_100
                usecs["106"] += inc_106

            self.assertEqual(qm_calls, [], "Aucune écriture qm set attendue sur 20 passages")
            for p in confs:
                self.assertEqual(p.stat().st_mtime_ns, mtimes_before[p], f"{p.name} réécrit à tort")

    def test_vrai_changement_enregistre_policy_moved_et_respecte_delai(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._setup_pve1(root, with_ct100=False)
            state_path = root / "state.json"
            # Donne à 102 une charge mesurée > 103 (comme sur pve1) pour que 102 reste prioritaire
            write(state_path, '{"102": {"ema": 0.49}, "103": {"ema": 0.03}, "106": {"ema": 0.03}}')
            m = load_pve(dict(
                PNP_SYSFS=str(root / "sys"), PNP_PROC=str(root / "proc"),
                PNP_PVE_DIR=str(root / "pve"), PNP_RUN_DIR=str(root / "run"),
                PNP_NODENAME="pve", PNP_STATE=str(state_path),
            ))
            m.STATE = str(state_path)
            # Sans CT 100 : 12288 + 1024 + 16384 + 300 = 29996 Mo -> VM 103 passe en bind
            qm_calls = []

            def run_apply(now_ts):
                with redirect_stderr(io.StringIO()), \
                        mock.patch.object(m, "_run", side_effect=lambda c: qm_calls.append(c) or fake_qm(c)), \
                        mock.patch("time.sleep"), \
                        mock.patch("time.monotonic", side_effect=[0.0, 1.0]), \
                        mock.patch("time.time", return_value=now_ts):
                    return m.main(["apply", "--sample", "1"])

            self.assertEqual(run_apply(1000.0), 0)
            self.assertTrue(any("103" in c and "policy=bind" in " ".join(c) for c in qm_calls))
            saved = st.load(str(state_path))
            self.assertEqual(saved["103"]["policy_moved"], 1000.0)

            # Hausse réelle de la RAM hôte sur N1 (~3400 Mo : 12288+16384+3400 = 32072 avant 106,
            # au-dessus de MEM_FIT + 512 = 32002 mais sous les 32133 Mo du nœud) :
            # à t=1500 (> HOST_MAX_AGE 300 s), le cache __host__ se rafraîchit,
            # mais le délai par invité (15 min) bloque encore 103. (Au-delà de 32133 Mo,
            # le délai ne retient plus « bind » depuis 0.6.0 : test_memoire_sockets.)
            write(root / "sys/devices/system/node/node1/meminfo",
                  "Node 1 MemTotal:       32904284 kB\n"
                  "Node 1 MemFree:        28910592 kB\n"
                  "Node 1 FilePages:      512000 kB\n")
            qm_calls.clear()
            self.assertEqual(run_apply(1500.0), 0)
            self.assertEqual(qm_calls, [])

            # Après 15 min (now >= 1900) : la correction passe à preferred
            self.assertEqual(run_apply(1950.0), 0)
            self.assertTrue(any("103" in c and "policy=preferred" in " ".join(c) for c in qm_calls))

    def test_options_cli_hysteresis_et_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._setup_pve1(root, with_ct100=False)
            state_path = root / "state.json"
            write(state_path, '{"102": {"ema": 0.49}, "103": {"ema": 0.03}, "106": {"ema": 0.03}}')
            m = load_pve(dict(
                PNP_SYSFS=str(root / "sys"), PNP_PROC=str(root / "proc"),
                PNP_PVE_DIR=str(root / "pve"), PNP_RUN_DIR=str(root / "run"),
                PNP_NODENAME="pve", PNP_STATE=str(state_path),
            ))
            m.STATE = str(state_path)
            # N1 = 32133, host ~ 1500 Mo -> 12288 + 1024 + 16384 + 1500 = 31196 Mo
            # (294 Mo sous MEM_FIT 31490.34 : < 512 par défaut, > 200 avec --mem-hysteresis 200)
            write(root / "sys/devices/system/node/node1/meminfo",
                  "Node 1 MemTotal:       32904284 kB\n"
                  "Node 1 MemFree:        30854284 kB\n"
                  "Node 1 FilePages:      512000 kB\n")
            qm_calls = []

            def run_cli(now_ts, extra_args):
                with redirect_stderr(io.StringIO()), \
                        mock.patch.object(m, "_run", side_effect=lambda c: qm_calls.append(c) or fake_qm(c)), \
                        mock.patch("time.sleep"), \
                        mock.patch("time.monotonic", side_effect=[0.0, 1.0]), \
                        mock.patch("time.time", return_value=now_ts):
                    return m.main(["apply", "--sample", "1"] + extra_args)

            self.assertEqual(run_cli(1000.0, ["--mem-hysteresis", "512"]), 0)
            self.assertEqual(qm_calls, [])

            self.assertEqual(run_cli(1030.0, ["--mem-hysteresis", "200"]), 0)
            self.assertTrue(any("103" in c and "policy=bind" in " ".join(c) for c in qm_calls))

            # Hausse hôte (~3400 Mo, nœud encore sous sa RAM physique pour 103) : cache __host__
            # rafraîchi à t=1350 (> 300 s) ; avec --policy-cooldown 400 : bloqué à t=1350
            # (320 s < 400), autorisé à t=1450 (420 s >= 400).
            write(root / "sys/devices/system/node/node1/meminfo",
                  "Node 1 MemTotal:       32904284 kB\n"
                  "Node 1 MemFree:        28910592 kB\n"
                  "Node 1 FilePages:      512000 kB\n")
            qm_calls.clear()
            self.assertEqual(run_cli(1350.0, ["--policy-cooldown", "400"]), 0)
            self.assertEqual(qm_calls, [])

            self.assertEqual(run_cli(1450.0, ["--policy-cooldown", "400"]), 0)
            self.assertTrue(any("103" in c and "policy=preferred" in " ".join(c) for c in qm_calls))

    def test_cli_version(self):
        for rel in ("pve/pve-numa-place", "kvm/kvm-numa-place"):
            res = subprocess.run(
                [sys.executable, str(NUMA_DIR / rel), "--version"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn(core.VERSION, res.stdout + res.stderr)

    def test_options_cli_negatives_bornees_a_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._setup_pve1(root, with_ct100=False)
            state_path = root / "state.json"
            write(state_path, '{"102": {"ema": 0.49}, "103": {"ema": 0.03}, "106": {"ema": 0.03}}')
            m = load_pve(dict(
                PNP_SYSFS=str(root / "sys"), PNP_PROC=str(root / "proc"),
                PNP_PVE_DIR=str(root / "pve"), PNP_RUN_DIR=str(root / "run"),
                PNP_NODENAME="pve", PNP_STATE=str(state_path),
            ))
            m.STATE = str(state_path)
            # N1 = 32133, 12288+1024+16384+1500 = 31196 <= 31490.34 -> avec -5 borné à 0, 103 passe en bind
            write(root / "sys/devices/system/node/node1/meminfo",
                  "Node 1 MemTotal:       32904284 kB\n"
                  "Node 1 MemFree:        30854284 kB\n"
                  "Node 1 FilePages:      512000 kB\n")
            qm_calls = []
            with redirect_stderr(io.StringIO()), \
                    mock.patch.object(m, "_run", side_effect=lambda c: qm_calls.append(c) or fake_qm(c)), \
                    mock.patch("time.time", return_value=1000.0):
                rc = m.main(["apply", "--sample", "0", "--mem-hysteresis", "-5", "--policy-cooldown", "-5"])
            self.assertEqual(rc, 0)
            self.assertTrue(any("103" in c and "policy=bind" in " ".join(c) for c in qm_calls))


if __name__ == "__main__":
    unittest.main()
