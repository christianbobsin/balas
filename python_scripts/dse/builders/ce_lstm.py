import os
from pathlib import Path

os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")

from python_scripts.dse.builders._graph import (
    lstm_arena_bytes,
    quantize_to_tflite,
    tflm_arena_from_parts,
    tflm_planning_peak_bytes,
)


# Builder ce_lstm — LSTM para séries temporais (suíte estendida, item E5).
#
# Origem: item E5 de docs (modelos_propostos.md), estudos S142, S205 e S266
# (previsão fotovoltaica em ESP32-S3, ESP32 e STM32F429). É a versão
# parametrizável do pvf01: com os defaults, gera a MESMA rede do pvf01
# (entrada 96x4 -> LSTM 32 -> Dense 4; 4.941 params no .tflite, 442.496 MACs).
#
# Topologia:
#   entrada (window_steps, num_features)
#   -> num_layers x LSTM (as do meio devolvem a sequência inteira; a última só o
#      último passo, que o conversor vira um STRIDED_SLICE)
#   -> [Dense head_units + head_activation, se head_units > 0]
#   -> Dense forecast_steps linear (regressão)
#
# Chaves do grid (todas obrigatórias no TOML; ver configs/ce_lstm*.toml):
#   window_steps, num_features, num_layers, lstm_units, head_units,
#   head_activation, forecast_steps, unit_forget_bias, weight_seed
# Opcionais: lstm_units_1 .. lstm_units_4 (largura de cada camada; sem elas,
#   todas usam lstm_units).
#
# Fixos de propósito (não são knobs):
#   - Portas com sigmoid e célula com tanh: o kernel int8 fundido do TFLM
#     (UNIDIRECTIONAL_SEQUENCE_LSTM) só implementa essas ativações.
#   - Unidirecional e sem peephole/projeção: é o que o conversor funde num
#     único operador INT8 a partir do tf_keras.
#
# Por que tf_keras (Keras 2 legado): ver pv_forecasting.py. Com o Keras 3 o
# conversor do TF 2.21 não reconhece a LSTM. NUNCA defina TF_USE_LEGACY_KERAS.
#
# Pesos aleatórios determinísticos (weight_seed): serve para medir custo, não
# acurácia, como os outros builders do balas.

MAX_LAYERS = 4
# Sem "linear": duas Dense lineares seguidas são uma Dense só, e o conversor
# reorganiza os pesos (o .tflite deixa de bater com o custo analítico).
HEAD_ACTIVATIONS = ("relu", "relu6", "tanh", "sigmoid")
# relu/relu6 são fundidas na FULLY_CONNECTED; tanh/sigmoid viram operador próprio.
_UNFUSED_ACTIVATION_OPS = {"tanh": "TANH", "sigmoid": "LOGISTIC"}

GRID_KEYS = (
    "window_steps",
    "num_features",
    "num_layers",
    "lstm_units",
    "head_units",
    "head_activation",
    "forecast_steps",
    "unit_forget_bias",
    "weight_seed",
)
OPTIONAL_GRID_KEYS = tuple(f"lstm_units_{i}" for i in range(1, MAX_LAYERS + 1))

DEFAULT_INPUT_SHAPE = (96, 4)
DEFAULT_NUM_CLASSES = 4

# Valores que reproduzem o pvf01 (spec balas do E5).
_DEFAULTS = {
    "window_steps": 96,
    "num_features": 4,
    "num_layers": 1,
    "lstm_units": 32,
    "head_units": 0,
    "head_activation": "relu",
    "forecast_steps": 4,
    "unit_forget_bias": True,
    "weight_seed": 72,
}

# Constantes que o conversor cria além dos pesos: o STRIDED_SLICE que pega o
# último passo da última LSTM tem 3 vetores int32 de 3 elementos (begin, end,
# strides); cada LSTM tem 2 tensores de estado variáveis (oculto e célula) de
# 'units' elementos, que o inspect_tflite conta como parâmetros.
_STRIDED_SLICE_CONSTS = 9


def _get(config: dict, key: str):
    value = config.get(key)
    return _DEFAULTS[key] if value is None else value


def _as_bool(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def resolve_params(config: dict, input_shape=None, num_classes=None) -> dict:
    """Valores efetivos. O grid manda; sem a chave no grid, vale o model_specs do TOML."""
    shape = tuple(int(d) for d in input_shape) if input_shape else DEFAULT_INPUT_SHAPE
    if len(shape) != 2:
        raise ValueError(f"ce_lstm espera input_shape (passos, features); recebido {shape}.")
    steps = int(config["window_steps"]) if config.get("window_steps") is not None else shape[0]
    features = int(config["num_features"]) if config.get("num_features") is not None else shape[1]
    horizon = config.get("forecast_steps")
    horizon = int(horizon) if horizon is not None else int(num_classes or _DEFAULTS["forecast_steps"])
    layers = int(_get(config, "num_layers"))
    if not 1 <= layers <= MAX_LAYERS:
        raise ValueError(f"num_layers deve estar entre 1 e {MAX_LAYERS}; recebido {layers}.")
    base_units = int(_get(config, "lstm_units"))
    units = []
    for i in range(1, layers + 1):
        value = config.get(f"lstm_units_{i}")
        units.append(base_units if value is None else int(value))
    head_units = int(_get(config, "head_units"))
    head_activation = str(_get(config, "head_activation"))
    if head_activation not in HEAD_ACTIVATIONS:
        raise ValueError(f"head_activation {head_activation!r} inválida; opções: {HEAD_ACTIVATIONS}.")
    for name, value in (("window_steps", steps), ("num_features", features), ("forecast_steps", horizon)):
        if value < 1:
            raise ValueError(f"{name} deve ser >= 1; recebido {value}.")
    if min(units) < 1 or head_units < 0:
        raise ValueError(f"larguras inválidas: lstm={units} head={head_units}.")
    return {
        "steps": steps,
        "features": features,
        "units": units,
        "head_units": head_units,
        "head_activation": head_activation,
        "horizon": horizon,
        "unit_forget_bias": _as_bool(_get(config, "unit_forget_bias")),
        "seed": int(_get(config, "weight_seed")),
    }


# Chaves cujo valor decide se outras chaves valem (space_report enumera estas).
CONTROL_KEYS = ("num_layers", "head_units")


def canonicalize(config: dict) -> dict:
    """Anula chaves sem efeito (larguras de camadas inexistentes, ativação sem head)."""
    config = dict(config)
    layers = int(_get(config, "num_layers"))
    for i in range(1, MAX_LAYERS + 1):
        key = f"lstm_units_{i}"
        if key in config and i > layers:
            config[key] = None
    if "lstm_units" in config:
        active = [f"lstm_units_{i}" for i in range(1, layers + 1)]
        if all(config.get(k) is not None for k in active):
            config["lstm_units"] = None
    if "head_activation" in config and int(_get(config, "head_units")) == 0:
        config["head_activation"] = None
    return config


def superseded_keys(grid: dict) -> set:
    """lstm_units não tem efeito se todas as larguras por camada estão no grid."""
    layers = max(int(v) for v in grid.get("num_layers", [_DEFAULTS["num_layers"]]))
    if all(f"lstm_units_{i}" in grid for i in range(1, layers + 1)):
        return {"lstm_units"}
    return set()


def estimate_cost(config: dict, input_shape=None, num_classes=None) -> dict:
    """Custo analítico sem TensorFlow; params e MACs batem com o .tflite gerado."""
    p = resolve_params(config, input_shape, num_classes)
    params = 0
    macs = 0
    peak = 0
    ops = []
    in_dim = p["features"]
    seq_bytes = p["steps"] * in_dim  # int8
    for index, units in enumerate(p["units"]):
        last = index == len(p["units"]) - 1
        params += 4 * (units * (in_dim + units) + units) + 2 * units
        macs += p["steps"] * 4 * units * (in_dim + units)
        out_bytes = p["steps"] * units
        peak = max(peak, seq_bytes + out_bytes)
        ops.append("UNIDIRECTIONAL_SEQUENCE_LSTM")
        seq_bytes = out_bytes
        in_dim = units
    params += _STRIDED_SLICE_CONSTS
    ops.append("STRIDED_SLICE")
    vec = in_dim
    if p["head_units"] > 0:
        params += vec * p["head_units"] + p["head_units"]
        macs += vec * p["head_units"]
        ops.append("FULLY_CONNECTED")
        if p["head_activation"] in _UNFUSED_ACTIVATION_OPS:
            ops.append(_UNFUSED_ACTIVATION_OPS[p["head_activation"]])
        vec = p["head_units"]
    params += vec * p["horizon"] + p["horizon"]
    macs += vec * p["horizon"]
    ops.append("FULLY_CONNECTED")
    # Arena do TFLM com as mesmas partes que o tflite_inspect lê do .tflite
    # (estimate_tflm_arena): a 1ª LSTM tem entrada, 8 pesos, 4 bias, 2 estados e
    # saída (16 tensores), as seguintes 15; STRIDED_SLICE 4; cada FC 3; cada
    # ativação fora do FC 1. O planner de uma cadeia usa o pico (entrada + saída).
    n_lstm = len(p["units"])
    n_fc = 1 + (p["head_units"] > 0)
    tensors = 1 + 15 * n_lstm + 4 + 3 * n_fc + (len(ops) - n_lstm - 1 - n_fc)
    arena = tflm_arena_from_parts(
        peak, p["head_units"] + p["horizon"], tensors, len(ops), 0,
        lstm_extra=sum(lstm_arena_bytes(1, units) for units in p["units"]),
        planning_peak=tflm_planning_peak_bytes(tensors, len(ops) + 1, 3 * n_lstm),
    )
    return {
        "params": int(params),
        "macs": int(macs),
        "peak_activation_bytes": int(peak),
        "ops": ops,
        "output_channels": int(sum(p["units"]) + p["head_units"] + p["horizon"]),
        "arena_estimate": int(arena),
    }


def build_keras_model(config: dict, input_shape=None, num_classes=None):
    p = resolve_params(config, input_shape, num_classes)
    # Keras 2 legado: com o Keras 3, o conversor do TF 2.21 não reconhece a LSTM.
    import tf_keras

    tf_keras.backend.clear_session()
    tf_keras.utils.set_random_seed(p["seed"])
    L = tf_keras.layers
    inputs = tf_keras.Input((p["steps"], p["features"]), batch_size=1, name="input")
    x = inputs
    for index, units in enumerate(p["units"]):
        last = index == len(p["units"]) - 1
        x = L.LSTM(
            units,
            return_sequences=not last,
            unit_forget_bias=p["unit_forget_bias"],
            bias_initializer="random_normal",
            name="lstm" if index == 0 else f"lstm_{index + 1}",
        )(x)
    if p["head_units"] > 0:
        x = L.Dense(
            p["head_units"], activation=p["head_activation"], bias_initializer="random_normal", name="head"
        )(x)
    outputs = L.Dense(p["horizon"], bias_initializer="random_normal", name="forecast")(x)
    return tf_keras.Model(inputs, outputs, name="ce_lstm")


def build_and_quantize_model(
    config: dict,
    variant_name: str,
    tmp_dir: Path,
    input_shape=DEFAULT_INPUT_SHAPE,
    num_classes=DEFAULT_NUM_CLASSES,
) -> Path:
    model = build_keras_model(config, input_shape, num_classes)
    return quantize_to_tflite(model, variant_name, tmp_dir)
