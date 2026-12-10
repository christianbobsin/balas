"""Orçamentos de memória das placas e regras de compatibilidade.

Os números servem para *estimar* (space_report, relatórios) se um modelo cabe
numa placa antes de compilar. A decisão final é sempre do link/AllocateTensors
na placa real: compile.sh falha quando o modelo não cabe.

Modelo de memória (o mesmo do firmware atual de cada placa):

* Flash: firmware sem modelo + bytes do .tflite (model_data.h).
* RAM: firmware sem arena + arena do TFLM. A entrada não ocupa RAM extra: o
  host manda float32 pela serial e o firmware quantiza em blocos de 16 floats
  direto no tensor int8 de entrada, que já fica dentro da arena
  (``serial_read_quantized``). Até 2026-12 as três placas guardavam a entrada
  inteira num ``new float[n]`` (4 B por elemento) no heap; isso fazia modelos
  linkarem e travarem em runtime (Nordic) e barrava todo VWW na NXP, cujo heap
  é fixo em 32 KB.
* Heap: só sobra o buffer de saída (dezenas de bytes).

Origem dos números (ver RELATORIO / docs):

* nordic: medido no build TFLM do repositório (``arm-none-eabi-size``):
  text 219.148 B com modelo de 46.928 B -> firmware ~172 KB; bss 119.423 B com
  arena de 81.920 B -> ~38 KB de RAM fora a arena (docs/024 traz 119.948 /
  219.632). RAM total 256 KiB, flash 1 MiB.
* stm32: linker STM32H723ZGTX_FLASH.ld usa só 128 KB de DTCM para .data/.bss/
  heap/stack e 1 MB de flash. RAM fora a arena estimada em ~10 KB (HAL + pilha +
  heap mínimo); o firmware ocupado de flash é estimado (sem build local).
* nxp: SRAM principal de 384 KB (0x60000) e PROGRAM_FLASH0 de 1 MB no .cproject
  (o MCUXpresso coloca .text/.rodata na primeira região de flash). A placa tem
  512 KB, mas o .cproject só põe dados na SRAM: SRAMX (96 KB, barramento de
  código) e SRAMH (32 KB) ficam sem uso. Fora a arena, a SRAM perde o heap fixo
  de 32 KB e a pilha de 16 KB (``Heap:Default;Post Data;0x8000&Stack:Default;
  End;0x4000``, configuração Debug do compile.sh) e mais ~8 KB estimados de
  .data/.bss do firmware (sem build local; confirmar com o -print-memory-usage).
"""

from __future__ import annotations

from dataclasses import dataclass

KB = 1024


@dataclass(frozen=True)
class Board:
    target: str
    name: str
    flash_bytes: int
    firmware_flash_bytes: int
    ram_bytes: int
    firmware_ram_bytes: int
    measured: bool
    notes: str = ""

    @property
    def model_flash_budget(self) -> int:
        return self.flash_bytes - self.firmware_flash_bytes

    @property
    def ram_budget(self) -> int:
        """RAM disponível para arena + buffer de entrada."""
        return self.ram_bytes - self.firmware_ram_bytes


BOARDS = {
    "nxp": Board(
        target="nxp",
        name="FRDM-MCXN947 (Cortex-M33 150 MHz)",
        flash_bytes=1024 * KB,
        firmware_flash_bytes=120 * KB,
        ram_bytes=384 * KB,
        firmware_ram_bytes=56 * KB,
        measured=False,
        notes="Heap 32 KB + pilha 16 KB do .cproject + ~8 KB estimados; PROGRAM_FLASH0 (1 MB).",
    ),
    "stm32": Board(
        target="stm32",
        name="NUCLEO-H723ZG (Cortex-M7 550 MHz)",
        flash_bytes=1024 * KB,
        firmware_flash_bytes=110 * KB,
        ram_bytes=128 * KB,
        firmware_ram_bytes=10 * KB,
        measured=False,
        notes="Linker atual usa só 128 KB de DTCM (o chip tem 564 KB).",
    ),
    "nordic": Board(
        target="nordic",
        name="nRF52840-DK (Cortex-M4F 64 MHz)",
        flash_bytes=1024 * KB,
        firmware_flash_bytes=172 * KB,
        ram_bytes=256 * KB,
        firmware_ram_bytes=40 * KB,
        measured=True,
        notes="Medido no build TFLM do repositório.",
    ),
}

# Ativações sem kernel int8 no ST Edge AI 4.1: o gerador insere conversões e
# roda o operador em float32 (docs da ST, "supported_ops_tflite").
STEDGEAI_FLOAT_ACTIVATIONS = frozenset({"sigmoid", "tanh", "hard_swish"})


def float_fallback(target: str, activation: str | None, stm32_backend: str | None = None) -> bool:
    """True se a ativação roda em float no alvo (só STM32 com backend stedgeai)."""
    if target != "stm32":
        return False
    backend = (stm32_backend or "stedgeai").lower()
    return backend == "stedgeai" and (activation or "relu") in STEDGEAI_FLOAT_ACTIVATIONS


def estimate_tflite_bytes(cost: dict) -> int:
    """Tamanho aproximado do .tflite a partir do custo analítico.

    Ajuste por mínimos quadrados (erro relativo) em 88 .tflite gerados pelos
    4 TOMLs de DSE: ~27 B por canal de saída (3 B a mais do bias int32 +
    escala float32 e zero-point int64 por canal) e ~461 B de metadados por
    operador. Erro máximo: 5,3% (IC), 6,5% (KWS), 4,5% (VWW), 14,4% (AD,
    sempre superestimando).
    """
    if cost.get("tflite_bytes_estimate"):
        # Builders cuja estrutura foge da calibração abaixo trazem a própria.
        return int(cost["tflite_bytes_estimate"])
    ops = len(cost.get("ops", ())) or 1
    channels = cost.get("output_channels") or 0
    return max(int(cost["params"]), int(0.935 * cost["params"] + 27 * channels + 461 * ops - 485))


def ram_required(arena_bytes: int) -> int:
    """RAM que o modelo pede além do firmware: só a arena (a entrada vive nela)."""
    return int(arena_bytes)


def fits(board: Board, tflite_bytes: int, arena_bytes: int) -> dict:
    flash_ok = tflite_bytes <= board.model_flash_budget
    ram_ok = ram_required(arena_bytes) <= board.ram_budget
    return {"flash_ok": flash_ok, "ram_ok": ram_ok, "fits": flash_ok and ram_ok}


def fit_failure_reason(board: Board, tflite_bytes: int, arena_bytes: int) -> str | None:
    """Motivo legível de o modelo não caber na placa, ou None se couber.

    Usado pelo loop de DSE para não compilar/gravar modelos que não cabem. A
    arena é estática, então um modelo maior que a RAM também falharia no link;
    o filtro evita o build e grava o motivo no CSV.
    """
    r = fits(board, tflite_bytes, arena_bytes)
    if r["fits"]:
        return None
    parts = []
    if not r["ram_ok"]:
        need = ram_required(arena_bytes)
        parts.append(f"RAM: arena {need} B > {board.ram_budget} B livres (faltam {need - board.ram_budget} B)")
    if not r["flash_ok"]:
        parts.append(
            f"flash: modelo {int(tflite_bytes)} B > {board.model_flash_budget} B livres "
            f"(faltam {int(tflite_bytes) - board.model_flash_budget} B)"
        )
    return f"{board.target}: " + "; ".join(parts)
