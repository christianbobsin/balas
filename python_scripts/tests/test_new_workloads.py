"""
Testes dos novos workloads (fase 1, modelos de referência): har01, ecg01,
vib01, pvf01 e od01 (PLANO_NOVOS_WORKLOADS_BALAS.md, Tarefa 6).

Confere, para cada modelo, entrada, saída, parâmetros, MACs e operadores do
.tflite gerado a partir do TOML em configs/new_workloads/, além da regressão
dos MACs dos quatro modelos MLPerf Tiny existentes.
"""

import os
import shutil
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

os.environ["TF_CPP_MIN_LOG_LEVEL"] = "3"
import tensorflow as tf

from python_scripts.arena_estimator.estimator import estimate_tensor_arena_size
from python_scripts.code_generator.resolver_map import resolver_map
from python_scripts.dse import boards
from python_scripts.dse.builders import get_builder_module, validate_grid
from python_scripts.dse.config_loader import load_dse_config
from python_scripts.dse.tflite_inspect import inspect_tflite
from python_scripts.mac_calculator.mac_calculator import count_macs

NEW_CONFIGS = REPO_ROOT / "configs" / "new_workloads"

# Números de aceite da Seção 7 do plano.
EXPECTED = {
    "har01": {
        "benchmark": "human_activity",
        "input": [1, 128, 1, 9],
        "output": [1, 6],
        "params": 9926,
        "macs": 452992,
        "ops": {"CONV_2D": 3, "MAX_POOL_2D": 2, "AVERAGE_POOL_2D": 1,
                "FULLY_CONNECTED": 1, "SOFTMAX": 1},
    },
    "ecg01": {
        "benchmark": "ecg_classification",
        "input": [1, 256, 1],
        "output": [1, 5],
        "params": 4713,
        "macs": 86096,
        "ops": {"RESHAPE": 9, "FULLY_CONNECTED": 14, "TRANSPOSE": 8, "BATCH_MATMUL": 4,
                "MUL": 6, "SOFTMAX": 3, "ADD": 4, "MEAN": 1},
    },
    "vib01": {
        "benchmark": "vibration_anomaly",
        "input": [1, 512],
        "output": [1, 512],
        "params": 232968,
        "macs": 231424,
        "ops": {"FULLY_CONNECTED": 10},
    },
    "pvf01": {
        "benchmark": "pv_forecasting",
        "input": [1, 96, 4],
        "output": [1, 4],
        "params": 4941,
        "macs": 442496,
        # Só esses três: qualquer outro operador indica que a LSTM não foi fundida.
        "ops": {"UNIDIRECTIONAL_SEQUENCE_LSTM": 1, "STRIDED_SLICE": 1, "FULLY_CONNECTED": 1},
    },
    "od01": {
        "benchmark": "object_detection",
        "input": [1, 88, 88, 3],
        "output": [1, 176],
        "params": 509330,
        "macs": 29178880,
        "ops": {"CONV_2D": 10, "MAX_POOL_2D": 5, "RESHAPE": 1, "FULLY_CONNECTED": 2},
    },
}

# MACs dos quatro modelos de referência existentes (Tarefa 1): não podem mudar.
LEGACY_MACS = {
    "anomaly_detection": 264192,
    "keyword_spotting": 2656768,
    "cifar_ten": 12501632,
    "visual_wake_words": 7489664,
}


class TestNewWorkloads(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = Path(tempfile.mkdtemp(prefix="balas_new_workloads_tests_"))
        cls._cache = {}
        print(f"\n📂 Diretório temporário de testes: {cls.tmp_dir}")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)
        print("🧹 Limpeza concluída do diretório temporário.")

    # -----------------------------------------------------------------------
    # Utilitários
    # -----------------------------------------------------------------------
    @staticmethod
    def _load(model_id):
        path = NEW_CONFIGS / f"{model_id}_reference.toml"
        assert path.exists(), f"Arquivo não encontrado: {path}"
        return load_dse_config(str(path), target="dryrun")

    def _build(self, model_id, suffix=""):
        cfg = self._load(model_id)
        builder = get_builder_module(cfg["benchmark"])
        # Mesma configuração que o laço do balas monta a partir do grid (1 valor por chave).
        config = {key: values[0] for key, values in cfg["grid"].items()}
        return builder.build_and_quantize_model(
            config,
            f"{model_id}_reference{suffix}",
            self.tmp_dir,
            input_shape=cfg["input_shape"],
            num_classes=cfg["num_classes"],
        )

    def _built(self, model_id):
        """Gera o .tflite uma vez por modelo e reaproveita entre os testes."""
        if model_id not in self._cache:
            self._cache[model_id] = self._build(model_id)
        return self._cache[model_id]

    # -----------------------------------------------------------------------
    # 1. Regressão dos MACs dos modelos existentes
    # -----------------------------------------------------------------------
    def test_01_legacy_macs_unchanged(self):
        for benchmark, expected in LEGACY_MACS.items():
            with self.subTest(benchmark=benchmark):
                builder = get_builder_module(benchmark)
                tflite = builder.build_and_quantize_model({}, f"{benchmark}_macs_regression", self.tmp_dir)
                self.assertEqual(count_macs(str(tflite)), expected)

    # -----------------------------------------------------------------------
    # 2. Um teste por modelo novo
    # -----------------------------------------------------------------------
    def _check_model(self, model_id):
        exp = EXPECTED[model_id]
        cfg = self._load(model_id)
        self.assertEqual(cfg["benchmark"], exp["benchmark"])
        tflite = self._built(model_id)

        interp = tf.lite.Interpreter(
            model_path=str(tflite),
            experimental_op_resolver_type=tf.lite.experimental.OpResolverType.BUILTIN_WITHOUT_DEFAULT_DELEGATES,
        )
        interp.allocate_tensors()
        in_det = interp.get_input_details()[0]
        out_det = interp.get_output_details()[0]
        self.assertEqual(in_det["shape"].tolist(), exp["input"])
        self.assertEqual(out_det["shape"].tolist(), exp["output"])
        self.assertEqual(in_det["dtype"].__name__, "int8")
        self.assertEqual(out_det["dtype"].__name__, "int8")

        info = inspect_tflite(tflite)
        self.assertEqual(info["params"], exp["params"], "parâmetros do .tflite")
        self.assertEqual(count_macs(str(tflite)), exp["macs"], "MACs")
        self.assertEqual(dict(Counter(info["ops"])), exp["ops"], f"operadores: {info['ops']}")

    def test_02_har01(self):
        self._check_model("har01")

    def test_03_ecg01(self):
        self._check_model("ecg01")

    def test_04_vib01(self):
        self._check_model("vib01")

    def test_05_pvf01(self):
        # A contagem exata de operadores é o que garante que a LSTM foi fundida.
        self._check_model("pvf01")

    def test_06_od01(self):
        self._check_model("od01")

    # -----------------------------------------------------------------------
    # 3. Grid sem avisos
    # -----------------------------------------------------------------------
    def test_07_grid_without_warnings(self):
        for model_id in EXPECTED:
            with self.subTest(model=model_id):
                cfg = self._load(model_id)
                builder = get_builder_module(cfg["benchmark"])
                self.assertEqual(validate_grid(builder, cfg["grid"]), [])

    # -----------------------------------------------------------------------
    # 4. Todos os operadores estão no resolver do gerador de código
    # -----------------------------------------------------------------------
    def test_08_ops_in_resolver(self):
        for model_id in EXPECTED:
            with self.subTest(model=model_id):
                ops = set(inspect_tflite(self._built(model_id))["ops"])
                missing = sorted(ops - set(resolver_map))
                self.assertEqual(missing, [], f"operadores fora do resolver_map: {missing}")

    # -----------------------------------------------------------------------
    # 5. Determinismo
    # -----------------------------------------------------------------------
    @staticmethod
    def _without_orphan_buffers(data: bytes) -> bytes:
        """Reempacota o .tflite apagando o conteúdo dos buffers que nenhum tensor usa."""
        import flatbuffers
        from tensorflow.lite.python import schema_py_generated as schema

        model = schema.ModelT.InitFromObj(schema.Model.GetRootAsModel(data, 0))
        used = {t.buffer for g in model.subgraphs for t in g.tensors}
        used |= {m.buffer for m in (model.metadata or [])}
        for index, buffer in enumerate(model.buffers):
            if index not in used:
                buffer.data = None
        builder = flatbuffers.Builder(0)
        builder.Finish(model.Pack(builder), file_identifier=b"TFL3")
        return bytes(builder.Output())

    def test_09_deterministic(self):
        for model_id in EXPECTED:
            with self.subTest(model=model_id):
                first = self._built(model_id).read_bytes()
                second = self._build(model_id, suffix="_again").read_bytes()
                if model_id == "pvf01":
                    # Desvio conhecido do TF 2.21: o conversor deixa no .tflite da
                    # LSTM um buffer órfão (sobra do estado inicial, que virou tensor
                    # variável) cujo conteúdo muda entre conversões no mesmo processo.
                    # Nenhum tensor o referencia; fora dele, os arquivos são idênticos.
                    self.assertEqual(
                        self._without_orphan_buffers(first),
                        self._without_orphan_buffers(second),
                        "dois builds geraram .tflite diferentes (fora dos buffers órfãos)",
                    )
                else:
                    self.assertEqual(first, second, "dois builds geraram .tflite diferentes")

    # -----------------------------------------------------------------------
    # 6. od01: cabe (pela estimativa) na NXP e na Nordic, não na STM32
    # -----------------------------------------------------------------------
    # Antes da leitura da entrada em blocos (firmware do Melchior, 02/12), o
    # buffer float32 da entrada (88x88x3x4 = 93 KB) contava na RAM e o od01 não
    # cabia em nenhuma placa. Sem ele, só a arena (~171 KB) conta: passa na NXP
    # e na Nordic e estoura os 118 KB livres da STM32. É estimativa; a placa
    # ainda precisa confirmar.
    OD01_FITS = {"nxp": True, "stm32": False, "nordic": True}

    # -----------------------------------------------------------------------
    # 7. Arena estimada
    # -----------------------------------------------------------------------
    # pvf01: 5.168 B do grafo + 2.224 B da LSTM (S = 32, B = 1):
    #   OpData 912 + kernel sums 8 x 128 + scratch 3 x 64 + estado 32 + 64.
    # Com 5.168 B o pvf01 travava na NXP; com 10.336 B rodava (04/12/2026); com
    # os 7.392 B estimados roda, ~22,18 ms por inferência (07/12/2026).
    # ecg01: era 10.864 B e não alocava na NXP (o mínimo medido fica entre
    # 12.672 e 13.312 B). Agora soma o pico do planejamento de memória do TFLM
    # (86 tensores) e as cópias dos 4 BATCH_MATMUL (1.216 B): 14.592 B, que roda
    # pelo fluxo normal, ~9,39 ms por inferência (07/12/2026). vib01 sobe 560 B
    # pelo mesmo pico do planejamento (já rodava com menos; fica mais folgado).
    EXPECTED_ARENA = {"har01": 6592, "ecg01": 14592, "vib01": 16032, "pvf01": 7392, "od01": 170880}

    def test_11_arena_estimate(self):
        from python_scripts.dse.builders._graph import lstm_arena_bytes

        self.assertEqual(lstm_arena_bytes(1, 32), 2224)
        for model_id, expected in self.EXPECTED_ARENA.items():
            with self.subTest(model=model_id):
                tflite = self._built(model_id)
                info = inspect_tflite(tflite)
                self.assertEqual(info["lstm_extra_bytes"], 2224 if model_id == "pvf01" else 0)
                self.assertEqual(info["batch_matmul_extra_bytes"], 1216 if model_id == "ecg01" else 0)
                self.assertEqual(estimate_tensor_arena_size(str(tflite)), expected)

    # -----------------------------------------------------------------------
    # 8. ecg01: Dense por canal, fora do caminho do bug do CMSIS-NN
    # -----------------------------------------------------------------------
    def test_12_ecg01_dense_per_channel(self):
        """Nenhuma FULLY_CONNECTED do ecg01 pode cair no caminho que aborta na NXP.

        O caminho é: saída com mais de 2 dimensões, profundidade múltipla de 4 e
        peso quantizado por tensor (ver ecg_classification.build_and_quantize_model).
        """
        interp = tf.lite.Interpreter(
            model_path=str(self._built("ecg01")),
            experimental_op_resolver_type=tf.lite.experimental.OpResolverType.BUILTIN_WITHOUT_DEFAULT_DELEGATES,
        )
        interp.allocate_tensors()
        tensors = {t["index"]: t for t in interp.get_tensor_details()}
        fully_connected = [op for op in interp._get_ops_details() if op["op_name"] == "FULLY_CONNECTED"]
        self.assertEqual(len(fully_connected), 14)
        for op in fully_connected:
            weights = tensors[op["inputs"][1]]
            output = tensors[op["outputs"][0]]
            with self.subTest(weights=weights["name"]):
                self.assertEqual(
                    len(weights["quantization_parameters"]["scales"]), weights["shape"][0],
                    "peso da Dense deveria ter uma escala por neurônio de saída",
                )
                buggy = (
                    len(output["shape"]) > 2
                    and weights["shape"][-1] % 4 == 0
                    and len(weights["quantization_parameters"]["scales"]) <= 1
                )
                self.assertFalse(buggy)

    def test_10_od01_board_fit(self):
        tflite = self._built("od01")
        info = inspect_tflite(tflite)
        arena = estimate_tensor_arena_size(str(tflite))
        for target, board in boards.BOARDS.items():
            with self.subTest(board=target):
                result = boards.fits(board, info["tflite_bytes"], arena)
                self.assertEqual(result["fits"], self.OD01_FITS[target], f"od01 em {target}: {result}")


# ===========================================================================
# Fase 2: espaços de busca do pvf01 (LSTM) e do ecg01 (transformer)
# ===========================================================================
DSE_TOMLS = {"pvf01": REPO_ROOT / "configs" / "pvf01.toml", "ecg01": REPO_ROOT / "configs" / "ecg01.toml"}


class TestNewWorkloadSpaces(unittest.TestCase):
    """Custo analítico, canonicalização e sorteio dos dois espaços novos (sem placa)."""

    # Um config de cada canto do espaço; MACs analíticos têm de bater com o .tflite.
    COST_CASES = {
        "pvf01": [
            {"window": 48, "lstm_layers": 2, "lstm_units_1": 8, "lstm_units_2": 64,
             "head_units": 16, "activation": "hard_swish"},
            {"window": 192, "lstm_layers": 1, "lstm_units_1": 12, "head_units": 32,
             "activation": "leaky_relu", "leaky_slope": 0.3},
        ],
        "ecg01": [
            {"patch_len": 8, "d_model": 12, "num_blocks": 3, "num_heads": 4, "key_dim": 16,
             "ffn_mult": 4, "activation": "tanh"},
            {"patch_len": 32, "d_model": 8, "num_blocks": 1, "num_heads": 1, "key_dim": 4,
             "ffn_mult": 1, "activation": "relu6"},
        ],
    }

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = Path(tempfile.mkdtemp(prefix="balas_new_spaces_tests_"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)

    def _cfg(self, model_id):
        cfg = load_dse_config(str(DSE_TOMLS[model_id]), target="nxp")
        return cfg, get_builder_module(cfg["benchmark"])

    def test_grids_valid_and_reference_cost(self):
        for model_id, macs in (("pvf01", 442496), ("ecg01", 86096)):
            with self.subTest(model=model_id):
                cfg, builder = self._cfg(model_id)
                self.assertEqual(validate_grid(builder, cfg["grid"]), [])
                self.assertEqual(builder.estimate_cost({}, cfg["input_shape"], cfg["num_classes"])["macs"], macs)

    def test_analytic_macs_match_tflite(self):
        for model_id, cases in self.COST_CASES.items():
            cfg, builder = self._cfg(model_id)
            for i, config in enumerate(cases):
                with self.subTest(model=model_id, config=config):
                    est = builder.estimate_cost(config, cfg["input_shape"], cfg["num_classes"])
                    tflite = builder.build_and_quantize_model(
                        config, f"{model_id}_cost_{i}", self.tmp_dir,
                        input_shape=cfg["input_shape"], num_classes=cfg["num_classes"])
                    self.assertEqual(count_macs(str(tflite)), est["macs"])
                    # O .tflite conta também constantes de forma e os tensores de estado.
                    self.assertAlmostEqual(inspect_tflite(tflite)["params"] / est["params"], 1.0, delta=0.05)

    def test_stacked_lstm_is_fused(self):
        cfg, builder = self._cfg("pvf01")
        tflite = builder.build_and_quantize_model(
            self.COST_CASES["pvf01"][0], "pvf01_stacked", self.tmp_dir,
            input_shape=cfg["input_shape"], num_classes=cfg["num_classes"])
        ops = Counter(inspect_tflite(tflite)["ops"])
        self.assertEqual(ops["UNIDIRECTIONAL_SEQUENCE_LSTM"], 2)
        self.assertEqual(ops["HARD_SWISH"], 1)

    def test_canonicalize_inactive_keys(self):
        _, pvf = self._cfg("pvf01")
        c = pvf.canonicalize({"lstm_layers": 1, "lstm_units_2": 64, "head_units": 0,
                              "activation": "tanh", "leaky_slope": 0.3})
        self.assertIsNone(c["lstm_units_2"])
        self.assertIsNone(c["activation"])
        self.assertIsNone(c["leaky_slope"])
        _, ecg = self._cfg("ecg01")
        self.assertIsNone(ecg.canonicalize({"activation": "relu", "leaky_slope": 0.1})["leaky_slope"])

    def test_sampler_is_centered_on_reference(self):
        """Os primeiros ~2.200 modelos sorteados respeitam o filtro e ficam em volta da referência."""
        from python_scripts.dse.sampling import reference_cost, sample_config

        for model_id, seeds in (("pvf01", 50000), ("ecg01", 2700)):
            with self.subTest(model=model_id):
                cfg, builder = self._cfg(model_id)
                ref = reference_cost(cfg, builder)
                seen = {}
                for it in range(seeds):
                    s = sample_config(cfg, builder, cfg["base_seed"] + it)
                    seen.setdefault(s.hash_id, s)
                ratios = sorted(s.cost["macs"] / ref["macs"] for s in seen.values())
                for s in seen.values():
                    self.assertTrue(0.3 <= s.cost["params"] / ref["params"] <= 3.5)
                if model_id == "pvf01":
                    self.assertEqual(len(seen), 2244)  # o espaço inteiro
                else:
                    self.assertGreater(len(seen), 2000)
                median = ratios[len(ratios) // 2]
                below = sum(r < 1 for r in ratios) / len(ratios)
                self.assertTrue(0.8 <= median <= 1.5, f"mediana de MACs/ref = {median:.2f}")
                self.assertGreater(below, 0.35, f"só {below:.0%} menores que a referência")


if __name__ == "__main__":
    unittest.main()
