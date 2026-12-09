"""Testes da suíte estendida (builders e configs ce_): LSTM, Random Forest e ODL-MLP.

Rodar (da raiz do repositório):
    python -m unittest python_scripts.tests.test_ce_models -v

Precisa de: scikit-learn (Random Forest), g++ (execução no PC dos modelos C),
arm-none-eabi-g++ (seções de flash/RAM) e tf_keras (ce_lstm). Os testes que
dependem de uma ferramenta ausente são pulados com o motivo.
"""

import csv
import json
import os
import shutil
import sys
import tempfile
import tomllib
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")

from python_scripts.dse import c_models  # noqa: E402
from python_scripts.dse.builders import BUILDER_MAP, get_builder_module, validate_grid  # noqa: E402
from python_scripts.dse.config_loader import load_dse_config  # noqa: E402
from python_scripts.dse.hashing import generate_hp_hash  # noqa: E402
from python_scripts.dse.sampling import sample_config  # noqa: E402

CONFIGS = REPO_ROOT / "configs"
CE_BUILDERS = ("ce_lstm", "ce_random_forest", "ce_odl_mlp")
HEADER_WORDS = {"ce_lstm": "LSTM", "ce_random_forest": "Random Forest", "ce_odl_mlp": "ODL-MLP"}

HAS_GXX = c_models.host_compiler() is not None
HAS_ARM = shutil.which("arm-none-eabi-g++") is not None
try:
    import sklearn  # noqa: F401

    HAS_SKLEARN = True
except ImportError:
    HAS_SKLEARN = False
try:
    import tf_keras  # noqa: F401

    HAS_TF_KERAS = True
except ImportError:
    HAS_TF_KERAS = False

# Dados pequenos para os testes rodarem em segundos.
SMALL_DATA = {"data_samples": 3000}


class ConfigFiles(unittest.TestCase):
    """Regras pedidas para a suíte: prefixo ce_, todo parâmetro no TOML, referência e cabeçalho."""

    def test_builders_registered(self):
        for name in CE_BUILDERS:
            self.assertIn(name, BUILDER_MAP)

    def test_each_builder_has_dse_and_reference_toml(self):
        for name in CE_BUILDERS:
            for suffix in ("", "_reference"):
                with self.subTest(toml=f"{name}{suffix}"):
                    path = CONFIGS / f"{name}{suffix}.toml"
                    self.assertTrue(path.exists(), path)
                    cfg = load_dse_config(str(path))
                    self.assertEqual(cfg["benchmark"], name)
                    self.assertEqual(validate_grid(get_builder_module(name), cfg["grid"]), [])

    def test_reference_has_every_key_with_one_value(self):
        for name in CE_BUILDERS:
            with self.subTest(builder=name):
                builder = get_builder_module(name)
                grid = tomllib.loads((CONFIGS / f"{name}_reference.toml").read_text())["hyperparameters"]["grid"]
                self.assertEqual(set(builder.GRID_KEYS) - set(grid), set())
                for key, values in grid.items():
                    self.assertEqual(len(values), 1, f"{name}_reference: {key} tem {len(values)} valores")

    def test_reference_equals_builder_defaults(self):
        """A referência do TOML e o default do builder ({}) dão o mesmo modelo."""
        for name in ("ce_random_forest", "ce_odl_mlp"):
            with self.subTest(builder=name):
                builder = get_builder_module(name)
                grid = tomllib.loads((CONFIGS / f"{name}_reference.toml").read_text())["hyperparameters"]["grid"]
                from_toml = builder.resolve_params({k: v[0] for k, v in grid.items()})
                self.assertEqual(from_toml, builder.resolve_params({}))

    def test_header_explains_network_type(self):
        for name in CE_BUILDERS:
            for suffix in ("", "_reference"):
                with self.subTest(toml=f"{name}{suffix}"):
                    text = (CONFIGS / f"{name}{suffix}.toml").read_text()
                    header = text.split("[experiment]")[0]
                    self.assertIn(HEADER_WORDS[name], header)
                    self.assertGreater(len(header.splitlines()), 8, "cabeçalho sem explicação")

    def test_sampling_is_deterministic(self):
        for name in CE_BUILDERS:
            with self.subTest(builder=name):
                cfg = load_dse_config(str(CONFIGS / f"{name}.toml"))
                builder = get_builder_module(name)
                first = [sample_config(cfg, builder, cfg["base_seed"] + i).config for i in range(5)]
                again = [sample_config(cfg, builder, cfg["base_seed"] + i).config for i in range(5)]
                self.assertEqual(first, again)

    def test_canonicalize_merges_irrelevant_keys(self):
        odl = get_builder_module("ce_odl_mlp")
        a = odl.canonicalize({"optimizer": "sgd", "momentum": 0.9, "adam_beta1": 0.9, "activation": "relu", "leaky_slope": 0.1})
        b = odl.canonicalize({"optimizer": "sgd", "momentum": 0.5, "adam_beta1": 0.8, "activation": "relu", "leaky_slope": 0.01})
        self.assertEqual(generate_hp_hash(a), generate_hp_hash(b))
        rf = get_builder_module("ce_random_forest")
        a = rf.canonicalize({"bootstrap": False, "max_samples": 0.5})
        b = rf.canonicalize({"bootstrap": False, "max_samples": 1.0})
        self.assertEqual(generate_hp_hash(a), generate_hp_hash(b))

    def test_space_report_distinct_count_matches_brute_force(self):
        """CONTROL_KEYS completas: o space_report conta o mesmo que a força bruta (grid reduzido)."""
        import itertools

        from python_scripts.dse.space_report import _structures

        for name in ("ce_random_forest", "ce_odl_mlp", "ce_lstm"):
            with self.subTest(builder=name):
                cfg = load_dse_config(str(CONFIGS / f"{name}.toml"))
                builder = get_builder_module(name)
                control = set(builder.CONTROL_KEYS)
                small = {k: v[: (3 if k in control else 2)] for k, v in cfg["grid"].items()}
                keys = sorted(small)
                seen = set()
                for values in itertools.product(*(small[k] for k in keys)):
                    canon = builder.canonicalize(dict(zip(keys, values)))
                    seen.add(json.dumps([canon.get(k) for k in keys]))
                self.assertEqual(sum(s[2] for s in _structures(small, builder)), len(seen))

    def test_space_report_runs_on_ce_tomls(self):
        from python_scripts.dse.space_report import analyze

        for name in ("ce_random_forest", "ce_odl_mlp", "ce_lstm"):
            with self.subTest(builder=name):
                r = analyze(CONFIGS / f"{name}.toml", samples=300, exact=False)
                self.assertGreater(r["in_band_models"], 0)
                self.assertEqual(set(r["fits_per_board"]), {"nordic", "stm32", "nxp"})
                self.assertEqual(r["macs_vs_reference"] is None, name == "ce_random_forest")

    @unittest.skipUnless(HAS_SKLEARN, "precisa de scikit-learn")
    def test_merged_configs_build_the_same_model(self):
        """O que o canonicalize junta tem de gerar o mesmo modelo (senão o hash esconde um modelo)."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        pairs = {
            "ce_random_forest": (
                dict(SMALL_DATA, n_estimators=3, max_depth=6, min_samples_leaf=5, min_samples_split=2),
                dict(SMALL_DATA, n_estimators=3, max_depth=6, min_samples_leaf=5, min_samples_split=10),
            ),
            "ce_odl_mlp": (
                dict(SMALL_DATA, hidden_layers=0, activation="relu", trainable="all", pretrain_epochs=1),
                dict(SMALL_DATA, hidden_layers=0, activation="tanh", trainable="last", pretrain_epochs=1),
            ),
        }
        for name, (a, b) in pairs.items():
            with self.subTest(builder=name):
                builder = get_builder_module(name)
                self.assertEqual(generate_hp_hash(builder.canonicalize(a)), generate_hp_hash(builder.canonicalize(b)))
                ma = builder.build_c_model(a, "a", tmp)
                mb = builder.build_c_model(b, "b", tmp)
                self.assertEqual(ma.data_h, mb.data_h)
                x = ma.sample_pool[:50]
                if hasattr(ma, "reference"):
                    np.testing.assert_array_equal(ma.reference(x), mb.reference(x))
                else:  # ODL: a mesma sequência de passos de treino dá as mesmas saídas
                    ra, rb = ma.reference_factory(), mb.reference_factory()
                    for row in x:
                        np.testing.assert_array_equal(ra.step(row[:-1], int(row[-1])), rb.step(row[:-1], int(row[-1])))
                for key, value in ma.metrics.items():
                    if isinstance(value, float):
                        self.assertEqual(value, mb.metrics[key], key)
        rf = get_builder_module("ce_random_forest")
        kept = [rf.canonicalize({"min_samples_leaf": 2, "min_samples_split": s})["min_samples_split"] for s in (2, 4, 5, 10)]
        self.assertEqual(kept, [None, None, 5, 10])


@unittest.skipUnless(HAS_TF_KERAS, "ce_lstm precisa de tf_keras")
class LstmBuilder(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.builder = get_builder_module("ce_lstm")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _measure(self, cfg, name):
        from python_scripts.dse.tflite_inspect import inspect_tflite
        from python_scripts.mac_calculator.mac_calculator import count_macs

        path = self.builder.build_and_quantize_model(cfg, name, self.tmp, input_shape=(96, 4), num_classes=4)
        info = inspect_tflite(path)
        return info, count_macs(str(path))

    def test_reference_is_pvf01(self):
        """ce_lstm_reference = pvf01 (E5): 4.941 params, 442.496 MACs, LSTM fundida em INT8."""
        info, macs = self._measure({}, "ref")
        self.assertEqual(info["params"], 4941)
        self.assertEqual(macs, 442496)
        self.assertIn("UNIDIRECTIONAL_SEQUENCE_LSTM", info["ops"])

    def test_estimate_matches_tflite(self):
        cfg = load_dse_config(str(CONFIGS / "ce_lstm.toml"))
        for i in range(3):
            config = sample_config(cfg, self.builder, cfg["base_seed"] + i).config
            with self.subTest(config=config):
                info, macs = self._measure(config, f"s{i}")
                est = self.builder.estimate_cost(config, (96, 4), 4)
                self.assertEqual(info["params"], est["params"])
                self.assertEqual(macs, est["macs"])
                self.assertEqual(Counter(info["ops"]), Counter(est["ops"]))
                from python_scripts.dse.tflite_inspect import estimate_tflm_arena

                self.assertEqual(est["arena_estimate"], estimate_tflm_arena(info), "space_report usa esta arena")


@unittest.skipUnless(HAS_SKLEARN and HAS_GXX, "precisa de scikit-learn e g++")
class RandomForestCModel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.builder = get_builder_module("ce_random_forest")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_c_output_is_bit_exact_for_every_codegen_variant(self):
        """O C gerado (tabela/inline, float/int16, maioria/proba) = referência em Python, bit a bit."""
        rng = np.random.default_rng(0)
        for layout in self.builder.LAYOUTS:
            for dtype in self.builder.THRESHOLD_DTYPES:
                for voting in self.builder.VOTINGS:
                    cfg = dict(SMALL_DATA, n_estimators=4, max_depth=6, layout=layout,
                               threshold_dtype=dtype, voting=voting, timing_repeats=2)
                    with self.subTest(layout=layout, dtype=dtype, voting=voting):
                        cm = self.builder.build_c_model(cfg, "rf", self.tmp)
                        x = np.concatenate([cm.sample_pool[:64], rng.uniform(0, 1, (64, cm.n_inputs)).astype(np.float32)])
                        run = c_models.run_on_host(cm, x)
                        np.testing.assert_array_equal(run.outputs, cm.reference(x))
                        self.assertEqual(len(run.invoke_ns), len(x))

    def test_proba_voting_matches_sklearn(self):
        cm = self.builder.build_c_model(dict(SMALL_DATA, voting="proba"), "rf", self.tmp)
        self.assertEqual(cm.metrics["sklearn_agreement"], 1.0)
        self.assertAlmostEqual(cm.metrics["accuracy"], cm.metrics["sklearn_accuracy"])

    def test_metrics(self):
        cm = self.builder.build_c_model(dict(SMALL_DATA, n_estimators=3, max_depth=4), "rf", self.tmp)
        m = cm.metrics
        self.assertEqual(m["n_trees"], 3)
        self.assertEqual(m["params"], m["n_internal_nodes"] + m["n_leaves"])
        self.assertLessEqual(m["max_depth_built"], 4)
        self.assertLessEqual(m["comparisons_max"], 3 * 4)
        self.assertGreater(m["accuracy"], 0.3)
        self.assertIsNone(m["macs"])
        est = self.builder.estimate_cost(dict(SMALL_DATA, n_estimators=3, max_depth=4))
        self.assertGreaterEqual(est["params"], m["params"], "estimate_cost deve ser limite superior")

    @unittest.skipUnless(HAS_ARM, "precisa de arm-none-eabi-g++")
    def test_arm_sections(self):
        table = self.builder.build_c_model(dict(SMALL_DATA, layout="table"), "rf", self.tmp)
        inline = self.builder.build_c_model(dict(SMALL_DATA, layout="inline"), "rf", self.tmp)
        for cm, layout in ((table, "table"), (inline, "inline")):
            sizes = c_models.arm_section_sizes(cm)
            self.assertGreater(sizes["flash"], cm.metrics["params"], "a floresta fica na flash")
            self.assertLess(sizes["ram"], 1024, "a floresta não pode ir para a RAM")
            est = self.builder.estimate_cost(dict(SMALL_DATA, layout=layout))
            self.assertEqual(est["arena_estimate"], sizes["ram"])
            self.assertGreaterEqual(est["flash_estimate"], 0.9 * sizes["flash"], "limite superior (árvores cheias)")

    @unittest.skipUnless(HAS_ARM, "precisa de arm-none-eabi-g++")
    def test_flash_bound_holds_when_trees_are_full(self):
        """Com max_leaf_nodes limitando, os nós reais = pior caso: o limite não pode furar.

        memory_sweep: 2 árvores cheias int16/majority no layout table davam 2 B a
        mais que o estimado (padding de alinhamento dos vetores).
        """
        for layout, thr, voting in (("table", "int16", "majority"), ("table", "float", "proba"),
                                    ("inline", "int16", "proba"), ("inline", "float", "majority")):
            cfg = dict(SMALL_DATA, layout=layout, threshold_dtype=thr, voting=voting, n_estimators=2,
                       max_depth=8, max_leaf_nodes=16, min_samples_leaf=1, bootstrap=False)
            with self.subTest(layout=layout, thr=thr, voting=voting):
                cm = self.builder.build_c_model(cfg, "rf", self.tmp)
                self.assertEqual(cm.metrics["n_leaves"], 2 * 16, "as árvores deveriam estar cheias")
                flash = c_models.arm_section_sizes(cm)["flash"]
                est = self.builder.estimate_cost(cfg)["flash_estimate"]
                self.assertGreaterEqual(est, flash)
                self.assertLessEqual(est - flash, 384, "limite frouxo demais")


@unittest.skipUnless(HAS_SKLEARN and HAS_GXX, "precisa de scikit-learn e g++")
class OdlMlpCModel(unittest.TestCase):
    COMBOS = [
        dict(),
        dict(optimizer="momentum", loss="mse", activation="tanh", batch_size=4, hidden_layers=1, pretrain_epochs=0),
        dict(optimizer="adam", activation="sigmoid", trainable="last", hidden_layers=3, pretrain_epochs=2),
        dict(optimizer="adam", loss="mse", activation="leaky_relu", batch_size=8, pretrain_epochs=1),
        dict(trainable="last", activation="leaky_relu", batch_size=2, hidden_layers=0, pretrain_epochs=1),
    ]

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.builder = get_builder_module("ce_odl_mlp")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_c_training_matches_python_reference(self):
        """300 passos de treino em C = mesma conta em float32 no Python (saídas a cada passo)."""
        for combo in self.COMBOS:
            cfg = dict(SMALL_DATA, **combo)
            with self.subTest(**combo):
                cm = self.builder.build_c_model(cfg, "odl", self.tmp)
                x = cm.sample_pool[:300]
                run = c_models.run_on_host(cm, x)
                ref = cm.reference_factory()
                expected = np.array([ref.step(row[:-1], int(row[-1])) for row in x])
                np.testing.assert_allclose(run.outputs, expected, atol=1e-5, rtol=0)

    def test_reference_activations_round_like_libm(self):
        """tanh e exp da referência = tanhf/expf da libm do C (o np.* em float32 erra o último bit)."""
        import ctypes
        import ctypes.util

        name = ctypes.util.find_library("m")
        if not name:
            self.skipTest("libm não encontrada")
        libm = ctypes.CDLL(name)
        for fn in ("tanhf", "expf"):
            getattr(libm, fn).restype, getattr(libm, fn).argtypes = ctypes.c_float, [ctypes.c_float]
        p = self.builder.resolve_params(dict(SMALL_DATA, activation="tanh"))
        ref = self.builder.OdlReference(p, [np.zeros((1, 1), np.float32)], [np.zeros(1, np.float32)])
        z = np.linspace(-12, 12, 4001).astype(np.float32)
        tanh_c = np.array([libm.tanhf(float(v)) for v in z], np.float32)
        exp_c = np.array([libm.expf(float(v)) for v in z], np.float32)
        self.assertGreater(int((np.tanh(z) != tanh_c).sum()), 0, "np.tanh float32 já bate com a libm?")
        np.testing.assert_array_equal(ref._libm(np.tanh, z), tanh_c)
        self.assertLessEqual(int((ref._libm(np.exp, z) != exp_c).sum()), 4)

    def test_saturated_tanh_with_adam_matches_c(self):
        """memory_sweep it1112 do ce_odl_mlp.toml: com o np.tanh, o C ficava a 0,535 da referência."""
        cfg = {"activation": "tanh", "optimizer": "adam", "learning_rate": 0.01, "batch_size": 1,
               "hidden_layers": 2, "hidden_units_1": 128, "hidden_units_2": 32, "weight_init": "xavier",
               "trainable": "all", "pretrain_epochs": 20, "data_samples": 20000}
        cm = self.builder.build_c_model(cfg, "odl_adam_tanh", self.tmp)
        x = cm.sample_pool[:64]
        run = c_models.run_on_host(cm, x)
        ref = cm.reference_factory()
        expected = np.array([ref.step(row[:-1], int(row[-1])) for row in x])
        self.assertLess(float(np.abs(run.outputs - expected).max()), 1e-3)

    def test_c_matches_the_c_order_reference_in_chaotic_training(self):
        """memory_sweep it2605: Adam com lr 0,03 e batch 1 amplifica o arredondamento.

        A referência numpy termina a ~0,16 do C; a que soma na ordem do C bate
        bit a bit (o run_on_host compila com -ffp-contract=off).
        """
        cfg = {"activation": "leaky_relu", "optimizer": "adam", "learning_rate": 0.03, "batch_size": 1,
               "hidden_layers": 2, "hidden_units_1": 8, "hidden_units_2": 64, "weight_init": "xavier",
               "trainable": "all", "pretrain_epochs": 20, "data_samples": 20000}
        cm = self.builder.build_c_model(cfg, "odl_adam_lr03", self.tmp)
        x = cm.sample_pool[:64]
        run = c_models.run_on_host(cm, x)
        in_order = cm.reference_factory(np.float32, "sequential")
        expected = np.array([in_order.step(row[:-1], int(row[-1])) for row in x])
        self.assertLess(float(np.abs(run.outputs - expected).max()), 1e-6)

    def test_c_order_reference_matches_numpy_when_well_conditioned(self):
        cm = self.builder.build_c_model(SMALL_DATA, "odl_order", self.tmp)
        x = cm.sample_pool[:32]
        numpy_ref, in_order = cm.reference_factory(), cm.reference_factory(np.float32, "sequential")
        a = np.array([numpy_ref.step(row[:-1], int(row[-1])) for row in x])
        b = np.array([in_order.step(row[:-1], int(row[-1])) for row in x])
        self.assertLess(float(np.abs(a - b).max()), 1e-5)

    def test_reference_costs(self):
        cm = self.builder.build_c_model(SMALL_DATA, "odl", self.tmp)
        m = cm.metrics
        self.assertEqual(m["params"], 40 * 32 + 32 + 32 * 16 + 16 + 16 * 10 + 10)
        self.assertEqual(m["macs_forward"], 40 * 32 + 32 * 16 + 16 * 10)
        self.assertEqual(m["macs"], m["macs_forward"] + m["macs_backward"])
        self.assertEqual(cm.n_inputs, 41, "40 features + o rótulo")
        mem = m["memory"]
        self.assertEqual(mem["weights_ram"], 4 * m["params"])
        self.assertEqual(mem["grads"], 4 * m["params"])
        self.assertEqual(mem["optimizer_state"], 0)
        est = self.builder.estimate_cost({})
        self.assertEqual((est["params"], est["macs"]), (m["params"], m["macs"]))

    def test_trainable_last_keeps_frozen_weights_in_flash(self):
        all_ = self.builder.build_c_model(dict(SMALL_DATA, pretrain_epochs=0), "a", self.tmp).metrics["memory"]
        last = self.builder.build_c_model(dict(SMALL_DATA, pretrain_epochs=0, trainable="last"), "l", self.tmp).metrics["memory"]
        self.assertLess(last["total_ram"], all_["total_ram"])
        self.assertGreater(last["weights_flash_frozen"], 0)
        adam = self.builder.build_c_model(dict(SMALL_DATA, pretrain_epochs=0, optimizer="adam"), "ad", self.tmp).metrics["memory"]
        self.assertEqual(adam["optimizer_state"], 2 * all_["grads"], "Adam guarda m e v por peso")

    @unittest.skipUnless(HAS_ARM, "precisa de arm-none-eabi-g++")
    def test_arm_ram_matches_memory_breakdown(self):
        for combo in self.COMBOS[:3]:
            with self.subTest(**combo):
                cm = self.builder.build_c_model(dict(SMALL_DATA, **combo), "odl", self.tmp)
                sizes = c_models.arm_section_sizes(cm)
                self.assertEqual(sizes["ram"], cm.metrics["memory"]["total_ram"])
                est = self.builder.estimate_cost(dict(SMALL_DATA, **combo))
                self.assertEqual(est["arena_estimate"], sizes["ram"])
                self.assertGreaterEqual(est["flash_estimate"], 0.9 * sizes["flash"])
                self.assertLessEqual(est["flash_estimate"], sizes["flash"] + 2048)


SANITIZE = ("-fsanitize=address,undefined,float-cast-overflow", "-fno-sanitize-recover=all", "-g")


def _sanitizers_work() -> bool:
    cxx = c_models.host_compiler()
    if cxx is None:
        return False
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "t.cpp"
        src.write_text("int main() { return 0; }\n")
        import subprocess

        return subprocess.run([cxx, *SANITIZE, str(src), "-o", str(Path(tmp) / "t")],
                              capture_output=True).returncode == 0


@unittest.skipUnless(HAS_SKLEARN and HAS_GXX and _sanitizers_work(), "precisa de g++ com ASan/UBSan")
class HostileInputsUnderSanitizers(unittest.TestCase):
    """NaN, inf e valores fora de [0, 1] não podem causar comportamento indefinido no C gerado.

    Achou um bug real (12/2026): no RF int16, NaN passava pela saturação e o cast
    para int16_t era indefinido.
    """

    VALUES = [np.nan, np.inf, -np.inf, 1e30, -1e30, 2.0, -1.0, 0.0, 1.0]

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.env = mock.patch.dict(os.environ, {"ASAN_OPTIONS": "detect_leaks=0",
                                               "UBSAN_OPTIONS": "halt_on_error=1"})
        cls.env.start()

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_random_forest(self):
        rf = get_builder_module("ce_random_forest")
        rng = np.random.default_rng(0)
        for layout in rf.LAYOUTS:
            for dtype in rf.THRESHOLD_DTYPES:
                for voting in rf.VOTINGS:
                    with self.subTest(layout=layout, dtype=dtype, voting=voting):
                        cm = rf.build_c_model(dict(SMALL_DATA, n_estimators=3, max_depth=5, layout=layout,
                                                   threshold_dtype=dtype, voting=voting, timing_repeats=2),
                                              "h", self.tmp)
                        x = np.stack([np.full(cm.n_inputs, v, dtype=np.float32) for v in self.VALUES]
                                     + [rng.choice(self.VALUES, size=cm.n_inputs).astype(np.float32)
                                        for _ in range(20)])
                        run = c_models.run_on_host(cm, x, opt="-O1", extra_flags=SANITIZE)
                        np.testing.assert_array_equal(run.outputs, cm.reference(x))

    def test_odl_labels(self):
        odl = get_builder_module("ce_odl_mlp")
        for combo in (dict(), dict(optimizer="adam", batch_size=4), dict(hidden_layers=0, trainable="last")):
            with self.subTest(**combo):
                cm = odl.build_c_model(dict(SMALL_DATA, pretrain_epochs=1, **combo), "h", self.tmp)
                x = cm.sample_pool[:12].copy()
                x[:6, -1] = [np.nan, -5, 1e9, 9.7, -np.inf, np.inf]
                run = c_models.run_on_host(cm, x, opt="-O1", extra_flags=SANITIZE)
                self.assertTrue(np.isfinite(run.outputs[:6]).all())


class BoardIntegration(unittest.TestCase):
    """Build dos modelos C nas placas (só o que dá para checar sem compilar o firmware)."""

    def test_nordic_c_model_conf(self):
        conf = (REPO_ROOT / "cpp-project/nrf52840-tflite-test/c_model.conf").read_text()
        for line in ("CONFIG_FPU=y", "CONFIG_REQUIRES_FULL_LIBCPP=y"):
            self.assertIn(line, conf)
        self.assertNotIn("TENSORFLOW", conf.replace("without TFLM", ""))
        cmake = (REPO_ROOT / "cpp-project/nrf52840-tflite-test/CMakeLists.txt").read_text()
        self.assertIn('BALAS_NORDIC_MODEL_KIND STREQUAL "c"', cmake)
        self.assertIn("CModel/model.cpp", cmake)

    def test_stm32_c_backend(self):
        cmake = (REPO_ROOT / "cpp-project/stm32-tflite-test/CMakeLists.txt").read_text()
        self.assertIn('BALAS_STM32_MODEL_BACKEND STREQUAL "c"', cmake)
        self.assertIn("Core/CModel/model.cpp", cmake)

    def test_compile_sh_switches_on_model_kind(self):
        text = (REPO_ROOT / "compile.sh").read_text()
        self.assertIn('BALAS_STM32_MODEL_BACKEND=c', text)
        self.assertIn('-DBALAS_NORDIC_MODEL_KIND=c', text)
        self.assertIn('c_model.conf', text)

    def test_board_dirs(self):
        for target, rel in c_models.BOARD_C_MODEL_DIRS.items():
            with self.subTest(target=target):
                self.assertTrue((REPO_ROOT / rel).parent.is_dir())

    def test_model_h_interface(self):
        """MyModel do modelo C tem a interface que os três main_model.cpp chamam."""
        header = c_models.model_h("x", 3, 2, 10, "doc")
        for member in ("read_input()", "invoke()", "get_output(ModelOutput &output)", "get_output_size()",
                       "get_input_size()", "is_ready()"):
            self.assertIn(member, header)

    def test_arm_compiler_search(self):
        """Sem arm-none-eabi-g++ no PATH, usa o GCC do NCS ou do MCUXpresso; sem nenhum, build_failure claro."""
        import glob

        with mock.patch.dict(os.environ, {"PATH": "/nonexistent", "BALAS_ARM_GXX": ""}):
            found = c_models.find_arm_gxx()
            ncs = glob.glob(os.path.expanduser(c_models._ARM_GXX_GLOBS[0]))
            if ncs:
                self.assertIsNotNone(found)
                self.assertTrue(found[0].endswith("g++") and found[1].endswith("size"))
        from python_scripts.run_continuous_experiment import build_c_model_step

        fake = mock.Mock()
        fake.build_c_model.return_value = c_models.CModel("ce_x", 2, 2, 1, "", "", "", {}, None)
        with mock.patch.object(c_models, "find_arm_gxx", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "BALAS_ARM_GXX"):
                build_c_model_step(fake, {}, "v", Path("."), {"input_shape": (2,), "num_classes": 2})

    def test_hardware_adapter_selects_c_build(self):
        from python_scripts.dse.hardware import HardwareAdapter

        with mock.patch.dict(os.environ, {"BALAS_STM32_MODEL_BACKEND": "stedgeai", "BALAS_STM32_ENABLE_MODEL": "ON"}):
            adapter = HardwareAdapter(target="stm32")
            adapter.check_supported(c_models.MODEL_FORMAT)  # modelo C não depende do stedgeai
            with self.assertRaises(RuntimeError):
                adapter.check_supported("tflite")
        with mock.patch.dict(os.environ, {"BALAS_STM32_ENABLE_MODEL": "OFF"}):
            with self.assertRaises(RuntimeError):
                HardwareAdapter(target="stm32").check_supported(c_models.MODEL_FORMAT)


@unittest.skipUnless(HAS_SKLEARN and HAS_GXX, "precisa de scikit-learn e g++")
class DryRunEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _run(self, name, iterations, samples):
        import python_scripts.run_continuous_experiment as rce

        toml = (CONFIGS / f"{name}.toml").read_text()
        toml = toml.replace('"artifacts/{target}/', f'"{self.tmp}/{{target}}/')
        toml = toml.replace("data_samples = [20000]", "data_samples = [3000]")
        path = self.tmp / f"{name}.toml"
        path.write_text(toml)
        argv = ["rce", "--config-toml", str(path), "--max-iterations", str(iterations), "--dry-run",
                "--profiling-samples", str(samples), "--target", "nordic"]
        with mock.patch.object(sys, "argv", argv):
            rce.main()
        csv_path = next((self.tmp / "dryrun").glob("*.csv"))
        with csv_path.open() as f:
            rows = list(csv.DictReader(f))
        mapping = json.loads(next((self.tmp / "dryrun").glob("*_map.json")).read_text())
        return rows, mapping

    def test_random_forest_reference(self):
        rows, mapping = self._run("ce_random_forest_reference", 1, 4)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["error"], "")
        entry = mapping[row["hash_id"]]
        self.assertEqual(entry["model_format"], c_models.MODEL_FORMAT)
        self.assertEqual(entry["timing_repeats"], 100)
        self.assertEqual(int(row["params"]), entry["c_model_metrics"]["params"])
        self.assertEqual(len(entry["durations_us"]), 4)
        self.assertTrue(all(0 < d < 100 for d in entry["durations_us"]), "tempo por inferência (já dividido)")

    def test_odl_dse_rows(self):
        rows, mapping = self._run("ce_odl_mlp", 3, 3)
        self.assertEqual(len(rows), 3)
        for row in rows:
            with self.subTest(row=row["hash_id"]):
                self.assertEqual(row["error"], "")
                metrics = mapping[row["hash_id"]]["c_model_metrics"]
                self.assertEqual(int(row["macs"]), metrics["macs"])
                self.assertIn("accuracy_after_updates", metrics)
                self.assertEqual(int(row["arena_estimated"]), metrics["memory"]["total_ram"])


TON_IOT_COLUMNS = (
    "ts src_ip src_port dst_ip dst_port proto service duration src_bytes dst_bytes conn_state "
    "missed_bytes src_pkts src_ip_bytes dst_pkts dst_ip_bytes dns_query dns_qclass dns_qtype "
    "dns_rcode dns_AA dns_RD dns_RA dns_rejected ssl_version ssl_cipher ssl_resumed ssl_established "
    "ssl_subject ssl_issuer http_trans_depth http_method http_uri http_version http_request_body_len "
    "http_response_body_len http_status_code http_user_agent http_orig_mime_types http_resp_mime_types "
    "weird_name weird_addl weird_notice label type"
).split()
TON_IOT_TEXT = {"proto": ["tcp", "udp", "icmp"], "service": ["-", "dns", "http"], "conn_state": ["S0", "SF", "REJ"],
                "dns_query": ["-", "a.com", "b.org"], "dns_AA": ["-", "T", "F"], "dns_RD": ["-", "T", "F"],
                "dns_RA": ["-", "T", "F"], "dns_rejected": ["-", "T", "F"], "ssl_version": ["-", "TLSv12"],
                "ssl_cipher": ["-", "AES"], "ssl_resumed": ["-", "T", "F"], "ssl_established": ["-", "T", "F"],
                "ssl_subject": ["-", "CN=x"], "ssl_issuer": ["-", "CN=y"], "http_trans_depth": ["-", "1"],
                "http_method": ["-", "GET", "POST"], "http_uri": ["-", "/", "/a"], "http_version": ["-", "1.1"],
                "http_user_agent": ["-", "curl"], "http_orig_mime_types": ["-", "text/html"],
                "http_resp_mime_types": ["-", "text/html"], "weird_name": ["-", "bad_TCP"], "weird_addl": ["-", "x"],
                "weird_notice": ["-", "F"]}


@unittest.skipUnless(HAS_SKLEARN and HAS_GXX, "precisa de scikit-learn e g++")
class TonIotPath(unittest.TestCase):
    """dataset = "ton_iot" com um CSV falso no formato do train_test_network.csv."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        rng = np.random.default_rng(0)
        n = 600
        types = rng.choice(["normal", "ddos", "scanning", "xss"], size=n, p=[0.6, 0.2, 0.1, 0.1])
        data = {}
        for col in TON_IOT_COLUMNS:
            if col in TON_IOT_TEXT:
                data[col] = rng.choice(TON_IOT_TEXT[col], size=n)
            elif col in ("src_ip", "dst_ip"):
                data[col] = [f"192.168.1.{i % 250}" for i in range(n)]
            elif col == "type":
                data[col] = types
            elif col == "label":
                data[col] = (types != "normal").astype(int)
            else:
                data[col] = rng.integers(0, 5000, size=n) + (types == "ddos") * 3000
        cls.csv = cls.tmp / "train_test_network.csv"
        with cls.csv.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(TON_IOT_COLUMNS)
            writer.writerows(zip(*(data[c] for c in TON_IOT_COLUMNS)))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_loader_shape_and_scaling(self):
        from python_scripts.dse import ce_datasets

        data = ce_datasets.load_ton_iot(self.csv, "type", 0, 0.25, 72)
        self.assertEqual(data.n_features, ce_datasets.TON_IOT_FEATURES)
        self.assertEqual(data.n_classes, 4)
        for x in (data.x_train, data.x_test):
            self.assertEqual(x.dtype, np.float32)
            self.assertGreaterEqual(float(x.min()), 0.0)
            self.assertLessEqual(float(x.max()), 1.0)
        binary = ce_datasets.load_ton_iot(self.csv, "label", 0, 0.25, 72)
        self.assertEqual(binary.n_classes, 2)

    def test_builders_take_the_shape_from_the_csv(self):
        from python_scripts.dse import ce_datasets

        with mock.patch.object(ce_datasets, "TON_IOT_CSV", self.csv):
            for name in ("ce_random_forest", "ce_odl_mlp"):
                with self.subTest(builder=name):
                    builder = get_builder_module(name)
                    # num_features/num_classes do TOML não valem para o CSV real.
                    cfg = {"dataset": "ton_iot", "num_features": 7, "num_classes": 3, "pretrain_epochs": 1}
                    cm = builder.build_c_model(cfg, "ton", self.tmp)
                    expected_inputs = 40 + (1 if name == "ce_odl_mlp" else 0)
                    self.assertEqual(cm.n_inputs, expected_inputs)
                    self.assertEqual(cm.n_outputs, 4)
                    self.assertTrue(cm.metrics["dataset"].startswith("ton_iot") if "dataset" in cm.metrics else True)
                    run = c_models.run_on_host(cm, cm.sample_pool[:20])
                    self.assertEqual(run.outputs.shape, (20, 4))

    def test_missing_csv_points_to_the_guide(self):
        from python_scripts.dse import ce_datasets

        with mock.patch.object(ce_datasets, "TON_IOT_CSV", self.tmp / "nao_existe.csv"):
            with self.assertRaises(FileNotFoundError) as ctx:
                get_builder_module("ce_random_forest").build_c_model({"dataset": "ton_iot"}, "x", self.tmp)
        self.assertIn("guia-download-ton-iot.md", str(ctx.exception))


class ProfilingSamples(unittest.TestCase):
    def _cmodel(self, builder, pool):
        return c_models.CModel(builder=builder, n_inputs=pool.shape[1], n_outputs=2, timing_repeats=1,
                               model_h="", model_cpp="", data_h="", metrics={}, sample_pool=pool)

    def test_odl_stream_is_sequential(self):
        from python_scripts.run_continuous_experiment import make_c_profiling_samples

        pool = np.arange(100 * 3, dtype=np.float32).reshape(100, 3)
        samples = make_c_profiling_samples(self._cmodel("ce_odl_mlp", pool), 10, seed=5)
        starts = [int(s[0]) // 3 for s in samples]
        self.assertEqual(starts, list(range(starts[0], starts[0] + 10)))

    def test_rf_samples_come_from_pool(self):
        from python_scripts.run_continuous_experiment import make_c_profiling_samples

        pool = np.random.default_rng(0).uniform(0, 1, (20, 4)).astype(np.float32)
        samples = make_c_profiling_samples(self._cmodel("ce_random_forest", pool), 8, seed=1)
        for s in samples:
            self.assertTrue(any(np.array_equal(s, row) for row in pool))


if __name__ == "__main__":
    unittest.main()
