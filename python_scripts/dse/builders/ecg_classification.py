import os
from pathlib import Path

os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")

from python_scripts.dse.builders._graph import (
    ACTIVATION_GRID_KEYS,
    ACTIVATION_TFLITE_OP,
    _align16,
    batch_matmul_arena_bytes,
    canonicalize_activation,
    greedy_memory_plan,
    quantize_to_tflite,
    resolve_activation,
    tflm_arena_from_parts,
    tflm_planning_peak_bytes,
)


# Builder de classificação de batimentos de ECG (ecg01) — transformer pequeno.
#
# Origem: item E3 da proposta de extensão do MLPerf Tiny (mapeamento sistemático
# de TinyML), estudos S177 e S203. Dataset de referência: MIT-BIH Arrhythmia.
#
# Topologia de referência:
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
#   - Pesos aleatórios determinísticos (sem treino); serve para medir custo, não acurácia.
#
# Espaço de busca (fase 2). Cada chave tem um default que reproduz a
# referência acima; com o config vazio (ou só 'variant', usado pelo TOML de
# referência) sai exatamente o modelo da fase 1.
#   - patch_len: amostras por token (tokens = 256 / patch_len)
#   - d_model: dimensão de cada token (saída do embedding e dos blocos)
#   - num_blocks: blocos encoder
#   - num_heads, key_dim: cabeças da MultiHeadAttention e dimensão de cada uma
#   - ffn_mult: largura do feed-forward = d_model x ffn_mult
#   - activation / leaky_slope: ativação do feed-forward (a referência usa relu)
GRID_KEYS = ("patch_len", "d_model", "num_blocks", "num_heads", "key_dim", "ffn_mult")
OPTIONAL_GRID_KEYS = ("variant",) + ACTIVATION_GRID_KEYS
DEFAULT_INPUT_SHAPE = (256, 1)
DEFAULT_NUM_CLASSES = 5
_SEED = 72
_DEFAULTS = {"patch_len": 16, "d_model": 16, "num_blocks": 2, "num_heads": 2, "key_dim": 8, "ffn_mult": 2}


def superseded_keys(grid: dict) -> set:
    """O TOML de referência (só 'variant') não precisa das chaves do espaço de busca."""
    return set(GRID_KEYS) if set(grid) <= {"variant"} else set()


def _check_specs(input_shape, num_classes):
    """Entrada e saída são fixas: um batimento de 256 amostras e 5 classes."""
    if input_shape is not None and tuple(int(d) for d in input_shape) != DEFAULT_INPUT_SHAPE:
        raise ValueError(f"ecg01 só aceita input_shape {DEFAULT_INPUT_SHAPE}; recebido {tuple(input_shape)}.")
    if num_classes is not None and int(num_classes) != DEFAULT_NUM_CLASSES:
        raise ValueError(f"ecg01 só aceita num_classes {DEFAULT_NUM_CLASSES}; recebido {num_classes}.")


def _resolve(config: dict) -> dict:
    p = {k: int(config[k]) if config.get(k) is not None else v for k, v in _DEFAULTS.items()}
    if p["patch_len"] <= 0 or DEFAULT_INPUT_SHAPE[0] % p["patch_len"]:
        raise ValueError(f"patch_len deve dividir {DEFAULT_INPUT_SHAPE[0]}; recebido {p['patch_len']}.")
    for key in ("d_model", "num_blocks", "num_heads", "key_dim", "ffn_mult"):
        if p[key] <= 0:
            raise ValueError(f"{key} deve ser positivo; recebido {p[key]}.")
    p["tokens"] = DEFAULT_INPUT_SHAPE[0] // p["patch_len"]
    p["act"] = resolve_activation(config)
    return p


def canonicalize(config: dict) -> dict:
    """Anula leaky_slope fora do leaky_relu (mesmo modelo, mesmo hash)."""
    return canonicalize_activation(dict(config))


def _block_ops(p: dict, x_fc: str, x_res: str, tensors: list, ops: list):
    """Um bloco encoder na ordem e com a ligação que o conversor (TF 2.21) emite.

    ``tensors`` recebe (nome, bytes int8, forma); ``ops`` recebe (op, entradas,
    saída). O conversor funde a escala do BatchNorm nas FULLY_CONNECTED
    seguintes: elas leem o tensor de ANTES do MUL (``x_fc``), e o MUL só
    alimenta a soma residual (``x_res``). A FC de key vem antes da de query.
    Com 1 cabeça não há eixo de cabeça para permutar: só a key é transposta.
    Devolve (x_fc, x_res) do bloco seguinte.
    """
    T, E, H, K = p["tokens"], p["d_model"], p["num_heads"], p["key_dim"]
    F = E * p["ffn_mult"]
    n = len(ops)

    def op(name, ins, shape):
        out = f"t{n}_{len(ops)}"
        tensors.append((out, int(_prod(shape)), tuple(shape)))
        ops.append((name, ins, out))
        return out

    if H > 1:
        k = op("FULLY_CONNECTED", [x_fc], (1, T, H * K))
        k = op("RESHAPE", [k], (1, T, H, K))
        q = op("FULLY_CONNECTED", [x_fc], (1, T, H * K))
        q = op("RESHAPE", [q], (1, T, H, K))
        q = op("TRANSPOSE", [q], (1, H, T, K))
        k = op("TRANSPOSE", [k], (1, H, K, T))
        s = op("BATCH_MATMUL", [q, k], (1, H, T, T))
    else:
        # Com 1 cabeça os operandos do BATCH_MATMUL seguem 4-D (eixo de cabeça
        # de tamanho 1); a forma importa para a arena do BATCH_MATMUL.
        k = op("FULLY_CONNECTED", [x_fc], (1, T, K))
        k = op("RESHAPE", [k], (1, T, 1, K))
        q = op("FULLY_CONNECTED", [x_fc], (1, T, K))
        q = op("RESHAPE", [q], (1, 1, T, K))
        k = op("TRANSPOSE", [k], (1, 1, K, T))
        s = op("BATCH_MATMUL", [q, k], (1, 1, T, T))
    s = op("MUL", [s], tensors[-1][2])
    s = op("SOFTMAX", [s], tensors[-1][2])
    if H > 1:
        v = op("FULLY_CONNECTED", [x_fc], (1, T, H * K))
        v = op("RESHAPE", [v], (1, T, H, K))
        v = op("TRANSPOSE", [v], (1, H, T, K))
        c = op("BATCH_MATMUL", [s, v], (1, H, T, K))
        c = op("TRANSPOSE", [c], (1, T, H, K))
    else:
        v = op("FULLY_CONNECTED", [x_fc], (1, T, K))
        v = op("RESHAPE", [v], (1, 1, T, K))
        c = op("BATCH_MATMUL", [s, v], (1, 1, T, K))
    c = op("RESHAPE", [c], (1, T, H * K))
    a = op("FULLY_CONNECTED", [c], (1, T, E))
    a1 = op("ADD", [x_res, a], (1, T, E))
    m1 = op("MUL", [a1], (1, T, E))
    f = op("FULLY_CONNECTED", [a1], (1, T, F))
    if not p["act"].fused:
        f = op(ACTIVATION_TFLITE_OP[p["act"].name], [f], (1, T, F))
    f = op("FULLY_CONNECTED", [f], (1, T, E))
    a2 = op("ADD", [m1, f], (1, T, E))
    return a2, op("MUL", [a2], (1, T, E))


def _prod(shape) -> int:
    out = 1
    for d in shape:
        out *= int(d)
    return out


def estimate_cost(config: dict, input_shape=None, num_classes=None) -> dict:
    """Custo analítico sem TensorFlow; bate com o .tflite gerado.

    ``params`` conta pesos e bias de todas as Dense e as duas BatchNorm por
    bloco (multiplicador e deslocamento por canal), como o modelo Keras: é o
    número que o filtro ``params_ratio`` do TOML usa, e mudá-lo mudaria os
    modelos sorteados em cada iteração. ``params_tflite`` segue a regra do
    inspect_tflite (tensores constantes do .tflite): pesos e bias das
    FULLY_CONNECTED, mais d_model + 20 constantes compartilhadas entre os blocos
    (escala do BatchNorm, escala da atenção, formas de RESHAPE, permutações de
    TRANSPOSE e o eixo do MEAN).

    MACs, sequência de operadores, pico de ativação, ativação planejada
    (GreedyMemoryPlanner) e arena estimada são exatos (iguais ao
    inspect_tflite/estimate_tflm_arena do .tflite).
    """
    _check_specs(input_shape, num_classes)
    p = _resolve(config)
    T, P, E, H, K = p["tokens"], p["patch_len"], p["d_model"], p["num_heads"], p["key_dim"]
    F = E * p["ffn_mult"]
    B, C = p["num_blocks"], DEFAULT_NUM_CLASSES
    HK = H * K

    def dense(n_in, n_out):
        return n_in * n_out + n_out

    params = dense(P, E) + B * (3 * dense(E, HK) + dense(HK, E) + dense(E, F) + dense(F, E)
                                + 2 * 2 * E) + dense(E, C)
    params_tflite = (dense(P, E) + B * (3 * dense(E, HK) + dense(HK, E) + dense(E, F) + dense(F, E))
                     + dense(E, C) + E + 20)
    macs = T * P * E + B * (3 * T * E * HK + 2 * H * T * T * K + T * HK * E + 2 * T * E * F) + E * C

    length = DEFAULT_INPUT_SHAPE[0]
    tensors = [("input", length, (1, length, 1)), ("patch", T * P, (1, T, P)),
               ("embed", T * E, (1, T, E))]
    ops = [("RESHAPE", ["input"], "patch"), ("FULLY_CONNECTED", ["patch"], "embed")]
    x_fc = x_res = "embed"
    for _ in range(B):
        x_fc, x_res = _block_ops(p, x_fc, x_res, tensors, ops)
    tensors += [("mean", E, (1, E)), ("logits", C, (1, C)), ("probs", C, (1, C))]
    ops += [("MEAN", [x_res], "mean"), ("FULLY_CONNECTED", ["mean"], "logits"),
            ("SOFTMAX", ["logits"], "probs")]

    sizes = {name: size for name, size, _ in tensors}
    shapes = {name: shape for name, _, shape in tensors}
    first = {"input": -1}
    last = {"input": -1}
    for k_op, (_, ins, out) in enumerate(ops):
        first.setdefault(out, k_op)
        last[out] = max(last.get(out, k_op), k_op)
        for t in ins:
            last[t] = max(last.get(t, k_op), k_op)
    last["probs"] = len(ops)
    order = [name for name, _, _ in tensors]
    peak = max(sum(_align16(sizes[t]) for t in order if first[t] <= k_op <= last[t])
               for k_op in range(len(ops)))
    planned = greedy_memory_plan([(_align16(sizes[t]), first[t], last[t]) for t in order])

    # Arena, pela mesma conta do estimate_tflm_arena sobre o .tflite. As Dense
    # são por canal: nenhuma FULLY_CONNECTED pede scratch; o MEAN pede 3.
    n_fc = 2 + 6 * B
    output_channels = E + B * (3 * HK + E + F + E) + C
    num_tensors = len(tensors) + 2 * n_fc + 8
    num_scratch = 3
    # BATCH_MATMUL sem adjoints: o TFLM guarda uma cópia transposta do RHS.
    rhs = [shapes[ins[1]] for name, ins, _ in ops if name == "BATCH_MATMUL"]
    batch_matmul_extra = sum(batch_matmul_arena_bytes((), r, False, False) for r in rhs)
    planning_peak = tflm_planning_peak_bytes(num_tensors, len(tensors), num_scratch)
    arena = tflm_arena_from_parts(planned, output_channels, num_tensors, len(ops), 0,
                                  0, batch_matmul_extra, planning_peak)

    op_names = [name for name, _, _ in ops]
    return {
        "params": int(params),
        "params_tflite": int(params_tflite),
        "macs": int(macs),
        "tokens": T,
        "peak_activation_bytes": int(peak),
        "planned_activation_bytes": int(planned),
        "input_elements": int(length),
        "input_shape": DEFAULT_INPUT_SHAPE,
        "output_elements": int(C),
        "ops": op_names,
        "non_fused_activation_ops": sum(1 for o in op_names if o in ACTIVATION_TFLITE_OP.values()),
        "output_channels": int(output_channels),
        "max_scratch_bytes": 0,
        "arena_estimate": int(arena),
        # A fórmula genérica de boards.estimate_tflite_bytes (461 B por op,
        # calibrada em convs) superestima 30-80% aqui: metade dos ops são
        # RESHAPE/TRANSPOSE baratos. Coeficientes ajustados por mínimos
        # quadrados (erro relativo) em .tflite do configs/ecg01.toml.
        "tflite_bytes_estimate": int(_TFLITE_FIT[0] * params_tflite + _TFLITE_FIT[1] * output_channels
                                     + _TFLITE_FIT[2] * len(op_names) + _TFLITE_FIT[3]),
    }


# Ajuste do tamanho do .tflite (ver estimate_cost): params, canais, ops, constante.
# ~26 B por canal de saída das FC: escala float32 e zero-point int64 por canal
# (Dense por canal). Erro máximo de 1,6% em 65 modelos do ecg01.toml (10/12/2026).
_TFLITE_FIT = (1.0, 26.4, 291.5, 1612.0)


def _activation_layer(tf, act, name):
    L = tf.keras.layers
    if act.name == "relu6":
        return L.ReLU(max_value=6.0, name=name)
    if act.name == "leaky_relu":
        return L.LeakyReLU(negative_slope=act.slope, name=name)
    return L.Activation(act.name, name=name)


def build_keras_model(config: dict, input_shape=None, num_classes=None):
    """Monta o transformer com pesos aleatórios determinísticos."""
    _check_specs(input_shape, num_classes)
    p = _resolve(config)
    import tensorflow as tf

    tf.keras.backend.clear_session()
    tf.keras.utils.set_random_seed(_SEED)
    L = tf.keras.layers
    b = dict(bias_initializer="random_normal")
    d = p["d_model"]
    inputs = tf.keras.Input(DEFAULT_INPUT_SHAPE, batch_size=1, name="input")
    x = L.Reshape((p["tokens"], p["patch_len"]), name="patchify")(inputs)
    x = L.Dense(d, name="embed", **b)(x)
    for i in range(1, p["num_blocks"] + 1):
        att = L.MultiHeadAttention(num_heads=p["num_heads"], key_dim=p["key_dim"], name=f"mha_{i}",
                                   bias_initializer="random_normal")(x, x)
        x = L.BatchNormalization(name=f"bn_att_{i}")(L.Add(name=f"res_att_{i}")([x, att]))
        if p["act"].name == "relu":
            # Igual à referência da fase 1 (ReLU fundida na Dense).
            ffn = L.Dense(d * p["ffn_mult"], activation="relu", name=f"ffn1_{i}", **b)(x)
        else:
            ffn = L.Dense(d * p["ffn_mult"], name=f"ffn1_{i}", **b)(x)
            ffn = _activation_layer(tf, p["act"], f"ffn1_act_{i}")(ffn)
        ffn = L.Dense(d, name=f"ffn2_{i}", **b)(ffn)
        x = L.BatchNormalization(name=f"bn_ffn_{i}")(L.Add(name=f"res_ffn_{i}")([x, ffn]))
    x = L.GlobalAveragePooling1D(name="token_mean")(x)
    outputs = L.Dense(DEFAULT_NUM_CLASSES, activation="softmax", name="classifier", **b)(x)
    return tf.keras.Model(inputs, outputs, name="ecg01")


def build_and_quantize_model(
    config: dict,
    variant_name: str,
    tmp_dir: Path,
    input_shape=DEFAULT_INPUT_SHAPE,
    num_classes=DEFAULT_NUM_CLASSES,
) -> Path:
    model = build_keras_model(config, input_shape, num_classes)
    # Dense quantizadas por canal (os outros builders usam por tensor, como os
    # .tflite oficiais do MLPerf Tiny). Motivo: bug no kernel CMSIS-NN da
    # FULLY_CONNECTED do TFLite Micro. Com saída 3-D (uma Dense por token, como
    # as da MultiHeadAttention), profundidade múltipla de 4 e peso por tensor, o
    # kernel faz TFLITE_DCHECK_GE(buffer_conv_1x1_idx, 4) sobre o índice de um
    # scratch (0, 1, 2...) e aborta. A checagem está errada no tflite-micro
    # desde o PR #2673 (set/2024) e segue no main (nov/2026); a biblioteca da
    # NXP é compilada com os DCHECKs ligados. Com peso por canal o kernel segue
    # outro caminho, sem a checagem. Grafo, operadores e MACs não mudam.
    # Na FRDM-MCXN947: ~9,38 ms por inferência (07/12/2026).
    return quantize_to_tflite(model, variant_name, tmp_dir, per_channel_dense=True)
