"""Builder ce_odl_mlp: MLP treinado no microcontrolador (ODL, suíte estendida E2b).

ODL = On-Device Learning: a placa não só infere, ela ATUALIZA os pesos com os
dados que recebe. Cada amostra que chega pela serial (features + rótulo) passa
por forward, cálculo da perda, backpropagation e, a cada ``batch_size``
amostras, um passo do otimizador (SGD, SGD com momentum ou Adam).

Origem: E2b de modelos_propostos.md, detecção de intrusão no TON_IoT com MLP
treinado no dispositivo (S155 nRF52840, S242 RP2040, S253 ESP32/STM32). O PDF
não fixa a arquitetura; a referência (configs/ce_odl_mlp_reference.toml) é um
MLP 40 -> 32 -> 16 -> 10 com ReLU, SGD, lr 0,003, batch 1 (aprendizado online),
pré-treinado no PC e com todas as camadas treináveis na placa.

Não há caminho TFLite (o TFLM só infere): o builder gera um MyModel em C++
float32 (ver python_scripts/dse/c_models.py). Contrato com o firmware:
  - entrada: num_features floats + 1 float com o rótulo (0..num_classes-1);
  - invoke(): um passo de treino (o tempo devolvido é o de uma atualização);
  - saída: as probabilidades (softmax) do forward ANTES da atualização.
Os pesos ficam em variáveis globais: o firmware da STM32 recria o MyModel a
cada amostra, e o treino não pode recomeçar.

Métricas que o E2b pede e onde ficam:
  - tempo por atualização: medido na placa (inference_us_* do CSV);
  - acurácia após N atualizações (device_updates): simulada no PC com a
    referência em Python (``OdlReference``), que reproduz o C em float32;
  - pico de memória com gradientes e estado do otimizador: RAM estática do
    modelo (pesos treináveis + gradientes + momentos + ativações), medida
    compilando o model.cpp com o arm-none-eabi-g++ (coluna arena_estimated) e
    detalhada no JSON (weights/grads/optimizer/activations).
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from python_scripts.dse import c_models
from python_scripts.dse.builders.ce_random_forest import DATA_KEYS
from python_scripts.dse.ce_datasets import TON_IOT_FEATURES, load_tabular

MODEL_FORMAT = c_models.MODEL_FORMAT
MAX_HIDDEN = 4

NET_KEYS = ("hidden_layers", "hidden_units", "activation", "leaky_slope", "weight_init", "init_seed")
TRAIN_KEYS = (
    "trainable",
    "loss",
    "optimizer",
    "learning_rate",
    "momentum",
    "adam_beta1",
    "adam_beta2",
    "adam_eps",
    "batch_size",
    "pretrain_epochs",
    "pretrain_fraction",
    "device_updates",
)
GRID_KEYS = DATA_KEYS + NET_KEYS + TRAIN_KEYS
OPTIONAL_GRID_KEYS = tuple(f"hidden_units_{i}" for i in range(1, MAX_HIDDEN + 1))

DEFAULT_INPUT_SHAPE = (TON_IOT_FEATURES,)
DEFAULT_NUM_CLASSES = 10

_DEFAULTS = {
    "dataset": "synthetic",
    "ton_iot_target": "type",
    "num_features": TON_IOT_FEATURES,
    "num_classes": 10,
    "data_samples": 20000,
    "data_informative": 12,
    "data_class_sep": 2.0,
    "data_label_noise": 0.01,
    "data_test_fraction": 0.25,
    "data_seed": 72,
    "hidden_layers": 2,
    "hidden_units": 32,
    "activation": "relu",
    "leaky_slope": 0.1,
    "weight_init": "he",
    "init_seed": 72,
    "trainable": "all",
    "loss": "cross_entropy",
    "optimizer": "sgd",
    "learning_rate": 0.003,
    "momentum": 0.9,
    "adam_beta1": 0.9,
    "adam_beta2": 0.999,
    "adam_eps": 1e-7,
    "batch_size": 1,
    "pretrain_epochs": 20,
    "pretrain_fraction": 0.5,
    "device_updates": 1000,
}
# Larguras da referência: 32 e 16 (a camada i usa hidden_units_i se existir).
_REFERENCE_WIDTHS = {1: 32, 2: 16}

ACTIVATIONS = ("relu", "leaky_relu", "tanh", "sigmoid")
OPTIMIZERS = ("sgd", "momentum", "adam")
LOSSES = ("cross_entropy", "mse")
TRAINABLE = ("all", "last")
INITS = ("he", "xavier")


def _get(config: dict, key: str):
    value = config.get(key)
    return _DEFAULTS[key] if value is None else value


def resolve_params(config: dict, input_shape=None, num_classes=None) -> dict:
    p = {key: _get(config, key) for key in GRID_KEYS}
    if config.get("num_features") is None and input_shape:
        p["num_features"] = int(math.prod(int(d) for d in input_shape))
    if config.get("num_classes") is None and num_classes:
        p["num_classes"] = int(num_classes)
    for key in ("num_features", "num_classes", "data_samples", "data_informative", "data_seed",
                "hidden_layers", "hidden_units", "init_seed", "batch_size", "pretrain_epochs", "device_updates"):
        p[key] = int(p[key])
    for key in ("data_class_sep", "data_label_noise", "data_test_fraction", "leaky_slope", "learning_rate",
                "momentum", "adam_beta1", "adam_beta2", "adam_eps", "pretrain_fraction"):
        p[key] = float(p[key])
    if not 0 <= p["hidden_layers"] <= MAX_HIDDEN:
        raise ValueError(f"hidden_layers deve estar entre 0 e {MAX_HIDDEN}; recebido {p['hidden_layers']}")
    widths = []
    for i in range(1, p["hidden_layers"] + 1):
        value = config.get(f"hidden_units_{i}")
        if value is None:
            value = _REFERENCE_WIDTHS.get(i, p["hidden_units"]) if config.get("hidden_units") is None else p["hidden_units"]
        widths.append(int(value))
    p["widths"] = widths
    for key, options in (("activation", ACTIVATIONS), ("optimizer", OPTIMIZERS), ("loss", LOSSES),
                         ("trainable", TRAINABLE), ("weight_init", INITS)):
        if p[key] not in options:
            raise ValueError(f"{key} deve ser um de {options}; recebido {p[key]!r}")
    if min(widths, default=1) < 1 or p["batch_size"] < 1 or p["learning_rate"] <= 0:
        raise ValueError("larguras, batch_size >= 1 e learning_rate > 0.")
    if not 0 <= p["pretrain_fraction"] < 1:
        raise ValueError("pretrain_fraction deve estar em [0, 1).")
    return p


# Chaves cujo valor decide se outras chaves valem (space_report enumera estas).
CONTROL_KEYS = ("hidden_layers", "activation", "optimizer", "pretrain_epochs", "dataset")


def canonicalize(config: dict) -> dict:
    """Anula chaves sem efeito no modelo (para modelos iguais terem o mesmo hash)."""
    config = dict(config)
    layers = int(_get(config, "hidden_layers"))
    for i in range(1, MAX_HIDDEN + 1):
        if f"hidden_units_{i}" in config and i > layers:
            config[f"hidden_units_{i}"] = None
    if "hidden_units" in config:
        active = [f"hidden_units_{i}" for i in range(1, layers + 1)]
        if all(config.get(k) is not None for k in active):
            config["hidden_units"] = None
    if layers == 0:
        # Só a camada de saída: sem ativação oculta e "all" == "last".
        for key in ("activation", "trainable"):
            if key in config:
                config[key] = None
    if "leaky_slope" in config and _get(config, "activation") != "leaky_relu":
        config["leaky_slope"] = None
    optimizer = _get(config, "optimizer")
    if "momentum" in config and optimizer != "momentum":
        config["momentum"] = None
    for key in ("adam_beta1", "adam_beta2", "adam_eps"):
        if key in config and optimizer != "adam":
            config[key] = None
    if "pretrain_fraction" in config and int(_get(config, "pretrain_epochs")) == 0:
        config["pretrain_fraction"] = None
    if "ton_iot_target" in config and _get(config, "dataset") != "ton_iot":
        config["ton_iot_target"] = None
    return config


def superseded_keys(grid: dict) -> set:
    layers = max(int(v) for v in grid.get("hidden_layers", [_DEFAULTS["hidden_layers"]]))
    if all(f"hidden_units_{i}" in grid for i in range(1, layers + 1)):
        return {"hidden_units"}
    return set()


def layer_shapes(p: dict) -> list[tuple[int, int]]:
    """(entrada, saída) de cada camada densa, da entrada para a saída."""
    dims = [p["num_features"], *p["widths"], p["num_classes"]]
    return list(zip(dims[:-1], dims[1:]))


def trainable_mask(p: dict) -> list[bool]:
    n = len(layer_shapes(p))
    return [True] * n if p["trainable"] == "all" else [i == n - 1 for i in range(n)]


def memory_breakdown(p: dict) -> dict:
    """Bytes de RAM por categoria (float32), sem contar alinhamento do linker."""
    shapes = layer_shapes(p)
    mask = trainable_mask(p)
    trainable = sum(i * o + o for (i, o), t in zip(shapes, mask) if t)
    frozen = sum(i * o + o for (i, o), t in zip(shapes, mask) if not t)
    state = {"sgd": 0, "momentum": 1, "adam": 2}[p["optimizer"]] * trainable
    # Mesmas variáveis globais que generate_sources declara (testado contra o
    # .data + .bss do arm-none-eabi-gcc): g_in (features + rótulo), z de cada
    # camada, a de cada camada oculta, g_prob (saída) e um dL/dz por camada
    # a partir da primeira treinável.
    acts = (p["num_features"] + 1) + 2 * sum(o for _, o in shapes)
    first_trainable = mask.index(True)
    deltas = sum(o for k, (_, o) in enumerate(shapes) if k >= first_trainable)
    scalars = 2 + (2 if p["optimizer"] == "adam" else 0)  # g_label, g_pending (+ beta1^t, beta2^t)
    return {
        "weights_ram": 4 * trainable,
        "weights_flash_frozen": 4 * frozen,
        "grads": 4 * trainable,
        "optimizer_state": 4 * state,
        "activations": 4 * (acts + deltas),
        "other_ram": 4 * scalars,
        "total_ram": 4 * (2 * trainable + state + acts + deltas + scalars),
    }


def macs_per_update(p: dict) -> dict:
    shapes = layer_shapes(p)
    mask = trainable_mask(p)
    forward = sum(i * o for i, o in shapes)
    first = mask.index(True)
    weight_grads = sum(i * o for (i, o), t in zip(shapes, mask) if t)
    # Gradiente da entrada de cada camada acima da primeira treinável.
    input_grads = sum(i * o for k, (i, o) in enumerate(shapes) if k > first)
    return {"forward": forward, "backward": weight_grads + input_grads, "total": forward + weight_grads + input_grads}


def estimate_cost(config: dict, input_shape=None, num_classes=None) -> dict:
    p = resolve_params(config, input_shape, num_classes)
    shapes = layer_shapes(p)
    mem = memory_breakdown(p)
    params = int(sum(i * o + o for i, o in shapes))
    return {
        "params": params,
        "macs": int(macs_per_update(p)["total"]),
        "peak_activation_bytes": int(mem["total_ram"]),
        "ops": ["ODL_DENSE"] * len(shapes),
        # Flash do model.cpp: pesos float32 (treináveis em .data, congelados em
        # .rodata) + código; o código ficou entre 440 e 2.316 B em 60 modelos do
        # ce_odl_mlp.toml (arm-none-eabi-g++), abaixo de 600 B + 150 B por camada
        # (forward) + 400 B por camada treinável (backward e otimizador).
        "flash_estimate": 4 * params + 600 + 150 * len(shapes) + 400 * sum(trainable_mask(p)),
        # RAM do modelo C (.data + .bss); igual à do arm-none-eabi-g++.
        "arena_estimate": int(mem["total_ram"]),
    }


# ---------------------------------------------------------------------------
# Referência em Python (mesma conta do C, em float32)
# ---------------------------------------------------------------------------
_HOST_LIBM: dict = {}


def _host_libm_float32(fn):
    """tanhf/expf da libm do PC (a do C do run_on_host), vetorizadas, ou None.

    A tanh/exp em float64 arredondada para float32 é o valor correto, mas a libm
    erra o último bit em raros pontos. Num treino que amplifica o arredondamento,
    1 ulp vira 3e-5 em 18 passos (memory_sweep it3914); com a libm do C, a
    referência "sequential" bate com ele bit a bit.
    """
    name = {np.tanh: "tanhf", np.exp: "expf"}.get(fn)
    if name is None:
        return None
    if name not in _HOST_LIBM:
        import ctypes
        import ctypes.util

        try:
            lib = ctypes.CDLL(ctypes.util.find_library("m") or "libm.so.6")
            c_fn = getattr(lib, name)
            c_fn.restype, c_fn.argtypes = ctypes.c_float, [ctypes.c_float]
            _HOST_LIBM[name] = np.vectorize(lambda v: c_fn(float(v)), otypes=[np.float32])
        except (OSError, AttributeError):
            _HOST_LIBM[name] = None
    return _HOST_LIBM[name]


class OdlReference:
    """MLP com o mesmo forward, backward e otimizador do C gerado."""

    def __init__(self, p: dict, weights: list[np.ndarray], biases: list[np.ndarray], dtype=np.float32,
                 accumulate=None):
        self.p = p
        self.dtype = dtype
        # accumulate="sequential": soma na ordem do C gerado (float32, um termo
        # por vez, o bias primeiro) e usa a tanhf/expf da libm do PC. Com o C
        # compilado com -ffp-contract=off, dá o mesmo resultado bit a bit, até em
        # treino caótico, em que a numpy (somas em blocos) termina longe do C.
        if accumulate not in (None, "sequential"):
            raise ValueError(f"accumulate deve ser None ou 'sequential'; recebido {accumulate!r}")
        self.accumulate = accumulate
        self.W = [w.astype(dtype).copy() for w in weights]
        self.b = [b.astype(dtype).copy() for b in biases]
        self.mask = trainable_mask(p)
        self.gW = [np.zeros_like(w) for w in self.W]
        self.gb = [np.zeros_like(b) for b in self.b]
        self.mW = [np.zeros_like(w) for w in self.W]
        self.mb = [np.zeros_like(b) for b in self.b]
        self.vW = [np.zeros_like(w) for w in self.W]
        self.vb = [np.zeros_like(b) for b in self.b]
        self.pending = 0
        self.t = 0
        self.b1t = dtype(1.0)
        self.b2t = dtype(1.0)

    def _libm(self, fn, z):
        """``fn`` (np.tanh, np.exp) com o arredondamento da tanhf/expf da libm do C.

        Em float32, o np.tanh e o np.exp do numpy (SIMD) erram o último bit em
        ~1/3 dos pontos; a libm quase nunca (é o valor exato arredondado). Com
        tanh saturado e Adam, 1 ulp na ativação muda a derivada de 0 para ~1e-7,
        e o Adam transforma isso num passo de ~lr/2: a memory_sweep achou o C a
        até 0,54 desta referência em 64 passos, e a 5e-4 com esta versão.
        """
        if self.dtype == np.float32:
            host = _host_libm_float32(fn) if self.accumulate == "sequential" else None
            if host is not None:
                return host(np.asarray(z, dtype=np.float32))
            return fn(np.asarray(z, dtype=np.float64)).astype(np.float32)
        return fn(z)

    def _act(self, z):
        f = self.dtype
        a = self.p["activation"]
        if a == "relu":
            return np.maximum(z, f(0))
        if a == "leaky_relu":
            return np.where(z > 0, z, z * f(self.p["leaky_slope"])).astype(f)
        if a == "tanh":
            return self._libm(np.tanh, z).astype(f)
        return (f(1) / (f(1) + self._libm(np.exp, -z))).astype(f)

    def _dact(self, z, a):
        f = self.dtype
        name = self.p["activation"]
        if name == "relu":
            return (z > 0).astype(f)
        if name == "leaky_relu":
            return np.where(z > 0, f(1), f(self.p["leaky_slope"])).astype(f)
        if name == "tanh":
            return (f(1) - a * a).astype(f)
        return (a * (f(1) - a)).astype(f)

    def _matvec(self, A, v, bias=None):
        """A @ v (+ bias), com a ordem de soma de self.accumulate."""
        f = self.dtype
        if self.accumulate == "sequential":
            acc = np.zeros(A.shape[0], dtype=f) if bias is None else bias.astype(f).copy()
            for j in range(A.shape[1]):
                acc = (acc + (A[:, j] * v[j]).astype(f)).astype(f)
            return acc
        out = A @ v
        return out if bias is None else (out + bias).astype(f)

    def _sum(self, v):
        if self.accumulate == "sequential":
            acc = self.dtype(0)
            for value in v:
                acc = self.dtype(acc + value)
            return acc
        return v.sum(dtype=self.dtype)

    def forward(self, x):
        f = self.dtype
        acts, zs = [np.asarray(x, dtype=f)], []
        for k, (W, b) in enumerate(zip(self.W, self.b)):
            z = self._matvec(W, acts[-1], b)
            zs.append(z)
            if k < len(self.W) - 1:
                acts.append(self._act(z))
        z = zs[-1]
        e = self._libm(np.exp, (z - z.max()).astype(f)).astype(f)
        prob = (e / self._sum(e)).astype(f)
        return acts, zs, prob

    def predict(self, x):
        return self.forward(x)[2]

    def step(self, x, label: int):
        """Um invoke() do firmware: devolve as probabilidades antes da atualização."""
        f = self.dtype
        acts, zs, prob = self.forward(x)
        target = np.zeros_like(prob)
        target[int(label)] = f(1)
        if self.p["loss"] == "cross_entropy":
            delta = (prob - target).astype(f)
        else:
            n = f(len(prob))
            g = (f(2) * (prob - target) / n).astype(f)
            delta = (prob * (g - self._sum((prob * g).astype(f)))).astype(f)
        first = self.mask.index(True)
        for k in range(len(self.W) - 1, first - 1, -1):
            if self.mask[k]:
                self.gW[k] += np.outer(delta, acts[k]).astype(f)
                self.gb[k] += delta
            if k > first:
                da = self._matvec(self.W[k].T, delta).astype(f)
                delta = (da * self._dact(zs[k - 1], acts[k])).astype(f)
        self.pending += 1
        if self.pending == self.p["batch_size"]:
            self._update()
        return prob

    def _update(self):
        f = self.dtype
        p = self.p
        scale = f(1.0) / f(self.pending)
        lr = f(p["learning_rate"])
        self.t += 1
        if p["optimizer"] == "adam":
            self.b1t = f(self.b1t * f(p["adam_beta1"]))
            self.b2t = f(self.b2t * f(p["adam_beta2"]))
        for k in range(len(self.W)):
            if not self.mask[k]:
                continue
            for P, G, M, V in ((self.W, self.gW, self.mW, self.vW), (self.b, self.gb, self.mb, self.vb)):
                g = (G[k] * scale).astype(f)
                if p["optimizer"] == "sgd":
                    P[k] -= (lr * g).astype(f)
                elif p["optimizer"] == "momentum":
                    M[k] = (f(p["momentum"]) * M[k] + g).astype(f)
                    P[k] -= (lr * M[k]).astype(f)
                else:
                    b1, b2 = f(p["adam_beta1"]), f(p["adam_beta2"])
                    M[k] = (b1 * M[k] + (f(1) - b1) * g).astype(f)
                    V[k] = (b2 * V[k] + (f(1) - b2) * g * g).astype(f)
                    mhat = (M[k] / (f(1) - self.b1t)).astype(f)
                    vhat = (V[k] / (f(1) - self.b2t)).astype(f)
                    P[k] -= (lr * mhat / (np.sqrt(vhat).astype(f) + f(p["adam_eps"]))).astype(f)
                G[k][...] = 0
        self.pending = 0

    def accuracy(self, x, y) -> float:
        correct = sum(int(np.argmax(self.predict(row)) == int(label)) for row, label in zip(x, y))
        return correct / max(1, len(y))


def init_weights(p: dict) -> tuple[list[np.ndarray], list[np.ndarray]]:
    rng = np.random.default_rng(p["init_seed"])
    weights, biases = [], []
    for fan_in, fan_out in layer_shapes(p):
        std = math.sqrt(2.0 / fan_in) if p["weight_init"] == "he" else math.sqrt(2.0 / (fan_in + fan_out))
        weights.append(rng.normal(0.0, std, size=(fan_out, fan_in)).astype(np.float32))
        biases.append(np.zeros(fan_out, dtype=np.float32))
    return weights, biases


def pretrain(p: dict, data) -> tuple[list[np.ndarray], list[np.ndarray], np.ndarray, np.ndarray]:
    """Pré-treino no PC (mini-batch, todas as camadas) e o fluxo que vai para a placa.

    Devolve pesos, biases e as amostras (x, y) do "fluxo do dispositivo": a parte
    do treino que o pré-treino não viu, usada no profiling e na simulação das
    device_updates.
    """
    weights, biases = init_weights(p)
    n = len(data.x_train)
    cut = int(n * p["pretrain_fraction"]) if p["pretrain_epochs"] > 0 else 0
    x_pre, y_pre = data.x_train[:cut], data.y_train[:cut]
    x_dev, y_dev = data.x_train[cut:], data.y_train[cut:]
    if cut and p["pretrain_epochs"]:
        pre = dict(p, trainable="all", optimizer="adam", learning_rate=0.01, batch_size=32, loss="cross_entropy")
        model = _VectorMlp(pre, weights, biases)
        rng = np.random.default_rng(p["init_seed"] + 1)
        for _ in range(p["pretrain_epochs"]):
            order = rng.permutation(cut)
            for start in range(0, cut, 32):
                idx = order[start:start + 32]
                model.train_batch(x_pre[idx], y_pre[idx])
        weights, biases = model.W, model.b
    return weights, biases, x_dev.astype(np.float32), y_dev


class _VectorMlp:
    """Treino vetorizado em float32 só para o pré-treino no PC (rápido)."""

    def __init__(self, p, weights, biases):
        self.p = p
        self.W = [w.copy() for w in weights]
        self.b = [b.copy() for b in biases]
        self.m = [np.zeros_like(w) for w in self.W] + [np.zeros_like(b) for b in self.b]
        self.v = [np.zeros_like(w) for w in self.W] + [np.zeros_like(b) for b in self.b]
        self.t = 0
        self.ref = OdlReference(p, weights, biases)

    def train_batch(self, x, y):
        acts, zs = [x.astype(np.float32)], []
        for k, (W, b) in enumerate(zip(self.W, self.b)):
            z = acts[-1] @ W.T + b
            zs.append(z)
            if k < len(self.W) - 1:
                acts.append(self.ref._act(z))
        z = zs[-1]
        e = np.exp(z - z.max(axis=1, keepdims=True))
        prob = e / e.sum(axis=1, keepdims=True)
        delta = prob
        delta[np.arange(len(y)), y] -= 1.0
        delta /= len(y)
        grads_w, grads_b = [None] * len(self.W), [None] * len(self.W)
        for k in range(len(self.W) - 1, -1, -1):
            grads_w[k] = delta.T @ acts[k]
            grads_b[k] = delta.sum(axis=0)
            if k > 0:
                delta = (delta @ self.W[k]) * self.ref._dact(zs[k - 1], acts[k])
        self.t += 1
        b1, b2, lr = 0.9, 0.999, self.p["learning_rate"]
        params = self.W + self.b
        grads = grads_w + grads_b
        for i, (P, G) in enumerate(zip(params, grads)):
            self.m[i] = b1 * self.m[i] + (1 - b1) * G
            self.v[i] = b2 * self.v[i] + (1 - b2) * G * G
            mhat = self.m[i] / (1 - b1 ** self.t)
            vhat = self.v[i] / (1 - b2 ** self.t)
            P -= (lr * mhat / (np.sqrt(vhat) + 1e-7)).astype(np.float32)


# ---------------------------------------------------------------------------
# Geração de código
# ---------------------------------------------------------------------------
def _activation_c(p: dict) -> tuple[str, str]:
    """(ativação de z, derivada a partir de z e a) em C."""
    a = p["activation"]
    if a == "relu":
        return "z > 0.0f ? z : 0.0f", "z > 0.0f ? 1.0f : 0.0f"
    if a == "leaky_relu":
        s = c_models.c_float(p["leaky_slope"])
        return f"z > 0.0f ? z : z * {s}", f"z > 0.0f ? 1.0f : {s}"
    if a == "tanh":
        return "tanhf(z)", "1.0f - a * a"
    return "1.0f / (1.0f + expf(-z))", "a * (1.0f - a)"


def generate_sources(p: dict, weights, biases) -> tuple[str, str, str]:
    shapes = layer_shapes(p)
    mask = trainable_mask(p)
    n_layers = len(shapes)
    first = mask.index(True)
    data = ["#pragma once\n// Gerado por ce_odl_mlp: pesos iniciais (pré-treino ou aleatórios).\n\n"]
    for k, ((fan_in, fan_out), trainable) in enumerate(zip(shapes, mask)):
        qual = "static" if trainable else "static const"  # treinável: RAM (.data); congelada: flash
        data.append(c_models.c_array("float", f"odl_W{k}", weights[k].reshape(-1), per_line=8, qualifiers=qual))
        data.append(c_models.c_array("float", f"odl_b{k}", biases[k], per_line=8, qualifiers=qual))
    data_h = "".join(data)

    act, dact = _activation_c(p)
    lines = [
        f"// Gerado por ce_odl_mlp ({n_layers} camadas, {p['optimizer']}, batch {p['batch_size']}, "
        f"loss {p['loss']}, trainable {p['trainable']}).",
        '#include "model.h"', "", "#include <cmath>", "#include <cstdint>", "",
        '#include "c_model_data.h"', '#include "serial_io.h"', "", "namespace {",
        f"constexpr int kLayers = {n_layers};",
        f"constexpr int kBatch = {p['batch_size']};",
        f"constexpr float kLr = {c_models.c_float(p['learning_rate'])};",
        "float g_in[BALAS_MODEL_INPUTS + 1];  // features + rótulo",
        "int g_label = 0;",
        "int g_pending = 0;",
    ]
    if p["optimizer"] == "adam":
        lines += [f"constexpr float kB1 = {c_models.c_float(p['adam_beta1'])};",
                  f"constexpr float kB2 = {c_models.c_float(p['adam_beta2'])};",
                  f"constexpr float kEps = {c_models.c_float(p['adam_eps'])};",
                  "float g_b1t = 1.0f;", "float g_b2t = 1.0f;"]
    if p["optimizer"] == "momentum":
        lines.append(f"constexpr float kMu = {c_models.c_float(p['momentum'])};")
    for k, ((fan_in, fan_out), trainable) in enumerate(zip(shapes, mask)):
        lines.append(f"float g_z{k}[{fan_out}];")
        if k < n_layers - 1:
            lines.append(f"float g_a{k}[{fan_out}];")
        if trainable:
            lines += [f"float g_gW{k}[{fan_in * fan_out}];", f"float g_gb{k}[{fan_out}];"]
            if p["optimizer"] in ("momentum", "adam"):
                lines += [f"float g_mW{k}[{fan_in * fan_out}];", f"float g_mb{k}[{fan_out}];"]
            if p["optimizer"] == "adam":
                lines += [f"float g_vW{k}[{fan_in * fan_out}];", f"float g_vb{k}[{fan_out}];"]
        if k >= first:
            lines.append(f"float g_d{k}[{fan_out}];  // dL/dz da camada")
    lines.append(f"float g_prob[{shapes[-1][1]}];")
    lines.append("")
    lines.append(f"inline float act(float z) {{ return {act}; }}")
    lines.append(f"inline float dact(float z, float a) {{ (void)z; (void)a; return {dact}; }}")
    lines.append("")
    lines.append("void dense(const float *W, const float *b, const float *x, float *z, int n_in, int n_out)")
    lines.append("{")
    lines.append("    for (int o = 0; o < n_out; ++o) {")
    lines.append("        const float *row = &W[o * n_in];")
    lines.append("        float s = b[o];")
    lines.append("        for (int i = 0; i < n_in; ++i) {")
    lines.append("            s += row[i] * x[i];")
    lines.append("        }")
    lines.append("        z[o] = s;")
    lines.append("    }")
    lines.append("}")
    lines.append("")
    # Forward
    lines.append("void forward()")
    lines.append("{")
    prev = "g_in"
    for k, (fan_in, fan_out) in enumerate(shapes):
        lines.append(f"    dense(odl_W{k}, odl_b{k}, {prev}, g_z{k}, {fan_in}, {fan_out});")
        if k < n_layers - 1:
            lines.append(f"    for (int o = 0; o < {fan_out}; ++o) {{ g_a{k}[o] = act(g_z{k}[o]); }}")
            prev = f"g_a{k}"
    last = n_layers - 1
    n_cls = shapes[-1][1]
    lines += [
        f"    float m = g_z{last}[0];",
        f"    for (int c = 1; c < {n_cls}; ++c) {{ m = g_z{last}[c] > m ? g_z{last}[c] : m; }}",
        "    float sum = 0.0f;",
        f"    for (int c = 0; c < {n_cls}; ++c) {{ g_prob[c] = expf(g_z{last}[c] - m); sum += g_prob[c]; }}",
        f"    for (int c = 0; c < {n_cls}; ++c) {{ g_prob[c] = g_prob[c] / sum; }}",
        "}", "",
    ]
    # Backward
    lines.append("void backward()")
    lines.append("{")
    if p["loss"] == "cross_entropy":
        lines.append(f"    for (int c = 0; c < {n_cls}; ++c) {{ g_d{last}[c] = g_prob[c] - (c == g_label ? 1.0f : 0.0f); }}")
    else:
        lines += [
            f"    float gp[{n_cls}];",
            f"    for (int c = 0; c < {n_cls}; ++c) {{ gp[c] = 2.0f * (g_prob[c] - (c == g_label ? 1.0f : 0.0f)) / {c_models.c_float(n_cls)}; }}",
            "    float dot = 0.0f;",
            f"    for (int c = 0; c < {n_cls}; ++c) {{ dot += g_prob[c] * gp[c]; }}",
            f"    for (int c = 0; c < {n_cls}; ++c) {{ g_d{last}[c] = g_prob[c] * (gp[c] - dot); }}",
        ]
    for k in range(last, first - 1, -1):
        fan_in, fan_out = shapes[k]
        inp = "g_in" if k == 0 else f"g_a{k - 1}"
        if mask[k]:
            lines += [
                f"    for (int o = 0; o < {fan_out}; ++o) {{",
                f"        const float d = g_d{k}[o];",
                f"        float *gw = &g_gW{k}[o * {fan_in}];",
                f"        for (int i = 0; i < {fan_in}; ++i) {{ gw[i] += d * {inp}[i]; }}",
                f"        g_gb{k}[o] += d;",
                "    }",
            ]
        if k > first:
            lines += [
                f"    for (int i = 0; i < {fan_in}; ++i) {{",
                "        float s = 0.0f;",
                f"        for (int o = 0; o < {fan_out}; ++o) {{ s += odl_W{k}[o * {fan_in} + i] * g_d{k}[o]; }}",
                f"        g_d{k - 1}[i] = s * dact(g_z{k - 1}[i], g_a{k - 1}[i]);",
                "    }",
            ]
    lines += ["}", ""]
    # Update
    lines.append("void update()")
    lines.append("{")
    lines.append("    const float scale = 1.0f / static_cast<float>(g_pending);")
    if p["optimizer"] == "adam":
        lines += ["    g_b1t = g_b1t * kB1;", "    g_b2t = g_b2t * kB2;"]
    for k, ((fan_in, fan_out), trainable) in enumerate(zip(shapes, mask)):
        if not trainable:
            continue
        for kind, n in (("W", fan_in * fan_out), ("b", fan_out)):
            P, G = f"odl_{kind}{k}", f"g_g{kind}{k}"
            lines.append(f"    for (int j = 0; j < {n}; ++j) {{")
            lines.append(f"        const float g = {G}[j] * scale;")
            if p["optimizer"] == "sgd":
                lines.append(f"        {P}[j] -= kLr * g;")
            elif p["optimizer"] == "momentum":
                M = f"g_m{kind}{k}"
                lines.append(f"        {M}[j] = kMu * {M}[j] + g;")
                lines.append(f"        {P}[j] -= kLr * {M}[j];")
            else:
                M, V = f"g_m{kind}{k}", f"g_v{kind}{k}"
                lines.append(f"        {M}[j] = kB1 * {M}[j] + (1.0f - kB1) * g;")
                lines.append(f"        {V}[j] = kB2 * {V}[j] + (1.0f - kB2) * g * g;")
                lines.append(f"        const float mhat = {M}[j] / (1.0f - g_b1t);")
                lines.append(f"        const float vhat = {V}[j] / (1.0f - g_b2t);")
                lines.append(f"        {P}[j] -= kLr * mhat / (sqrtf(vhat) + kEps);")
            lines.append(f"        {G}[j] = 0.0f;")
            lines.append("    }")
    lines += ["    g_pending = 0;", "}", "}  // namespace", ""]
    lines += [
        "MyModel::MyModel() {}",
        "",
        "BALAS_STATUS MyModel::read_input()",
        "{",
        "    serial_read(reinterpret_cast<uint8_t *>(g_in), sizeof(g_in));",
        "    // Rótulo como float; limitado a [0, classes-1] antes do cast (NaN vira 0).",
        "    const float label = g_in[BALAS_MODEL_INPUTS];",
        f"    g_label = label > 0.0f ? (label < {n_cls - 1}.0f ? static_cast<int>(label + 0.5f) : {n_cls - 1}) : 0;",
        "    BALAS_RETURN(true);",
        "}",
        "",
        "BALAS_STATUS MyModel::invoke()",
        "{",
        "    // Um passo de treino: forward, backward e, a cada kBatch amostras, update.",
        "    forward();",
        "    backward();",
        "    if (++g_pending == kBatch) {",
        "        update();",
        "    }",
        "    BALAS_RETURN(true);",
        "}",
        "",
        "void MyModel::get_output(ModelOutput &output)",
        "{",
        f"    for (int c = 0; c < {n_cls} && c < output.size; ++c) {{ output.data[c] = g_prob[c]; }}",
        "}",
        "",
    ]
    cpp = "\n".join(lines)
    header = c_models.model_h(
        "ce_odl_mlp", p["num_features"], n_cls, 1,
        "Um passo de treino (forward + backward + update a cada batch_size amostras).",
    ).replace("BALAS_MODEL_INPUTS * 4", "(BALAS_MODEL_INPUTS + 1) * 4")
    return header, cpp, data_h


def build_c_model(config: dict, variant_name: str, tmp_dir: Path, input_shape=None, num_classes=None):
    p = resolve_params(config, input_shape, num_classes)
    data = load_tabular(p)
    p["num_features"], p["num_classes"] = data.n_features, data.n_classes
    weights, biases, x_dev, y_dev = pretrain(p, data)
    header, cpp, data_h = generate_sources(p, weights, biases)

    ref = OdlReference(p, weights, biases)
    eval_x, eval_y = data.x_test[:2000], data.y_test[:2000]
    acc_initial = ref.accuracy(eval_x, eval_y)
    n_updates = min(p["device_updates"], len(x_dev))
    for i in range(n_updates):
        ref.step(x_dev[i], int(y_dev[i]))
    acc_after = ref.accuracy(eval_x, eval_y)

    shapes = layer_shapes(p)
    mem = memory_breakdown(p)
    macs = macs_per_update(p)
    metrics = {
        "params": int(sum(i * o + o for i, o in shapes)),
        "macs": int(macs["total"]),
        "macs_forward": int(macs["forward"]),
        "macs_backward": int(macs["backward"]),
        "layers": [list(s) for s in shapes],
        "accuracy_initial": float(acc_initial),
        "accuracy_after_updates": float(acc_after),
        "device_updates_simulated": int(n_updates),
        "memory": mem,
        "dataset": data.source,
        "num_features": int(p["num_features"]),
        "num_classes": int(p["num_classes"]),
    }
    # Fluxo do dispositivo (features + rótulo) para o profiling na placa.
    pool = np.concatenate([x_dev, y_dev.reshape(-1, 1).astype(np.float32)], axis=1)[:512]
    cmodel = c_models.CModel(
        builder="ce_odl_mlp",
        n_inputs=p["num_features"] + 1,
        n_outputs=p["num_classes"],
        timing_repeats=1,
        model_h=header,
        model_cpp=cpp,
        data_h=data_h,
        metrics=metrics,
        sample_pool=pool.astype(np.float32),
    )
    # accumulate="sequential" soma na ordem do C: a memory_sweep compara o C com
    # ela, e a numpy só diz se o treino amplifica o arredondamento.
    cmodel.reference_factory = lambda dtype=np.float32, accumulate=None: OdlReference(
        p, weights, biases, dtype=dtype, accumulate=accumulate)
    return cmodel
