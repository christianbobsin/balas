import os
from pathlib import Path

os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")

from python_scripts.dse.builders._graph import (
    ACTIVATION_GRID_KEYS,
    ACTIVATION_TFLITE_OP,
    canonicalize_activation,
    greedy_memory_plan,
    quantize_to_tflite,
    resolve_activation,
    tflm_arena_from_parts,
    _align16,
    _keras_activation_layer,
)


# Builder DSE de classificação de batimentos de ECG (ecg01): transformer pequeno.
#
# Origem: item E3 da proposta de extensão do MLPerf Tiny (mapeamento sistemático
# de TinyML), estudos S177 e S203. Dataset de referência: MIT-BIH Arrhythmia.
#
# Topologia de referência (defaults; 4.713 params, 86.096 MACs):
#   - Entrada: (256, 1) = um batimento de 256 amostras de uma derivação (MLII,
#     360 Hz), centrado no pico R
#   - Reshape em 16 tokens de 16 amostras -> Dense 16 por token (embedding)
#   - 2 blocos encoder, cada um:
#       MultiHeadAttention (2 cabeças, key_dim 8) -> soma residual -> BN
#       -> Dense 32 ReLU -> Dense 16 -> soma residual -> BN
#   - Média sobre os tokens (GlobalAveragePooling1D) -> Dense 5 softmax (classes AAMI)
#
# Simplificações em relação ao S177:
#   - Sem embedding posicional: é uma soma com uma constante, sem MACs.
#   - BatchNorm no lugar de LayerNorm: com LayerNorm o conversor insere trechos
#     em float (DEQUANTIZE/QUANTIZE) no meio do modelo INT8; com BatchNorm o
#     modelo inteiro fica em INT8.
#   - Pesos aleatórios determinísticos (sem treino): mede custo, não acurácia.
#
# O grid varia a tokenização (patch_size -> nº de tokens, que entra ao quadrado
# no custo da atenção), a largura (embed_dim), a atenção (num_heads, key_dim),
# a profundidade (num_blocks), a FFN (ffn_ratio) e a ativação da FFN. A
# atenção continua com softmax.
#
# Custo analítico: o GraphSpec não representa atenção, então este builder tem
# o próprio (estimate_cost). Params, MACs e a sequência de operadores são
# exatos (conferidos contra o .tflite em python_scripts/tests/test_dse_spaces.py);
# o pico de ativação segue a mesma liveness do GraphSpec sobre os tensores
# intermediários do .tflite.
GRID_KEYS = (
    "patch_size",
    "embed_dim",
    "num_heads",
    "key_dim",
    "num_blocks",
    "ffn_ratio",
)

OPTIONAL_GRID_KEYS = ACTIVATION_GRID_KEYS

CONTROL_KEYS = ("activation",)

DEFAULT_INPUT_SHAPE = (256, 1)
DEFAULT_NUM_CLASSES = 5

_DEFAULTS = {
    "patch_size": 16,
    "embed_dim": 16,
    "num_heads": 2,
    "key_dim": 8,
    "num_blocks": 2,
    "ffn_ratio": 2,
}

_SEED = 72


def _get(config: dict, key: str):
    value = config.get(key)
    return _DEFAULTS[key] if value is None else value


def _resolve_params(config: dict, input_shape=None) -> dict:
    length = int(tuple(input_shape or DEFAULT_INPUT_SHAPE)[0])
    p = {k: int(_get(config, k)) for k in _DEFAULTS}
    for key, value in p.items():
        if value < 1:
            raise ValueError(f"{key} deve ser >= 1; recebido {value}.")
    if length % p["patch_size"]:
        raise ValueError(f"patch_size {p['patch_size']} não divide a entrada de {length} amostras.")
    p["tokens"] = length // p["patch_size"]
    p["ffn_dim"] = p["ffn_ratio"] * p["embed_dim"]
    return p


def canonicalize(config: dict) -> dict:
    """Anula chaves inativas para que modelos iguais tenham o mesmo hash."""
    return canonicalize_activation(dict(config))


def resolve_input_shape(config: dict, input_shape=None) -> tuple[int, ...]:
    return tuple(int(d) for d in (input_shape or DEFAULT_INPUT_SHAPE))


def _block_tensors(p: dict, act, x_fc: str, x_res: str, tensors: list, ops: list):
    """Um bloco encoder na ordem e com a ligação que o conversor (TF 2.21) emite.

    ``tensors`` recebe (nome, bytes int8); ``ops`` recebe (op, entradas, saída).
    O conversor funde a escala do BatchNorm nos pesos das FULLY_CONNECTED
    seguintes: elas leem o tensor de ANTES do MUL (``x_fc``), e o MUL só
    alimenta a soma residual (``x_res``). A FC de key vem antes da de query.
    Com 1 cabeça não há eixo de cabeça para permutar: só a key é transposta.
    Devolve (x_fc, x_res) do bloco seguinte.
    """
    T, E, H, K, F = p["tokens"], p["embed_dim"], p["num_heads"], p["key_dim"], p["ffn_dim"]
    n = len(ops)

    def op(name, ins, size):
        out = f"t{n}_{len(ops)}"
        tensors.append((out, size))
        ops.append((name, ins, out))
        return out

    k = op("FULLY_CONNECTED", [x_fc], T * H * K)
    k = op("RESHAPE", [k], T * H * K)
    q = op("FULLY_CONNECTED", [x_fc], T * H * K)
    q = op("RESHAPE", [q], T * H * K)
    if H > 1:
        q = op("TRANSPOSE", [q], T * H * K)
    k = op("TRANSPOSE", [k], T * H * K)
    s = op("BATCH_MATMUL", [q, k], H * T * T)
    s = op("MUL", [s], H * T * T)
    s = op("SOFTMAX", [s], H * T * T)
    v = op("FULLY_CONNECTED", [x_fc], T * H * K)
    v = op("RESHAPE", [v], T * H * K)
    if H > 1:
        v = op("TRANSPOSE", [v], T * H * K)
    c = op("BATCH_MATMUL", [s, v], T * H * K)
    if H > 1:
        c = op("TRANSPOSE", [c], T * H * K)
    c = op("RESHAPE", [c], T * H * K)
    a = op("FULLY_CONNECTED", [c], T * E)
    a1 = op("ADD", [x_res, a], T * E)
    m1 = op("MUL", [a1], T * E)
    f = op("FULLY_CONNECTED", [a1], T * F)
    if not act.fused:
        f = op(ACTIVATION_TFLITE_OP[act.name], [f], T * F)
    f = op("FULLY_CONNECTED", [f], T * E)
    a2 = op("ADD", [m1, f], T * E)
    return a2, op("MUL", [a2], T * E)


def estimate_cost(config: dict, input_shape=None, num_classes=None) -> dict:
    """Custo analítico (params, MACs, pico de ativação, ops) sem TensorFlow.

    Params e MACs seguem as mesmas regras do inspect_tflite/count_macs:
    params = todos os tensores constantes lidos por algum op (pesos e bias das
    FULLY_CONNECTED, mais E + 20 constantes compartilhadas entre os blocos: a
    escala do BatchNorm, a escala da atenção, formas de RESHAPE, permutações de
    TRANSPOSE e o eixo do MEAN).
    """
    input_shape = resolve_input_shape(config, input_shape)
    num_classes = int(num_classes or DEFAULT_NUM_CLASSES)
    p = _resolve_params(config, input_shape)
    act = resolve_activation(config)
    T, P, E, H, K, F = (p["tokens"], p["patch_size"], p["embed_dim"], p["num_heads"],
                        p["key_dim"], p["ffn_dim"])
    B, C = p["num_blocks"], num_classes
    HK = H * K

    def dense(n_in, n_out):
        return n_in * n_out + n_out

    block_params = 3 * dense(E, HK) + dense(HK, E) + dense(E, F) + dense(F, E)
    params = dense(P, E) + B * block_params + dense(E, C) + E + 20
    block_macs = 3 * T * E * HK + 2 * H * T * T * K + T * HK * E + 2 * T * E * F
    macs = T * P * E + B * block_macs + E * C

    length = int(input_shape[0])
    tensors = [("input", length)]
    ops = []
    tensors.append(("patch", T * P))
    ops.append(("RESHAPE", ["input"], "patch"))
    tensors.append(("embed", T * E))
    ops.append(("FULLY_CONNECTED", ["patch"], "embed"))
    x_fc = x_res = "embed"
    for _ in range(B):
        x_fc, x_res = _block_tensors(p, act, x_fc, x_res, tensors, ops)
    for name, ins, size in (("MEAN", [x_res], E), ("FULLY_CONNECTED", ["mean"], C),
                            ("SOFTMAX", ["logits"], C)):
        out = {"MEAN": "mean", "FULLY_CONNECTED": "logits", "SOFTMAX": "probs"}[name]
        tensors.append((out, size))
        ops.append((name, ins, out))

    sizes = dict(tensors)
    first = {"input": -1}
    last = {"input": -1}
    for k, (_, ins, out) in enumerate(ops):
        first.setdefault(out, k)
        last[out] = max(last.get(out, k), k)
        for t in ins:
            last[t] = max(last.get(t, k), k)
    last["probs"] = len(ops)
    order = [name for name, _ in tensors]
    peak = max(sum(_align16(sizes[t]) for t in order if first[t] <= k <= last[t])
               for k in range(len(ops)))
    planned = greedy_memory_plan([(_align16(sizes[t]), first[t], last[t]) for t in order])

    n_fc = 2 + B * 6
    output_channels = E + B * (3 * HK + E + F + E) + C
    num_tensors = len(tensors) + 2 * n_fc + 8
    arena = tflm_arena_from_parts(planned, output_channels, num_tensors, len(ops), 0)
    op_names = [name for name, _, _ in ops]
    return {
        "params": int(params),
        "macs": int(macs),
        "peak_activation_bytes": int(peak),
        "planned_activation_bytes": int(planned),
        "input_elements": int(length),
        "input_shape": input_shape,
        "output_elements": int(C),
        "ops": op_names,
        "non_fused_activation_ops": sum(1 for o in op_names if o in ACTIVATION_TFLITE_OP.values()),
        "output_channels": int(output_channels),
        "max_scratch_bytes": 0,
        "arena_estimate": int(arena),
        # A fórmula genérica de boards.estimate_tflite_bytes (461 B por op,
        # calibrada em convs) superestima 30-80% aqui: metade dos ops são
        # RESHAPE/TRANSPOSE baratos. Ajuste por mínimos quadrados (erro
        # relativo) em 60 .tflite do configs/ecg.toml: erro máximo de 2,6%.
        "tflite_bytes_estimate": int(params + 2.6 * output_channels + 300 * len(op_names) + 1527),
    }


def build_keras_model(config: dict, input_shape=None, num_classes=None):
    import tensorflow as tf

    input_shape = resolve_input_shape(config, input_shape)
    num_classes = int(num_classes or DEFAULT_NUM_CLASSES)
    p = _resolve_params(config, input_shape)
    act = resolve_activation(config)

    tf.keras.backend.clear_session()
    tf.keras.utils.set_random_seed(_SEED)
    L = tf.keras.layers
    b = dict(bias_initializer="random_normal")
    inputs = tf.keras.Input(input_shape, batch_size=1, name="input")
    x = L.Reshape((p["tokens"], p["patch_size"]), name="patchify")(inputs)
    x = L.Dense(p["embed_dim"], name="embed", **b)(x)
    for i in range(1, p["num_blocks"] + 1):
        att = L.MultiHeadAttention(num_heads=p["num_heads"], key_dim=p["key_dim"], name=f"mha_{i}",
                                   bias_initializer="random_normal")(x, x)
        x = L.BatchNormalization(name=f"bn_att_{i}")(L.Add(name=f"res_att_{i}")([x, att]))
        ffn = L.Dense(p["ffn_dim"], name=f"ffn1_{i}", **b)(x)
        ffn = _keras_activation_layer(tf, act, f"ffn_act_{i}")(ffn)
        ffn = L.Dense(p["embed_dim"], name=f"ffn2_{i}", **b)(ffn)
        x = L.BatchNormalization(name=f"bn_ffn_{i}")(L.Add(name=f"res_ffn_{i}")([x, ffn]))
    x = L.GlobalAveragePooling1D(name="token_mean")(x)
    outputs = L.Dense(num_classes, activation="softmax", name="classifier", **b)(x)
    return tf.keras.Model(inputs, outputs, name="ecg01")


def build_and_quantize_model(
    config: dict,
    variant_name: str,
    tmp_dir: Path,
    input_shape=DEFAULT_INPUT_SHAPE,
    num_classes=DEFAULT_NUM_CLASSES,
) -> Path:
    """Constrói o transformer configurável do ecg01 e quantiza para TFLite int8."""
    model = build_keras_model(config, input_shape, num_classes)
    return quantize_to_tflite(model, variant_name, tmp_dir)
