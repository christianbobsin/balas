import os
from pathlib import Path

os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")

from python_scripts.dse.builders._graph import (
    ACTIVATION_GRID_KEYS,
    canonicalize_activation,
    quantize_to_tflite,
    resolve_activation,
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


def estimate_cost(config: dict, input_shape=None, num_classes=None) -> dict:
    """Parâmetros e MACs sem TensorFlow (os MACs batem com o .tflite).

    Parâmetros contam pesos e bias de todas as Dense (embedding, Q, K, V, saída
    da atenção, feed-forward, classificador) e as duas BatchNorm por bloco
    (multiplicador e deslocamento por canal), como o modelo Keras.
    """
    _check_specs(input_shape, num_classes)
    p = _resolve(config)
    n, d, h, k = p["tokens"], p["d_model"], p["num_heads"], p["key_dim"]
    f = d * p["ffn_mult"]
    params = p["patch_len"] * d + d
    macs = n * p["patch_len"] * d
    for _ in range(p["num_blocks"]):
        params += 4 * d * h * k + 3 * h * k + d           # Q, K, V e saída da atenção
        params += d * f + f + f * d + d                   # feed-forward
        params += 2 * 2 * d                               # 2 BatchNorm
        macs += n * 4 * d * h * k                         # projeções Q, K, V e saída
        macs += 2 * h * n * n * k                         # Q x K^T e pesos x V
        macs += 2 * n * d * f                             # feed-forward
    params += d * DEFAULT_NUM_CLASSES + DEFAULT_NUM_CLASSES
    macs += d * DEFAULT_NUM_CLASSES
    return {"params": int(params), "macs": int(macs), "tokens": n}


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
