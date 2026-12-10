import os
from pathlib import Path

os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")

from python_scripts.dse.builders._graph import (
    ACTIVATION_GRID_KEYS,
    canonicalize_activation,
    quantize_to_tflite,
    resolve_activation,
)


# Builder de previsão de geração fotovoltaica (pvf01) — LSTM.
#
# Origem: item E5 da proposta de extensão do MLPerf Tiny (mapeamento sistemático
# de TinyML), estudos S142, S205 e S266. Dataset de referência: State Grid,
# intervalos de 15 min.
#
# Topologia de referência:
#   - Entrada: (96, 4) = 96 passos de 15 min (24 h) x 4 variáveis
#     (potência, irradiância, temperatura, umidade)
#   - LSTM 32 (devolve só o último passo) -> Dense 4 linear
#   - Saída: 4 valores (próximos 4 passos, 1 h), regressão
#
# Por que tf_keras (Keras 2 legado):
#   - Com o Keras 3 (padrão do TF 2.21) o conversor do TFLite não reconhece a
#     LSTM e a conversão termina em segmentation fault. Com o tf_keras, no mesmo
#     TF 2.21, a LSTM vira um único operador INT8 UNIDIRECTIONAL_SEQUENCE_LSTM,
#     suportado pelo TFLM. O pacote é importado diretamente; NUNCA defina
#     TF_USE_LEGACY_KERAS, que trocaria o Keras de todos os builders.
#
# Simplificações:
#   - Pesos aleatórios determinísticos (sem treino); serve para medir custo, não acurácia.
#
# Espaço de busca (fase 2). Cada chave tem um default que reproduz a
# referência acima; com o config vazio (ou só 'variant', usado pelo TOML de
# referência) sai exatamente o modelo da fase 1.
#   - window: passos de 15 min na entrada (96 = 24 h); a entrada vira (window, 4)
#   - lstm_layers: LSTMs empilhadas (1 ou 2); lstm_units_i = estado da camada i
#   - head_units: Dense oculta entre a LSTM e a saída (0 = sem, como a referência)
#   - activation / leaky_slope: ativação dessa Dense oculta. A LSTM continua com
#     tanh/sigmoid: o kernel int8 do TFLM só aceita essa combinação.
MAX_LSTM_LAYERS = 2
GRID_KEYS = ("window", "lstm_layers", "lstm_units_1", "lstm_units_2", "head_units")
OPTIONAL_GRID_KEYS = ("variant",) + ACTIVATION_GRID_KEYS
DEFAULT_INPUT_SHAPE = (96, 4)
DEFAULT_NUM_CLASSES = 4
_SEED = 72
_DEFAULTS = {"window": 96, "lstm_layers": 1, "lstm_units_1": 32, "lstm_units_2": 32, "head_units": 0}


def superseded_keys(grid: dict) -> set:
    """O TOML de referência (só 'variant') não precisa das chaves do espaço de busca."""
    return set(GRID_KEYS) if set(grid) <= {"variant"} else set()


def _check_specs(input_shape, num_classes):
    """O TOML fixa 4 variáveis por passo e 4 saídas; o nº de passos vem de 'window'."""
    if input_shape is not None and tuple(int(d) for d in input_shape) != DEFAULT_INPUT_SHAPE:
        raise ValueError(f"pvf01 só aceita input_shape {DEFAULT_INPUT_SHAPE} no TOML (o nº de passos "
                         f"varia pela chave 'window'); recebido {tuple(input_shape)}.")
    if num_classes is not None and int(num_classes) != DEFAULT_NUM_CLASSES:
        raise ValueError(f"pvf01 só aceita num_classes {DEFAULT_NUM_CLASSES}; recebido {num_classes}.")


def _resolve(config: dict) -> dict:
    p = {k: int(config[k]) if config.get(k) is not None else v for k, v in _DEFAULTS.items()}
    if not 1 <= p["lstm_layers"] <= MAX_LSTM_LAYERS:
        raise ValueError(f"lstm_layers deve estar entre 1 e {MAX_LSTM_LAYERS}; recebido {p['lstm_layers']}.")
    p["units"] = [p[f"lstm_units_{i}"] for i in range(1, p["lstm_layers"] + 1)]
    if p["window"] <= 0 or any(u <= 0 for u in p["units"]) or p["head_units"] < 0:
        raise ValueError(f"window e lstm_units devem ser positivos e head_units >= 0: {p}")
    p["act"] = resolve_activation(config)
    return p


def canonicalize(config: dict) -> dict:
    """Anula chaves inativas para que modelos iguais tenham o mesmo hash."""
    config = dict(config)
    layers = int(config.get("lstm_layers") or _DEFAULTS["lstm_layers"])
    for i in range(layers + 1, MAX_LSTM_LAYERS + 1):
        if f"lstm_units_{i}" in config:
            config[f"lstm_units_{i}"] = None
    if not config.get("head_units"):
        # Sem Dense oculta, a ativação não existe no modelo.
        for key in ACTIVATION_GRID_KEYS:
            if key in config:
                config[key] = None
    return canonicalize_activation(config)


def estimate_cost(config: dict, input_shape=None, num_classes=None) -> dict:
    """Parâmetros e MACs sem TensorFlow (os MACs batem com o .tflite).

    Por LSTM de S unidades com entrada I: 4 gates x (S x (I + S) pesos + S bias)
    parâmetros e T x 4 x S x (I + S) MACs.
    """
    _check_specs(input_shape, num_classes)
    p = _resolve(config)
    inp, params, macs = DEFAULT_INPUT_SHAPE[1], 0, 0
    for units in p["units"]:
        params += 4 * (units * (inp + units) + units)
        macs += p["window"] * 4 * units * (inp + units)
        inp = units
    if p["head_units"]:
        params += inp * p["head_units"] + p["head_units"]
        macs += inp * p["head_units"]
        inp = p["head_units"]
    params += inp * DEFAULT_NUM_CLASSES + DEFAULT_NUM_CLASSES
    macs += inp * DEFAULT_NUM_CLASSES
    return {"params": int(params), "macs": int(macs), "window": p["window"]}


def build_keras_model(config: dict, input_shape=None, num_classes=None):
    """Monta o modelo com pesos aleatórios determinísticos."""
    _check_specs(input_shape, num_classes)
    p = _resolve(config)
    # Keras 2 legado: com o Keras 3, o conversor do TF 2.21 não reconhece a LSTM.
    import tf_keras

    tf_keras.backend.clear_session()
    tf_keras.utils.set_random_seed(_SEED)
    L = tf_keras.layers
    inputs = tf_keras.Input((p["window"], DEFAULT_INPUT_SHAPE[1]), batch_size=1, name="input")
    x = inputs
    for i, units in enumerate(p["units"], start=1):
        last = i == len(p["units"])
        # Nomes da referência mantidos (camada única = "lstm").
        name = "lstm" if len(p["units"]) == 1 else f"lstm_{i}"
        x = L.LSTM(units, return_sequences=not last, bias_initializer="random_normal", name=name)(x)
    if p["head_units"]:
        act = p["act"]
        if act.name in ("relu", "sigmoid", "tanh"):
            x = L.Dense(p["head_units"], activation=act.name, bias_initializer="random_normal", name="head")(x)
        else:
            x = L.Dense(p["head_units"], bias_initializer="random_normal", name="head")(x)
            if act.name == "relu6":
                x = L.ReLU(max_value=6.0, name="head_act")(x)
            elif act.name == "leaky_relu":
                x = L.LeakyReLU(alpha=act.slope, name="head_act")(x)
            elif act.name == "hard_swish":
                # O tf_keras não tem hard_swish; o conversor reconhece esta
                # fórmula e gera o operador HARD_SWISH (conferido no TF 2.21).
                import tensorflow as tf

                x = L.Lambda(lambda t: t * tf.nn.relu6(t + 3.0) / 6.0, name="head_act")(x)
            else:
                x = L.Activation(act.name, name="head_act")(x)
    outputs = L.Dense(DEFAULT_NUM_CLASSES, bias_initializer="random_normal", name="forecast")(x)
    return tf_keras.Model(inputs, outputs, name="pvf01")


def build_and_quantize_model(
    config: dict,
    variant_name: str,
    tmp_dir: Path,
    input_shape=DEFAULT_INPUT_SHAPE,
    num_classes=DEFAULT_NUM_CLASSES,
) -> Path:
    model = build_keras_model(config, input_shape, num_classes)
    return quantize_to_tflite(model, variant_name, tmp_dir)
