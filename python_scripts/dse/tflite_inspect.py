"""Inspeção de um .tflite: operadores, parâmetros e pico de ativação.

Usa só a API do ``tf.lite.Interpreter``. Um tensor é considerado constante
(peso, bias, shape) quando não é entrada do modelo nem saída de nenhum op.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")

_DTYPE_BYTES = {"int8": 1, "uint8": 1, "int16": 2, "float16": 2, "int32": 4,
                "float32": 4, "int64": 8, "bool": 1}


def _align(value: int, alignment: int = 16) -> int:
    return (value + alignment - 1) // alignment * alignment


def make_interpreter(model_path: str | Path, mode: str = "builtin", num_threads: int = 1):
    """Interpretador TFLite do PC *sem* o delegate XNNPACK.

    O XNNPACK (padrão do tf.lite.Interpreter) falha ao preparar alguns modelos
    int8 válidos (ex.: MobileNetV1 com TANH: "failed to create XNNPACK runtime").
    Para inspecionar modelos e para o dry-run usamos os kernels builtin
    otimizados (``builtin``) ou os de referência (``ref``), que aceitam todos
    os ops gerados pelos builders.
    """
    import tensorflow as tf

    resolver = {
        "builtin": tf.lite.experimental.OpResolverType.BUILTIN_WITHOUT_DEFAULT_DELEGATES,
        "ref": tf.lite.experimental.OpResolverType.BUILTIN_REF,
    }
    kwargs = {"num_threads": num_threads}
    if mode != "xnnpack":
        kwargs["experimental_op_resolver_type"] = resolver[mode]
    interpreter = tf.lite.Interpreter(model_path=str(model_path), **kwargs)
    interpreter.allocate_tensors()
    return interpreter


def _batch_matmul_adjoints(model_path: str | Path) -> dict[int, tuple[bool, bool]]:
    """(adj_x, adj_y) de cada BATCH_MATMUL do subgrafo 0, por índice do op.

    O ``tf.lite.Interpreter`` não expõe as opções dos ops; lê do flatbuffer.
    """
    from tensorflow.lite.python import schema_py_generated as schema

    model = schema.ModelT.InitFromObj(schema.Model.GetRootAsModel(Path(model_path).read_bytes(), 0))
    codes = [max(c.builtinCode, c.deprecatedBuiltinCode) for c in model.operatorCodes]
    result = {}
    for index, op in enumerate(model.subgraphs[0].operators):
        if codes[op.opcodeIndex] == schema.BuiltinOperator.BATCH_MATMUL:
            result[index] = (bool(op.builtinOptions.adjX), bool(op.builtinOptions.adjY))
    return result


def inspect_tflite(model_path: str | Path) -> dict:
    """Devolve ops, params, bytes do arquivo e pico de ativação (liveness)."""
    import numpy as np

    interpreter = make_interpreter(model_path)
    tensors = {t["index"]: t for t in interpreter.get_tensor_details()}
    ops = [op for op in interpreter._get_ops_details() if op["op_name"] != "DELEGATE"]
    model_inputs = [d["index"] for d in interpreter.get_input_details()]
    model_outputs = [d["index"] for d in interpreter.get_output_details()]

    produced = set(model_inputs)
    for op in ops:
        produced.update(int(i) for i in op["outputs"])

    def nbytes(index: int) -> int:
        t = tensors[index]
        itemsize = _DTYPE_BYTES.get(np.dtype(t["dtype"]).name, 4)
        return int(math.prod(int(d) for d in t["shape"])) * itemsize

    # Parâmetros = tensores constantes lidos por algum op. Os kernels builtin do
    # TFLite criam tensores temporários no Prepare (ex.: im2col de conv 5x5) que
    # não são entrada nem saída de op nenhum; eles não podem entrar na conta.
    consumed = set()
    for op in ops:
        consumed.update(int(i) for i in op["inputs"] if int(i) >= 0)
    params = 0
    for index in consumed - produced:
        params += int(math.prod(int(d) for d in tensors[index]["shape"]))

    # Liveness dos tensores de ativação.
    first = {i: -1 for i in model_inputs}
    last = {i: -1 for i in model_inputs}
    for k, op in enumerate(ops):
        for o in op["outputs"]:
            o = int(o)
            first.setdefault(o, k)
            last[o] = max(last.get(o, k), k)
        for i in op["inputs"]:
            i = int(i)
            if i in produced:
                last[i] = max(last.get(i, k), k)
    for o in model_outputs:
        last[o] = len(ops)

    peak = 0
    for k in range(len(ops)):
        live = sum(_align(nbytes(t)) for t in first if first[t] <= k <= last[t])
        peak = max(peak, live)

    # High-water mark real do GreedyMemoryPlanner do TFLM (AddBuffer em ordem
    # de índice de tensor). Pode passar do pico de liveness por fragmentação.
    from python_scripts.dse.builders._graph import greedy_memory_plan

    planned = greedy_memory_plan([(_align(nbytes(t)), first[t], last[t]) for t in sorted(first)])

    # Dados para o modelo de overhead do TFLM.
    from python_scripts.dse.builders._graph import (
        batch_matmul_arena_bytes,
        lstm_arena_bytes,
        tflm_planning_peak_bytes,
    )

    out_channels = 0
    max_scratch = 0
    # Pedidos de RequestScratchBufferInArena (entram no pico do planejamento).
    num_scratch = 0
    # (tamanho, op) de cada pedido com tamanho conhecido: o GreedyMemoryPlanner
    # planeja esses buffers junto com os tensores (ver planned_with_scratch).
    scratch_requests = []
    lstm_extra = 0
    batch_matmul_extra = 0
    for op_index, op in enumerate(ops):
        name = op["op_name"]
        inputs = [int(i) for i in op["inputs"]]
        scratch_size = 0
        if name in ("CONV_2D", "DEPTHWISE_CONV_2D", "FULLY_CONNECTED") and len(inputs) > 1:
            w_shape = [int(d) for d in tensors[inputs[1]]["shape"]]
            out_channels += w_shape[-1] if name == "DEPTHWISE_CONV_2D" else w_shape[0]
            if name == "CONV_2D":
                _, kh, kw, cin = w_shape
                if kh * kw > 1:
                    # im2col de 2 colunas em int16 (CMSIS-NN arm_convolve_s8).
                    scratch_size = 2 * cin * kh * kw * 2
                    num_scratch += 1
            elif name == "DEPTHWISE_CONV_2D":
                _, kh, kw, cout = w_shape
                scratch_size = cout * kh * kw * 2
                num_scratch += 1
            elif name == "FULLY_CONNECTED":
                out_shape = tensors[int(op["outputs"][0])]["shape"]
                scales = tensors[inputs[1]]["quantization_parameters"]["scales"]
                if len(out_shape) > 2 and w_shape[-1] % 4 == 0 and len(scales) <= 1:
                    # Caminho conv 1x1 do CMSIS-NN com peso por tensor: pede um
                    # scratch de multiplicador + shift por canal.
                    scratch_size = 8 * w_shape[0]
                    num_scratch += 1
        elif name == "AVERAGE_POOL_2D":
            cin = int(tensors[inputs[0]]["shape"][-1])
            scratch_size = cin * 4
            num_scratch += 1
        elif name in ("MEAN", "SUM"):
            # reduce_common.cc: 3 pedidos de scratch (buffer temporário, eixos).
            num_scratch += 3
        elif name == "UNIDIRECTIONAL_SEQUENCE_LSTM":
            # Entrada 18 = estado oculto variável, forma (B, S).
            batch, state = (int(d) for d in tensors[inputs[18]]["shape"])
            lstm_extra += lstm_arena_bytes(batch, state)
            num_scratch += 3
        elif name == "BATCH_MATMUL":
            adj_x, adj_y = _batch_matmul_adjoints(model_path)[int(op["index"])]
            lhs, rhs = (tuple(int(d) for d in tensors[i]["shape"]) for i in inputs[:2])
            batch_matmul_extra += batch_matmul_arena_bytes(lhs, rhs, adj_x, adj_y)
        if scratch_size:
            max_scratch = max(max_scratch, scratch_size)
            scratch_requests.append((scratch_size, op_index))

    # O TFLM planeja os scratches junto com os tensores (AddBuffer depois deles,
    # vivos só no próprio op). A ordem por tamanho muda e a fragmentação pode
    # passar do maior scratch: no kws.toml, 4 em ~900 modelos precisavam de
    # 84 a 1.636 B além de "plano sem scratch + maior scratch" (docs/044).
    planned_with_scratch = greedy_memory_plan(
        [(_align(nbytes(t)), first[t], last[t]) for t in sorted(first)]
        + [(_align(size), k, k) for size, k in scratch_requests]
    )

    return {
        "ops": [op["op_name"] for op in ops],
        "params": int(params),
        "tflite_bytes": Path(model_path).stat().st_size,
        "peak_activation_bytes": int(peak),
        "planned_activation_bytes": int(planned),
        # Só tensores do grafo (sem os temporários do interpretador do PC).
        "num_tensors": len(consumed | produced),
        "num_ops": len(ops),
        "per_channel_outputs": int(out_channels),
        "max_scratch_bytes": int(max_scratch),
        "scratch_requests": [[int(size), int(k)] for size, k in scratch_requests],
        # High-water mark do GreedyMemoryPlanner com os scratches dentro.
        "planned_with_scratch_bytes": int(planned_with_scratch),
        # Arena das LSTMs fora do grafo (estado, OpData, scratch); 0 sem LSTM.
        "lstm_extra_bytes": int(lstm_extra),
        # Cópias transpostas dos operandos dos BATCH_MATMUL; 0 sem eles.
        "batch_matmul_extra_bytes": int(batch_matmul_extra),
        # Pico temporário do planejamento de memória do TFLM (tensores e scratch).
        "planning_peak_bytes": int(
            tflm_planning_peak_bytes(len(consumed | produced), len(first), num_scratch)
        ),
        "input_shape": tuple(int(d) for d in tensors[model_inputs[0]]["shape"]),
        "input_elements": int(math.prod(int(d) for d in tensors[model_inputs[0]]["shape"])),
    }


def estimate_tflm_arena(info: dict) -> int:
    """Estimativa de arena do TFLM a partir do ``inspect_tflite``.

    arena = max(ativações planejadas (GreedyMemoryPlanner) + maior scratch do
    CMSIS-NN, pico do planejamento de memória) + parâmetros persistentes por
    canal (multiplicador e shift int32) + metadados por tensor e por op + arena
    própria das LSTMs (``lstm_arena_bytes``) e dos BATCH_MATMUL
    (``batch_matmul_arena_bytes``) + margem. Calibrado com o ResNet8 de referência:
    stm32tflm = 56.832 B e ``arena_used_bytes()`` real no STM32 = 54.708 B
    (docs/010 e docs/020).
    """
    from python_scripts.dse.builders._graph import tflm_arena_from_parts

    # O scratch planejado junto com os tensores pode custar mais que o maior
    # pedido (fragmentação do GreedyMemoryPlanner): vale o maior dos dois.
    scratch = max(
        info["max_scratch_bytes"],
        info.get("planned_with_scratch_bytes", 0) - info["planned_activation_bytes"],
    )
    return tflm_arena_from_parts(
        info["planned_activation_bytes"],
        info["per_channel_outputs"],
        info["num_tensors"],
        info["num_ops"],
        scratch,
        info.get("lstm_extra_bytes", 0),
        info.get("batch_matmul_extra_bytes", 0),
        info.get("planning_peak_bytes", 0),
    )
