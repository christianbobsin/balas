"""Regressões do travamento do KWS na Nordic (12/2026).

Sintoma: no DSE do kws.toml na nRF52840-DK, a partir do 2º/3º/4º modelo o
deploy chegava a 100% e o loop não andava mais.

Causa (medida no QEMU com o TFLM + CMSIS-NN do NCS v3.4.0, ver
docs/044_kws_nordic_arena_cmsis_nn.md):
  1. A arena gravada no firmware (stm32tflm) não contava o rascunho do CMSIS-NN.
     27 dos 60 primeiros modelos do kws.toml (depthwise 5x5/7x7) falhavam no
     AllocateTensors() (o #4 pede 31.196 B; o firmware tinha 30.208 B).
  2. Com o modelo sem carregar, o firmware não lia a entrada e o host, com
     controle de fluxo por hardware, ficava preso no flush() da serial.

Rodar (da raiz do repositório):
    python -m unittest python_scripts.tests.test_kws_nordic_fix -v
"""

import json
import os
import pty
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")

from python_scripts.arena_estimator import estimator  # noqa: E402
from python_scripts.run_continuous_experiment import (  # noqa: E402
    RUNTIME_FAILURE,
    SERIAL_FAILURE,
    SerialWatchdogTimeout,
    serial_watchdog,
    validate_duration,
)

PROBE_DATA = REPO_ROOT / "testdata" / "nordic_arena_probe" / "kws_iter0_59.json"
NORDIC_FW = REPO_ROOT / "cpp-project" / "nrf52840-tflite-test"


def _align16(value: int) -> int:
    return (value + 15) // 16 * 16


class ArenaFormulaAgainstNordicProbe(unittest.TestCase):
    """A arena estimada cobre a arena mínima real da Nordic nos 60 modelos medidos."""

    @classmethod
    def setUpClass(cls):
        cls.models = json.loads(PROBE_DATA.read_text())["models"]

    def test_probe_data_is_complete(self):
        self.assertEqual(len(self.models), 60)
        for name, m in self.models.items():
            self.assertEqual(m["invoke_status"], 0, f"{name}: Invoke() falhou na arena mínima")
            self.assertLessEqual(m["main_stack_used"], 8192 // 2, f"{name}: pilha perto do limite da Nordic")

    def test_old_formula_reproduces_the_bug(self):
        """Só o stm32tflm: os modelos que travavam a placa continuam detectados."""
        failing = sorted(n for n, m in self.models.items() if m["stm32tflm_ram"] < m["nordic_min_arena"])
        self.assertIn("it003", failing, "o modelo #4 (iteration_index 3) deveria falhar com a arena antiga")
        self.assertEqual(len(failing), 27)

    def test_new_formula_covers_every_model(self):
        for name, m in self.models.items():
            arena = m["stm32tflm_ram"] + _align16(m["max_scratch_bytes"])
            self.assertGreaterEqual(arena, m["nordic_min_arena"], f"{name}: arena {arena} < mínimo real")

    def test_scratch_planned_with_tensors_covers_fragmentation(self):
        """kws.toml it391: o planner com os scratches dentro passa de stm32tflm + maior scratch.

        Achado pela memory_sweep (5 em ~1.500 modelos, todos com LEAKY_RELU e
        depthwise 5x5 de 128 canais): faltavam de 84 a 1.636 B na Nordic.
        """
        data = json.loads((PROBE_DATA.parent / "kws_planner_fragmentation.json").read_text())
        for name, m in data.items():
            if name.startswith("_"):
                continue
            with self.subTest(model=name):
                old = m["stm32tflm_ram"] + _align16(m["max_scratch_bytes"])
                self.assertLess(old, m["nordic_min_arena"], "a fórmula do doc 044 não bastava")
        m = data["it000391"]
        model = PROBE_DATA.parent / "kws_it000391_planner_fragmentation.tflite"
        arena = m["stm32tflm_ram"] + estimator.cmsis_nn_scratch_bytes(str(model))
        self.assertGreaterEqual(arena, m["nordic_min_arena"])
        self.assertLess(arena - m["nordic_min_arena"], 4096, "a correção não pode inflar demais")

    def test_estimator_adds_scratch_to_stm32tflm(self):
        """estimate_tensor_arena_size soma o rascunho do CMSIS-NN ao 'Ram:' do stm32tflm."""
        model = REPO_ROOT / "testdata" / "sanity-model" / "model_quant.tflite"
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "stm32tflm"
            fake.write_text("#!/bin/sh\necho 'Ram: 1000'\n")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            old = os.environ.get("BALAS_STM32TFLM_BIN")
            os.environ["BALAS_STM32TFLM_BIN"] = str(fake)
            try:
                arena = estimator.estimate_tensor_arena_size(str(model))
            finally:
                if old is None:
                    os.environ.pop("BALAS_STM32TFLM_BIN", None)
                else:
                    os.environ["BALAS_STM32TFLM_BIN"] = old
        self.assertEqual(arena, 1000 + estimator.cmsis_nn_scratch_bytes(str(model)))
        self.assertEqual(estimator.cmsis_nn_scratch_bytes(str(model)) % 16, 0)


class ProbeSerialReader(unittest.TestCase):
    """nordic_arena_probe.run() volta no PROBE_DONE, não no timeout."""

    def test_returns_when_probe_done_arrives_with_other_lines(self):
        from python_scripts import nordic_arena_probe

        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "qemu-system-arm"
            # Tudo numa escrita só, como o printk rápido entre duas buscas; depois
            # a QEMU fica parada (WFI) sem fechar a saída.
            lines = "".join(f"Failed to resize buffer {i}\\r\\n" for i in range(300))
            fake.write_text(
                "#!/bin/sh\n"
                f"printf '{lines}PROBE name=a status=ok used=1 min=1\\r\\nPROBE_DONE\\r\\n'\n"
                "exec sleep 60\n"
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            old = os.environ.get("QEMU_SYSTEM_ARM")
            os.environ["QEMU_SYSTEM_ARM"] = str(fake)
            try:
                start = time.monotonic()
                out = nordic_arena_probe.run(Path(tmp) / "x.elf", timeout=30)
                elapsed = time.monotonic() - start
            finally:
                if old is None:
                    os.environ.pop("QEMU_SYSTEM_ARM", None)
                else:
                    os.environ["QEMU_SYSTEM_ARM"] = old
        self.assertLess(elapsed, 10, "esperou o timeout com o PROBE_DONE já lido")
        self.assertEqual(out[-2:], ["PROBE name=a status=ok used=1 min=1", "PROBE_DONE"])
        self.assertEqual(len(out), 302)


class HostNeverBlocksForever(unittest.TestCase):
    """O host não pode ficar preso numa placa que parou de ler a serial."""

    def _pty(self):
        master, slave = pty.openpty()
        import serial

        port = serial.Serial(os.ttyname(slave), 115200, timeout=1)
        self.addCleanup(port.close)
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        return master, port

    def test_write_times_out_when_board_does_not_read(self):
        from python_scripts.profiler.profiler import write_with_deadline

        _, port = self._pty()
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            # 2 MB: enche o buffer do pty, como a placa sem ler (CTS baixo).
            write_with_deadline(port, b"\0" * (2 * 1024 * 1024), stall_timeout_sec=1.0)
        self.assertLess(time.monotonic() - start, 5.0)

    def test_write_completes_when_board_reads(self):
        from python_scripts.profiler.profiler import write_with_deadline

        master, port = self._pty()
        payload = b"\x01" * (64 * 1024)
        got = bytearray()

        def reader():
            while len(got) < len(payload):
                got.extend(os.read(master, 4096))

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        write_with_deadline(port, payload, stall_timeout_sec=5.0)
        thread.join(5.0)
        self.assertEqual(len(got), len(payload))

    def test_slow_reader_is_not_a_timeout(self):
        """Envio longo mas andando (ex.: 110 KB do VWW a 115200 baud) não pode falhar."""
        from python_scripts.profiler.profiler import write_with_deadline

        master, port = self._pty()
        payload = b"\x02" * (256 * 1024)
        got = bytearray()

        def slow_reader():
            while len(got) < len(payload):
                time.sleep(0.05)
                got.extend(os.read(master, 16 * 1024))

        thread = threading.Thread(target=slow_reader, daemon=True)
        thread.start()
        start = time.monotonic()
        write_with_deadline(port, payload, stall_timeout_sec=0.5)
        thread.join(10.0)
        self.assertEqual(len(got), len(payload))
        self.assertGreater(time.monotonic() - start, 0.5, "o envio deveria levar mais que o prazo de parada")

    def test_watchdog_interrupts_a_blocked_call(self):
        start = time.monotonic()
        with self.assertRaises(SerialWatchdogTimeout):
            with serial_watchdog(0.3):
                time.sleep(5)
        self.assertLess(time.monotonic() - start, 2.0)

    def test_watchdog_restores_previous_handler(self):
        import signal

        before = signal.getsignal(signal.SIGALRM)
        with serial_watchdog(5):
            pass
        self.assertIs(signal.getsignal(signal.SIGALRM), before)


class FirmwareResponseCodes(unittest.TestCase):
    def test_allocate_failure_is_deterministic(self):
        with self.assertRaises(RuntimeError) as ctx:
            validate_duration(-2)
        self.assertTrue(str(ctx.exception).startswith(f"{RUNTIME_FAILURE}:"))

    def test_invoke_failure_is_serial_failure(self):
        with self.assertRaises(RuntimeError) as ctx:
            validate_duration(-1)
        self.assertTrue(str(ctx.exception).startswith(f"{SERIAL_FAILURE}:"))

    def test_valid_duration(self):
        self.assertEqual(validate_duration(1234), 1234)

    def test_runtime_failure_is_not_critical_for_run_all(self):
        import run_all_benchmarks

        msg = f"{RUNTIME_FAILURE}: firmware respondeu -2: AllocateTensors() falhou na placa"
        self.assertFalse(run_all_benchmarks.is_critical_error(msg))


class NordicFirmwareSource(unittest.TestCase):
    """O firmware consome a entrada e responde -2 quando o modelo não carrega."""

    def test_read_input_drains_when_not_ready(self):
        model_cpp = (NORDIC_FW / "Model" / "model.cpp").read_text()
        body = model_cpp.split("bool MyModel::read_input()", 1)[1].split("TfLiteTensor *input_tensor", 1)[0]
        self.assertIn("serial_discard(", body)
        self.assertIn("model_input_elements()", body)

    def test_main_answers_minus_two(self):
        main = (NORDIC_FW / "src" / "main_model.cpp").read_text()
        self.assertIn("model.is_ready() ? -1 : -2", main)


if __name__ == "__main__":
    unittest.main()
