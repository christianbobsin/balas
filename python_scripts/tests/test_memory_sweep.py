"""Testes das partes puras do python_scripts/memory_sweep.py (sem TF, sem QEMU)."""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from python_scripts import memory_sweep as ms  # noqa: E402


def _ok_tflite(**extra):
    record = {"iteration": 0, "hash": "h", "status": "ok", "kind": "tflite", "arena_pipeline": 30000,
              "arena_liveness": 29000, "tflite_bytes": 1000, "ops": ["CONV_2D"], "unmapped_ops": [],
              "host_invoke": "ok", "fits": {"nordic": None, "stm32": None, "nxp": None}}
    record.update(extra)
    return record


class Classify(unittest.TestCase):
    def test_pipeline_arena_below_probe_minimum_is_a_failure(self):
        record = _ok_tflite(probe={"status": "ok", "min": 31000, "pipeline_ok": 0, "invoke": 0, "stack_used": 1400})
        failures, _ = ms.classify(record, 4096)
        self.assertEqual(failures, ["arena_do_pipeline_menor_que_a_minima"])

    def test_healthy_model_has_no_failure(self):
        record = _ok_tflite(probe={"status": "ok", "min": 28000, "pipeline_ok": 1, "invoke": 0, "stack_used": 1400})
        self.assertEqual(ms.classify(record, 4096), ([], []))

    def test_stack_limit_is_the_nordic_main_stack(self):
        record = _ok_tflite(probe={"status": "ok", "min": 1, "pipeline_ok": 1, "invoke": 0, "stack_used": 5000})
        self.assertIn("pilha_acima_da_main_da_nordic", ms.classify(record, 4096)[0])
        record["probe"]["stack_used"] = 3500
        self.assertEqual(ms.classify(record, 4096), ([], ["pilha_acima_de_75%_da_main_da_nordic"]))

    def test_tflm_abort_below_minimum_is_a_warning(self):
        record = _ok_tflite(probe={"status": "ok", "min": 16076, "pipeline_ok": 1, "invoke": 0, "stack_used": 1264,
                                   "aborts": 1})
        self.assertEqual(ms.classify(record, 8192), ([], ["tflm_trava_com_arena_insuficiente"]))
        record["probe"].update(aborts=0, faults=2)  # bus fault no Prepare da LSTM
        self.assertEqual(ms.classify(record, 8192), ([], ["tflm_trava_com_arena_insuficiente"]))

    def test_other_failures(self):
        cases = {
            "invoke_falhou_na_sonda": _ok_tflite(probe={"status": "ok", "min": 1, "pipeline_ok": 1, "invoke": 1}),
            "sonda_no_output": _ok_tflite(probe={"status": "no_output"}),
            "sonda_probe_error": _ok_tflite(probe={"status": "probe_error", "error": "x"}),
            "op_sem_resolver_map": _ok_tflite(unmapped_ops=["FOO"]),
            "invoke_no_pc_falhou": _ok_tflite(host_invoke="RuntimeError: x"),
            "build_failure": {"iteration": 0, "status": "build_failure"},
            "c_diferente_da_referencia": {"iteration": 0, "status": "ok", "kind": "c", "host_check": "difere",
                                          "ram_est": 10, "ram_arm": 10},
        }
        for expected, record in cases.items():
            with self.subTest(expected=expected):
                self.assertIn(expected, ms.classify(record, 4096)[0])

    def test_arena_over_probe_max_fails_only_if_some_board_would_take_it(self):
        record = _ok_tflite(probe={"status": "alloc_fail_at_max"})
        self.assertIn("arena_maior_que_o_maximo_da_sonda", ms.classify(record, 4096)[0])
        record["fits"] = {"nordic": "RAM", "stm32": "RAM", "nxp": "RAM"}
        self.assertEqual(ms.classify(record, 4096), ([], ["arena_maior_que_o_maximo_da_sonda"]))

    def test_c_rounding_difference_is_a_warning(self):
        record = {"iteration": 0, "status": "ok", "kind": "c", "host_check": "ok_com_arredondamento",
                  "ram_est": 10, "ram_arm": 10}
        self.assertEqual(ms.classify(record, 4096), ([], ["c_difere_da_referencia_só_no_arredondamento"]))

    def test_c_model_underestimate_is_a_warning(self):
        record = {"iteration": 0, "status": "ok", "kind": "c", "host_check": "ok", "ram_est": 9, "ram_arm": 10,
                  "flash_est": 100, "flash_arm": 90}
        self.assertEqual(ms.classify(record, 4096), ([], ["ram_subestimada_pelo_estimate_cost"]))


@unittest.skipUnless(importlib.util.find_spec("python_scripts.dse.c_models"), "branch sem modelos C")
class OdlHostCheck(unittest.TestCase):
    """_c_host_check: bug de lógica falha; arredondamento amplificado pelo treino vira aviso."""

    N = 64

    def _check(self, c_out, ref_out, order_out):
        """order_out: a referência que soma na ordem do C ("sequential")."""
        from unittest import mock

        import numpy as np

        class Ref:
            def __init__(self, rows):
                self.rows, self.i = rows, 0

            def step(self, x, label):
                self.i += 1
                return self.rows[self.i - 1]

        class Model:
            sample_pool = np.zeros((self.N, 3), dtype=np.float32)

            @staticmethod
            def reference_factory(dtype=np.float32, accumulate=None):
                return Ref(ref_out if accumulate is None else order_out)

        ms._W["tmp"] = Path(tempfile.mkdtemp())
        run = mock.Mock(outputs=np.asarray(c_out, dtype=np.float32))
        with mock.patch("python_scripts.dse.c_models.run_on_host", return_value=run):
            return ms._c_host_check(Model())

    def _rows(self, start=None, value=0.0):
        import numpy as np

        rows = np.tile(np.array([0.7, 0.3], dtype=np.float32), (self.N, 1))
        if start is not None:
            rows[start:, 0] += value
        return rows

    def test_ill_conditioned_training_is_a_warning(self):
        # memory_sweep it2605 (Adam, lr 0,03, batch 1): o C bate bit a bit com a
        # referência na ordem dele e fica a 0,165 da numpy.
        verdict, err = self._check(self._rows(1, 0.165), self._rows(), self._rows(1, 0.165))
        self.assertTrue(verdict.startswith(ms.MAL_CONDICIONADO), verdict)
        self.assertAlmostEqual(err, 0.165, places=5)
        record = {"kind": "c", "status": "ok", "host_check": verdict, "fits": {}}
        self.assertEqual(ms.classify(record, 8192)[0], [])
        self.assertIn("treino_mal_condicionado_em_float32", ms.classify(record, 8192)[1])

    def test_mild_amplification_is_rounding(self):
        verdict, _ = self._check(self._rows(40, 3e-4), self._rows(), self._rows(40, 3e-4))
        self.assertEqual(verdict, "ok_com_arredondamento")

    def test_logic_bug_fails(self):
        # O C não bate nem com a referência na ordem dele.
        verdict, _ = self._check(self._rows(1, 0.05), self._rows(), self._rows(20, 0.02))
        self.assertTrue(verdict.startswith("erro máximo"), verdict)

    def test_small_logic_bug_fails_even_if_close_to_numpy(self):
        verdict, _ = self._check(self._rows(10, 5e-5), self._rows(), self._rows())
        self.assertTrue(verdict.startswith("erro máximo"), verdict)

    def test_small_difference_is_ok(self):
        # Até 1e-4 da numpy, se bate com a referência na ordem do C.
        self.assertEqual(self._check(self._rows(10, 5e-5), self._rows(), self._rows(10, 5e-5))[0], "ok")

    def test_nan_in_the_c_order_reference_fails(self):
        import numpy as np

        verdict, _ = self._check(self._rows(), self._rows(), self._rows(3, np.nan))
        self.assertTrue(verdict.startswith("erro máximo"), verdict)


class Batches(unittest.TestCase):
    def test_batches_respect_count_and_bytes(self):
        records = [{"tflite_bytes": 400} for _ in range(10)]
        self.assertEqual([len(b) for b in ms.make_batches(records, 4, 10_000)], [4, 4, 2])
        self.assertEqual([len(b) for b in ms.make_batches(records, 100, 1000)], [2, 2, 2, 2, 2])
        # Um modelo maior que o limite de bytes vai sozinho, não some.
        self.assertEqual([len(b) for b in ms.make_batches([{"tflite_bytes": 5000}], 4, 1000)], [1])


class ProbeCoverage(unittest.TestCase):
    def test_probe_methods_are_parsed_without_commented_lines(self):
        methods = ms.probe_resolver_methods()
        self.assertIn("AddConv2D", methods)
        self.assertIn("AddDepthwiseConv2D", methods)
        self.assertIn("AddUnidirectionalSequenceLSTM", methods)
        self.assertNotIn("AddSvdf", methods)

    def test_models_with_ops_outside_the_probe_are_skipped_with_a_reason(self):
        methods = ms.probe_resolver_methods()
        self.assertIsNone(ms.probe_skip_reason({"ops": ["CONV_2D", "SOFTMAX"]}, methods))
        # LSTM e BATCH_MATMUL linkam com os fontes extras do CMakeLists da sonda.
        self.assertIsNone(ms.probe_skip_reason({"ops": ["UNIDIRECTIONAL_SEQUENCE_LSTM", "BATCH_MATMUL"]}, methods))
        reason = ms.probe_skip_reason({"ops": ["SVDF", "FULLY_CONNECTED"]}, methods)
        self.assertIn("SVDF", reason)

    def test_nordic_main_stack_is_the_effective_kconfig_value(self):
        """prj.conf tem 4096, mas o model.conf (EXTRA_CONF_FILE do compile.sh) põe 8192."""
        self.assertEqual(ms.nordic_main_stack_bytes(), 8192)
        with tempfile.TemporaryDirectory() as tmp:
            prj, extra = Path(tmp) / "prj.conf", Path(tmp) / "model.conf"
            prj.write_text("CONFIG_MAIN_STACK_SIZE=4096\n")
            extra.write_text("# CONFIG_MAIN_STACK_SIZE=1\nCONFIG_FOO=y\n")
            self.assertEqual(ms.nordic_main_stack_bytes((prj, extra)), 4096)
            extra.write_text("CONFIG_MAIN_STACK_SIZE=6144\n")
            self.assertEqual(ms.nordic_main_stack_bytes((prj, extra)), 6144)


class Summary(unittest.TestCase):
    def test_summary_counts_failures_and_margins(self):
        records = {
            0: _ok_tflite(iteration=0, probe={"status": "ok", "min": 28000, "pipeline_ok": 1, "invoke": 0,
                                              "stack_used": 1400}),
            1: _ok_tflite(iteration=1, probe={"status": "ok", "min": 31000, "pipeline_ok": 0, "invoke": 0,
                                              "stack_used": 1400}),
            2: {"iteration": 2, "status": "duplicate", "hash": "h"},
        }
        meta = {"nordic_main_stack": 4096, "measure": "qemu", "benchmark": "x", "toml": "x", "start": 0,
                "limit": 3, "stm32tflm": None, "probe_max_arena": 1}
        summary = ms.summarize(records, meta)
        self.assertEqual(summary["probed"], 2)
        self.assertEqual(summary["failure_counts"], {"arena_do_pipeline_menor_que_a_minima": 1})
        self.assertEqual(summary["margin_pipeline_minus_min_bytes"]["min"], -1000)
        self.assertEqual(summary["by_status"], {"ok": 2, "duplicate": 1})


if __name__ == "__main__":
    unittest.main()
