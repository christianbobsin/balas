import os
from pathlib import Path

os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")

from python_scripts.dse.builders._graph import (
    ACTIVATION_GRID_KEYS,
    GraphSpec,
    build_keras,
    canonicalize_activation,
    quantize_to_tflite,
    resolve_activation,
)


# Builder DSE de Human Activity Recognition (har01): CNN 1D sobre sinais inerciais.
#
# Origem: item E1 da proposta de extensão do MLPerf Tiny (mapeamento sistemático
# de TinyML), estudos S29, S148, S162, S165 e S265. Dataset de referência: UCI-HAR.
#
# Topologia de referência (defaults; 9.926 params, 452.992 MACs):
#   - Entrada: (128, 1, 9) = 128 amostras (2,56 s a 50 Hz) x 9 canais inerciais brutos
#   - Conv (5x1) 16 -> BN -> ReLU -> MaxPool (2x1)
#   - Conv (5x1) 32 -> BN -> ReLU -> MaxPool (2x1)
#   - Conv (3x1) 64 -> BN -> ReLU
#   - AvgPool global -> Flatten -> Dense 6 softmax
#
# A convolução 1D é feita com Conv2D de kernel (k, 1) sobre entrada (T, 1, C):
# gera CONV_2D diretamente, sem os RESHAPE/EXPAND_DIMS que o Conv1D do Keras insere.
# Pesos aleatórios determinísticos (sem treino): mede custo, não acurácia.
#
# O grid varia o que é próprio de série temporal (janela, kernels no eixo do
# tempo, forma de reduzir a resolução temporal) além de profundidade, largura e
# ativação. Também contém o molde do TinyTNAS (S265): conv separável kernel 3,
# MaxPool depois de cada bloco, canais x1,5 por bloco e Dense oculta na cabeça.
#
# Bloco i (1..conv_blocks):
#   - standard:  Conv (k x 1) -> BN -> act
#   - separable: DepthwiseConv (k x 1) -> BN -> act -> Conv 1x1 -> BN -> act
#   - kernel: kernel_first no bloco 1, kernel_last no último, kernel_mid nos demais.
#   - canais: base_channels no bloco 1; depois int(anterior * channel_growth).
#   - se i <= downsample_blocks, o bloco reduz o tempo pela metade ao final:
#     maxpool/avgpool (2x1) depois do bloco, ou stride 2 na conv (no depthwise,
#     se separável). downsample_blocks é limitado a conv_blocks - 1 (o último
#     bloco nunca reduz, como na referência).
GRID_KEYS = (
    "conv_blocks",
    "base_channels",
    "channel_growth",
    "kernel_first",
    "kernel_mid",
    "kernel_last",
)

OPTIONAL_GRID_KEYS = (
    "conv_type",
    "downsample",
    "downsample_blocks",
    "dense_units",
    "window_length",
) + ACTIVATION_GRID_KEYS

CONTROL_KEYS = ("activation", "conv_blocks", "downsample", "downsample_blocks")

DEFAULT_INPUT_SHAPE = (128, 1, 9)
DEFAULT_NUM_CLASSES = 6

CONV_TYPES = ("standard", "separable")
DOWNSAMPLES = ("maxpool", "stride", "avgpool")

_DEFAULTS = {
    "conv_blocks": 3,
    "base_channels": 16,
    "channel_growth": 2.0,
    "kernel_first": 5,
    "kernel_mid": 5,
    "kernel_last": 3,
    "conv_type": "standard",
    "downsample": "maxpool",
    "downsample_blocks": 2,
    "dense_units": 0,
}


def _get(config: dict, key: str):
    value = config.get(key)
    return _DEFAULTS[key] if value is None else value


def _resolve_params(config: dict) -> dict:
    p = {
        "blocks": int(_get(config, "conv_blocks")),
        "base_channels": int(_get(config, "base_channels")),
        "growth": float(_get(config, "channel_growth")),
        "kernel_first": int(_get(config, "kernel_first")),
        "kernel_mid": int(_get(config, "kernel_mid")),
        "kernel_last": int(_get(config, "kernel_last")),
        "conv_type": str(_get(config, "conv_type")),
        "downsample": str(_get(config, "downsample")),
        "downsample_blocks": int(_get(config, "downsample_blocks")),
        "dense_units": int(_get(config, "dense_units")),
    }
    if p["blocks"] < 2:
        raise ValueError(f"conv_blocks deve ser >= 2; recebido {p['blocks']}.")
    if p["base_channels"] < 1 or p["growth"] < 1.0:
        raise ValueError("base_channels deve ser >= 1 e channel_growth >= 1.")
    if p["conv_type"] not in CONV_TYPES:
        raise ValueError(f"conv_type deve ser um de {CONV_TYPES}; recebido {p['conv_type']!r}.")
    if p["downsample"] not in DOWNSAMPLES:
        raise ValueError(f"downsample deve ser um de {DOWNSAMPLES}; recebido {p['downsample']!r}.")
    if p["downsample_blocks"] < 0 or p["dense_units"] < 0:
        raise ValueError("downsample_blocks e dense_units devem ser >= 0.")
    p["downsample_blocks"] = min(p["downsample_blocks"], p["blocks"] - 1)
    return p


def canonicalize(config: dict) -> dict:
    """Anula/normaliza chaves inativas para que modelos iguais tenham o mesmo hash."""
    config = canonicalize_activation(dict(config))
    blocks = int(_get(config, "conv_blocks"))
    if config.get("downsample_blocks") is not None:
        # O último bloco nunca reduz: valores acima de blocks - 1 são o mesmo modelo.
        config["downsample_blocks"] = min(int(config["downsample_blocks"]), blocks - 1)
    if "downsample" in config and int(_get(config, "downsample_blocks")) == 0:
        config["downsample"] = None
    if "kernel_mid" in config and blocks <= 2:
        config["kernel_mid"] = None
    return config


def resolve_input_shape(config: dict, input_shape=None) -> tuple[int, ...]:
    shape = tuple(int(d) for d in (input_shape or DEFAULT_INPUT_SHAPE))
    window = config.get("window_length")
    if window is not None:
        window = int(window)
        if window < 8:
            raise ValueError(f"window_length deve ser >= 8; recebido {window}.")
        shape = (window,) + shape[1:]
    return shape


def _channels(p: dict) -> list[int]:
    out = [p["base_channels"]]
    for _ in range(p["blocks"] - 1):
        out.append(int(out[-1] * p["growth"]))
    return out


def architecture(config: dict, input_shape=None, num_classes=None) -> GraphSpec:
    p = _resolve_params(config)
    input_shape = resolve_input_shape(config, input_shape)
    num_classes = int(num_classes or DEFAULT_NUM_CLASSES)
    act = resolve_activation(config)
    g = GraphSpec(input_shape, name="har_cnn1d_variant")

    x = g.input
    channels = _channels(p)
    for i, filters in enumerate(channels, 1):
        if i == 1:
            k = p["kernel_first"]
        elif i == p["blocks"]:
            k = p["kernel_last"]
        else:
            k = p["kernel_mid"]
        reduce = i <= p["downsample_blocks"]
        stride = (2, 1) if reduce and p["downsample"] == "stride" else (1, 1)
        if p["conv_type"] == "standard":
            x = g.conv(f"conv_{i}", x, filters, (k, 1), stride)
            x = g.bn(f"bn_{i}", x)
            x = g.act(f"act_{i}", x, act)
        else:
            x = g.dwconv(f"dw_{i}", x, (k, 1), stride)
            x = g.bn(f"dw_bn_{i}", x)
            x = g.act(f"dw_act_{i}", x, act)
            x = g.conv(f"pw_{i}", x, filters, (1, 1))
            x = g.bn(f"pw_bn_{i}", x)
            x = g.act(f"pw_act_{i}", x, act)
        if reduce and p["downsample"] == "maxpool":
            x = g.maxpool(f"maxpool_{i}", x, (2, 1))
        elif reduce and p["downsample"] == "avgpool":
            x = g.avgpool(f"avgpool_{i}", x, (2, 1))

    # Cabeça: AveragePooling2D do tamanho do mapa (como nos builders do MLPerf
    # Tiny; GlobalAveragePooling2D viraria MEAN) + Flatten + Dense opcional + Dense.
    x = g.avgpool("head_pool", x, g.shape(x)[:2])
    x = g.flatten("head_flatten", x)
    if p["dense_units"]:
        x = g.dense("hidden", x, p["dense_units"], bias_initializer="random_normal")
        x = g.act("hidden_act", x, act)
    g.dense("classifier", x, num_classes, activation="softmax", bias_initializer="random_normal")
    return g


def estimate_cost(config: dict, input_shape=None, num_classes=None) -> dict:
    """Custo analítico (params, MACs, pico de ativação, ops) sem TensorFlow."""
    return architecture(config, input_shape, num_classes).summary()


def build_keras_model(config: dict, input_shape=None, num_classes=None):
    import tensorflow as tf

    tf.keras.backend.clear_session()
    return build_keras(architecture(config, input_shape, num_classes), "har_cnn1d_variant")


def build_and_quantize_model(
    config: dict,
    variant_name: str,
    tmp_dir: Path,
    input_shape=DEFAULT_INPUT_SHAPE,
    num_classes=DEFAULT_NUM_CLASSES,
) -> Path:
    """Constrói a CNN 1D configurável do har01 e quantiza para TFLite int8."""
    model = build_keras_model(config, input_shape, num_classes)
    return quantize_to_tflite(model, variant_name, tmp_dir)
