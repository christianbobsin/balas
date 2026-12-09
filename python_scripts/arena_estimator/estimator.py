import subprocess
import sys

from python_scripts.config import find_stm32tflm

# Último recurso, usado só se nem o stm32tflm nem o fallback analítico funcionarem.
_LAST_RESORT_ARENA = 32768


def _warn(message: str) -> None:
    print(f"⚠️  [arena_estimator] {message}", file=sys.stderr)


def _align16(value: int) -> int:
    return (int(value) + 15) // 16 * 16


def cmsis_nn_scratch_bytes(model_path: str) -> int:
    """Maior buffer de rascunho que os kernels CMSIS-NN pedem na arena (bytes).

    O ``stm32tflm`` mede a arena com kernels sem esse rascunho. Os firmwares do
    balas compilam o TFLM com CMSIS-NN (Nordic: CONFIG_TENSORFLOW_LITE_MICRO_
    CMSIS_NN_KERNELS=y), que pede, via RequestScratchBufferInArena, por exemplo
    canais x kh x kw x 2 B num depthwise que não seja 3x3 e 2 x cin x kh x kw x 2 B
    no im2col de uma conv. Sem essa parcela, 27 dos 60 primeiros modelos do
    kws.toml não passavam do AllocateTensors() na nRF52840 (o modelo #4 pede
    31.196 B e o firmware tinha 30.208 B) e a placa parava de responder.
    Medido no QEMU (mps2/an386, mesmo TFLM e CMSIS-NN do NCS v3.4.0) com
    python_scripts/nordic_arena_probe.py; ver docs/044_kws_nordic_arena_cmsis_nn.md.

    O GreedyMemoryPlanner do TFLM planeja esses buffers junto com os tensores de
    ativação, e a fragmentação pode custar mais que o maior deles. A
    python_scripts/memory_sweep.py achou 4 modelos em ~900 do kws.toml em que
    "stm32tflm + maior scratch" ficava de 84 a 1.636 B abaixo da arena mínima
    medida. Por isso a parcela é o maior entre o maior scratch e o aumento do
    high-water mark do planner (réplica em _graph.greedy_memory_plan) quando os
    scratches entram no plano.
    """
    from python_scripts.dse.tflite_inspect import inspect_tflite

    info = inspect_tflite(model_path)
    planner_growth = info["planned_with_scratch_bytes"] - info["planned_activation_bytes"]
    return _align16(max(info["max_scratch_bytes"], planner_growth))


def estimate_tensor_arena_size(model_path: str) -> int:
    """Estima a arena do TFLM (bytes) para um .tflite quantizado.

    1. Usa o ``stm32tflm`` (ST) quando disponível, como antes, somando o maior
       rascunho do CMSIS-NN (``cmsis_nn_scratch_bytes``), que ele não conta.
    2. Sem ele, usa uma estimativa por liveness: pico dos tensores de ativação
       vivos ao mesmo tempo + overhead persistente do TFLM + maior scratch do
       CMSIS-NN. Pesos e biases ficam na flash e não entram na conta.

    O fallback antigo somava todos os tensores do modelo (inclusive os pesos) e
    multiplicava por 1,25: para o ResNet8 de referência dava ~248 KB, contra
    ~55-57 KB reais, o que fazia modelos que cabem falharem na compilação das
    placas com pouca RAM.
    """
    stm32tflm_bin = find_stm32tflm()
    if stm32tflm_bin:
        try:
            result = subprocess.run(
                [stm32tflm_bin, model_path],
                capture_output=True,
                text=True,
                check=True,
            )
            for line in result.stdout.splitlines():
                if line.startswith("Ram:"):
                    return int(line.split(":")[1].strip()) + cmsis_nn_scratch_bytes(model_path)
            _warn(f"stm32tflm não imprimiu 'Ram:'; usando a estimativa por liveness.")
        except Exception as exc:
            _warn(f"stm32tflm falhou ({exc}); usando a estimativa por liveness.")

    try:
        from python_scripts.dse.tflite_inspect import estimate_tflm_arena, inspect_tflite

        return estimate_tflm_arena(inspect_tflite(model_path))
    except Exception as exc:
        _warn(f"estimativa por liveness falhou ({exc}); usando {_LAST_RESORT_ARENA} B.")
        return _LAST_RESORT_ARENA
