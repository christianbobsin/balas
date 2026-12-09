"""Builder ce_random_forest: Random Forest em C (suíte estendida, item E2a).

Origem: E2a de modelos_propostos.md, detecção de intrusão em rede no TON_IoT
(estudos S99, S141, S151, S155, S247; S141 é o único com RF e TON_IoT). O PDF
não fixa os hiperparâmetros da floresta; a referência
(configs/ce_random_forest_reference.toml) usa 10 árvores de profundidade até 10
e os demais defaults do scikit-learn, tamanho comum em RF para MCU.

Não há caminho TFLite para árvores: o builder treina a floresta no PC
(scikit-learn), achata cada árvore e gera um MyModel em C++ (ver
python_scripts/dse/c_models.py) que o firmware das placas chama como chamaria o
TFLM. A geração é própria, nos dois formatos do emlearn:

* ``layout = "table"`` (o "loadable" do emlearn): os nós ficam em vetores
  constantes na flash (feature, limiar, filho esquerdo, filho direito) e um laço
  percorre cada árvore. Código pequeno, acesso irregular à memória.
* ``layout = "inline"`` (o "inline" do emlearn): cada árvore vira uma função de
  if/else aninhados; os limiares viram imediatos no código. Mais flash de
  código, sem leitura de tabela.

Por que não usar o emlearn direto: no modo loadable ele só aceita features
int16 e converte cada float com um cast (0,73 vira 0), o que exigiria escalar
as features no host; e o C dele depende dos cabeçalhos do pacote. O formato
gerado aqui é equivalente e a saída é conferida bit a bit contra a referência
em Python (``reference_predict``).

Comparação: ``x[f] <= limiar`` vai para a esquerda, como no scikit-learn. Ele
treina com X em float32 e guarda o limiar em float64; o limiar float32 gerado é
o maior float32 <= limiar, o que dá exatamente a mesma decisão para qualquer
entrada float32. Com ``threshold_dtype = "int16"`` features e limiares viram
inteiros (floor(x * 32767)); a decisão pode mudar perto do limiar, e a
referência em Python reproduz a mesma conta.

Votação: ``majority`` (cada árvore vota na classe mais frequente da folha, como
o emlearn com leaf_bits = 0) ou ``proba`` (média das probabilidades das folhas,
como o predict_proba do scikit-learn). A saída tem num_classes floats (fração de
votos ou probabilidade média).

Medida: uma inferência leva microssegundos, abaixo da resolução do timer da
Nordic (RTC de 32.768 Hz, ~30,5 us). O invoke() repete a predição
``timing_repeats`` vezes e o runner divide o tempo; cada amostra de profiling é
uma entrada diferente do conjunto de teste, e a distribuição dos tempos entre
amostras é a distribuição de latência pedida pelo E2a.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from python_scripts.dse import c_models
from python_scripts.dse.ce_datasets import TON_IOT_FEATURES, load_tabular

MODEL_FORMAT = c_models.MODEL_FORMAT

DATA_KEYS = (
    "dataset",
    "ton_iot_target",
    "num_features",
    "num_classes",
    "data_samples",
    "data_informative",
    "data_class_sep",
    "data_label_noise",
    "data_test_fraction",
    "data_seed",
)
FOREST_KEYS = (
    "n_estimators",
    "max_depth",
    "min_samples_split",
    "min_samples_leaf",
    "max_features",
    "max_leaf_nodes",
    "bootstrap",
    "max_samples",
    "criterion",
    "class_weight",
    "train_seed",
)
CODEGEN_KEYS = ("layout", "threshold_dtype", "voting", "timing_repeats")
GRID_KEYS = DATA_KEYS + FOREST_KEYS + CODEGEN_KEYS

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
    "n_estimators": 10,
    "max_depth": 10,
    "min_samples_split": 2,
    "min_samples_leaf": 1,
    "max_features": "sqrt",
    "max_leaf_nodes": 0,
    "bootstrap": True,
    "max_samples": 1.0,
    "criterion": "gini",
    "class_weight": "none",
    "train_seed": 72,
    "layout": "table",
    "threshold_dtype": "float",
    "voting": "majority",
    "timing_repeats": 100,
}

LAYOUTS = ("table", "inline")
THRESHOLD_DTYPES = ("float", "int16")
VOTINGS = ("majority", "proba")
CRITERIA = ("gini", "entropy", "log_loss")
INT16_SCALE = 32767.0


def _get(config: dict, key: str):
    value = config.get(key)
    return _DEFAULTS[key] if value is None else value


def _as_bool(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def resolve_params(config: dict, input_shape=None, num_classes=None) -> dict:
    p = {key: _get(config, key) for key in GRID_KEYS}
    if config.get("num_features") is None and input_shape:
        p["num_features"] = int(math.prod(int(d) for d in input_shape))
    if config.get("num_classes") is None and num_classes:
        p["num_classes"] = int(num_classes)
    for key in ("num_features", "num_classes", "data_samples", "data_informative", "data_seed",
                "n_estimators", "max_depth", "min_samples_split", "min_samples_leaf", "max_leaf_nodes",
                "train_seed", "timing_repeats"):
        p[key] = int(p[key])
    for key in ("data_class_sep", "data_label_noise", "data_test_fraction", "max_samples"):
        p[key] = float(p[key])
    p["bootstrap"] = _as_bool(p["bootstrap"])
    if p["layout"] not in LAYOUTS:
        raise ValueError(f"layout deve ser um de {LAYOUTS}; recebido {p['layout']!r}")
    if p["threshold_dtype"] not in THRESHOLD_DTYPES:
        raise ValueError(f"threshold_dtype deve ser um de {THRESHOLD_DTYPES}; recebido {p['threshold_dtype']!r}")
    if p["voting"] not in VOTINGS:
        raise ValueError(f"voting deve ser um de {VOTINGS}; recebido {p['voting']!r}")
    if p["criterion"] not in CRITERIA:
        raise ValueError(f"criterion deve ser um de {CRITERIA}; recebido {p['criterion']!r}")
    if p["n_estimators"] < 1 or p["timing_repeats"] < 1 or p["num_classes"] < 2 or p["num_features"] < 1:
        raise ValueError("n_estimators, timing_repeats, num_features >= 1 e num_classes >= 2.")
    if not 0 < p["max_samples"] <= 1:
        raise ValueError(f"max_samples deve estar em (0, 1]; recebido {p['max_samples']}")
    return p


# Chaves cujo valor decide se outras chaves valem (space_report enumera estas).
CONTROL_KEYS = ("bootstrap", "dataset", "min_samples_leaf", "min_samples_split")


def canonicalize(config: dict) -> dict:
    """max_samples só vale com bootstrap; ton_iot_target só com o dataset real.

    O sklearn usa max(min_samples_split, 2 * min_samples_leaf): um
    min_samples_split até 2 * min_samples_leaf não muda a árvore.
    """
    config = dict(config)
    if "min_samples_split" in config:
        split = int(_get(config, "min_samples_split"))
        if split <= 2 * int(_get(config, "min_samples_leaf")):
            config["min_samples_split"] = None
    if "max_samples" in config and not _as_bool(_get(config, "bootstrap")):
        config["max_samples"] = None
    if "ton_iot_target" in config and _get(config, "dataset") != "ton_iot":
        config["ton_iot_target"] = None
    return config


# ---------------------------------------------------------------------------
# Treino e achatamento
# ---------------------------------------------------------------------------
def train_forest(p: dict, data):
    from sklearn.ensemble import RandomForestClassifier

    max_features = p["max_features"]
    if isinstance(max_features, str) and max_features not in ("sqrt", "log2"):
        max_features = float(max_features)
    forest = RandomForestClassifier(
        n_estimators=p["n_estimators"],
        criterion=p["criterion"],
        max_depth=p["max_depth"] or None,
        min_samples_split=p["min_samples_split"],
        min_samples_leaf=p["min_samples_leaf"],
        max_features=max_features,
        max_leaf_nodes=p["max_leaf_nodes"] or None,
        bootstrap=p["bootstrap"],
        max_samples=p["max_samples"] if p["bootstrap"] and p["max_samples"] < 1 else None,
        class_weight=None if p["class_weight"] in ("none", None) else p["class_weight"],
        random_state=p["train_seed"],
        n_jobs=1,
    )
    forest.fit(data.x_train, data.y_train)
    return forest


def _float32_floor(value: float) -> np.float32:
    """Maior float32 <= value (mesma decisão que o limiar float64 do sklearn)."""
    f = np.float32(value)
    if float(f) > value:
        f = np.nextafter(f, np.float32(-np.inf))
    return f


def flatten_forest(forest, n_classes: int, threshold_dtype: str) -> dict:
    """Achata as árvores em vetores; filho >= 0 é nó interno, filho < 0 é folha -(id+1)."""
    feature, threshold, left, right, roots = [], [], [], [], []
    leaf_class, leaf_proba = [], []
    depths = []
    classes = list(forest.classes_)
    for estimator in forest.estimators_:
        tree = estimator.tree_
        node_map, leaf_map = {}, {}
        # Numeração em pré-ordem: o nó interno de cada árvore fica contíguo.
        order, stack = [], [(0, 0)]
        max_depth = 0
        while stack:
            node, depth = stack.pop()
            max_depth = max(max_depth, depth)
            if tree.children_left[node] == -1:
                leaf_map[node] = len(leaf_class) + len(leaf_map)
                continue
            node_map[node] = len(feature) + len(order)
            order.append(node)
            stack.append((tree.children_right[node], depth + 1))
            stack.append((tree.children_left[node], depth + 1))
        depths.append(max_depth)

        def ref(child):
            return node_map[child] if child in node_map else -(leaf_map[child] + 1)

        if order:
            roots.append(node_map[0])
        else:
            roots.append(-(leaf_map[0] + 1))
        for node in order:
            feature.append(int(tree.feature[node]))
            thr = float(tree.threshold[node])
            if threshold_dtype == "int16":
                threshold.append(int(np.clip(np.floor(np.float32(thr) * np.float32(INT16_SCALE)), -32768, 32767)))
            else:
                threshold.append(float(_float32_floor(thr)))
            left.append(ref(tree.children_left[node]))
            right.append(ref(tree.children_right[node]))
        for node, leaf_id in sorted(leaf_map.items(), key=lambda kv: kv[1]):
            counts = np.zeros(n_classes)
            values = tree.value[node][0]
            # As árvores internas do RF usam rótulos codificados 0..k-1, que
            # indexam forest.classes_ (os rótulos reais, 0..num_classes-1 aqui).
            for local, cls in enumerate(estimator.classes_):
                counts[int(classes[int(cls)])] = values[local]
            total = counts.sum()
            proba = counts / total if total > 0 else counts
            leaf_class.append(int(np.argmax(proba)))
            leaf_proba.append(proba.astype(np.float32))
    return {
        "feature": np.array(feature, dtype=np.int64),
        "threshold": np.array(threshold),
        "left": np.array(left, dtype=np.int64),
        "right": np.array(right, dtype=np.int64),
        "roots": np.array(roots, dtype=np.int64),
        "leaf_class": np.array(leaf_class, dtype=np.int64),
        "leaf_proba": np.array(leaf_proba, dtype=np.float32).reshape(len(leaf_class), n_classes),
        "depths": depths,
    }


def _quantize_features(x: np.ndarray) -> np.ndarray:
    """Mesma conta do C: floor(x * 32767) em float32, saturado em int16.

    NaN vira -32768, como no C (as comparações com NaN são falsas): sem isso, o
    cast de NaN para int16_t seria comportamento indefinido na placa.
    """
    q = np.floor(x.astype(np.float32) * np.float32(INT16_SCALE))
    with np.errstate(invalid="ignore"):
        q = np.where(q > 32767, 32767, np.where(q >= -32768, q, -32768))
    return q.astype(np.int32)


def reference_predict(flat: dict, x: np.ndarray, p: dict) -> tuple[np.ndarray, np.ndarray]:
    """Referência em Python do C gerado: (saídas float32, comparações por amostra)."""
    x = np.asarray(x, dtype=np.float32)
    xq = _quantize_features(x) if p["threshold_dtype"] == "int16" else x
    thr = flat["threshold"].astype(np.int32 if p["threshold_dtype"] == "int16" else np.float32)
    n_classes = p["num_classes"]
    n_trees = len(flat["roots"])
    outputs = np.zeros((len(x), n_classes), dtype=np.float32)
    comparisons = np.zeros(len(x), dtype=np.int64)
    for i, row in enumerate(xq):
        acc = np.zeros(n_classes, dtype=np.float32)
        for root in flat["roots"]:
            node = int(root)
            while node >= 0:
                comparisons[i] += 1
                node = int(flat["left"][node]) if row[flat["feature"][node]] <= thr[node] else int(flat["right"][node])
            leaf = -node - 1
            if p["voting"] == "majority":
                acc[flat["leaf_class"][leaf]] += np.float32(1.0)
            else:
                acc += flat["leaf_proba"][leaf]
        outputs[i] = acc * np.float32(1.0 / n_trees)
    return outputs, comparisons


# ---------------------------------------------------------------------------
# Geração de código
# ---------------------------------------------------------------------------
def _index_type(n: int) -> str:
    return "int16_t" if n < 32767 else "int32_t"


def _data_header(flat: dict, p: dict) -> str:
    n_internal = len(flat["feature"])
    n_leaves = len(flat["leaf_class"])
    idx_t = _index_type(max(n_internal, n_leaves) + 1)
    feat_t = "uint8_t" if p["num_features"] < 256 else "uint16_t"
    thr_t = "int16_t" if p["threshold_dtype"] == "int16" else "float"
    cls_t = "uint8_t" if p["num_classes"] < 256 else "uint16_t"
    parts = [
        "#pragma once\n// Gerado por ce_random_forest. Floresta achatada (ver o builder).\n#include <cstdint>\n\n",
        f"#define RF_N_TREES {len(flat['roots'])}\n#define RF_N_INTERNAL {n_internal}\n#define RF_N_LEAVES {n_leaves}\n",
        f"#define RF_N_FEATURES {p['num_features']}\n#define RF_N_CLASSES {p['num_classes']}\n",
        f"#define RF_INT16_SCALE {c_models.c_float(INT16_SCALE)}\n\n",
        f"typedef {idx_t} rf_index_t;\ntypedef {thr_t} rf_threshold_t;\n\n",
        c_models.c_array("rf_index_t", "rf_roots", flat["roots"]),
    ]
    if p["layout"] == "table":
        parts += [
            c_models.c_array(feat_t, "rf_feature", flat["feature"]),
            c_models.c_array("rf_threshold_t", "rf_threshold", flat["threshold"],
                             fmt=c_models.c_float if thr_t == "float" else (lambda v: str(int(v)))),
            c_models.c_array("rf_index_t", "rf_left", flat["left"]),
            c_models.c_array("rf_index_t", "rf_right", flat["right"]),
        ]
    if p["voting"] == "majority":
        parts.append(c_models.c_array(cls_t, "rf_leaf_class", flat["leaf_class"]))
    else:
        parts.append(c_models.c_array("float", "rf_leaf_proba", flat["leaf_proba"].reshape(-1), per_line=10))
    return "".join(parts)


def _inline_tree(flat: dict, root: int, index: int, thr_is_int: bool) -> str:
    """Função C de uma árvore: if/else aninhados que devolvem o id da folha."""
    lines = [f"static int rf_tree_{index}(const rf_feature_t *x)\n{{\n"]

    def emit(node: int, indent: int):
        pad = "    " * indent
        if node < 0:
            lines.append(f"{pad}return {-node - 1};\n")
            return
        f = int(flat["feature"][node])
        t = flat["threshold"][node]
        literal = str(int(t)) if thr_is_int else c_models.c_float(t)
        lines.append(f"{pad}if (x[{f}] <= {literal}) {{\n")
        emit(int(flat["left"][node]), indent + 1)
        lines.append(f"{pad}}} else {{\n")
        emit(int(flat["right"][node]), indent + 1)
        lines.append(f"{pad}}}\n")

    emit(root, 1)
    lines.append("}\n")
    return "".join(lines)


_MODEL_CPP = """// Gerado por ce_random_forest (layout={layout}, voting={voting}, threshold={thr}).
#include "model.h"

#include <cstdint>

#include "c_model_data.h"
#include "serial_io.h"

namespace {{
typedef {feature_t} rf_feature_t;
// Entrada como chega da serial e, com threshold int16, já quantizada.
float g_input[RF_N_FEATURES];
rf_feature_t g_features[RF_N_FEATURES];
float g_output[RF_N_CLASSES];

{tree_funcs}
inline int rf_leaf(int tree, const rf_feature_t *x)
{{
{leaf_body}
}}

void rf_predict(const rf_feature_t *x, float *out)
{{
    float acc[RF_N_CLASSES];
    for (int c = 0; c < RF_N_CLASSES; ++c) {{
        acc[c] = 0.0f;
    }}
    for (int t = 0; t < RF_N_TREES; ++t) {{
        const int leaf = rf_leaf(t, x);
{accumulate}
    }}
    const float inv = 1.0f / static_cast<float>(RF_N_TREES);
    for (int c = 0; c < RF_N_CLASSES; ++c) {{
        out[c] = acc[c] * inv;
    }}
}}
}}  // namespace

MyModel::MyModel() {{}}

BALAS_STATUS MyModel::read_input()
{{
    serial_read(reinterpret_cast<uint8_t *>(g_input), sizeof(g_input));
    for (int i = 0; i < RF_N_FEATURES; ++i) {{
{convert}
    }}
    BALAS_RETURN(true);
}}

BALAS_STATUS MyModel::invoke()
{{
    // Repete a predição: uma só leva menos que a resolução do timer. A barreira
    // impede o compilador de calcular uma vez só e reaproveitar.
    for (int r = 0; r < BALAS_TIMING_REPEATS; ++r) {{
        __asm__ volatile("" ::: "memory");
        rf_predict(g_features, g_output);
    }}
    BALAS_RETURN(true);
}}

void MyModel::get_output(ModelOutput &output)
{{
    for (int c = 0; c < RF_N_CLASSES && c < output.size; ++c) {{
        output.data[c] = g_output[c];
    }}
}}
"""


def generate_sources(flat: dict, p: dict) -> tuple[str, str, str]:
    thr_is_int = p["threshold_dtype"] == "int16"
    feature_t = "int16_t" if thr_is_int else "float"
    if p["layout"] == "table":
        tree_funcs = ""
        leaf_body = (
            "    int node = rf_roots[tree];\n"
            "    while (node >= 0) {\n"
            "        node = (x[rf_feature[node]] <= rf_threshold[node]) ? rf_left[node] : rf_right[node];\n"
            "    }\n"
            "    return -node - 1;"
        )
    else:
        funcs = []
        for index, root in enumerate(flat["roots"]):
            if root < 0:
                funcs.append(f"static int rf_tree_{index}(const rf_feature_t *x)\n{{\n    (void)x;\n    return {-int(root) - 1};\n}}\n")
            else:
                funcs.append(_inline_tree(flat, int(root), index, thr_is_int))
        tree_funcs = "\n".join(funcs)
        cases = "\n".join(f"    case {i}: return rf_tree_{i}(x);" for i in range(len(flat["roots"])))
        leaf_body = f"    switch (tree) {{\n{cases}\n    default: return 0;\n    }}"
    if p["voting"] == "majority":
        accumulate = "        acc[rf_leaf_class[leaf]] += 1.0f;"
    else:
        accumulate = (
            "        const float *proba = &rf_leaf_proba[leaf * RF_N_CLASSES];\n"
            "        for (int c = 0; c < RF_N_CLASSES; ++c) {\n"
            "            acc[c] += proba[c];\n"
            "        }"
        )
    if thr_is_int:
        convert = (
            "        float q = __builtin_floorf(g_input[i] * RF_INT16_SCALE);\n"
            "        // Satura em int16; NaN falha nas duas comparações e vira -32768.\n"
            "        q = q > 32767.0f ? 32767.0f : (q >= -32768.0f ? q : -32768.0f);\n"
            "        g_features[i] = static_cast<rf_feature_t>(q);"
        )
    else:
        convert = "        g_features[i] = g_input[i];"
    cpp = _MODEL_CPP.format(
        layout=p["layout"], voting=p["voting"], thr=p["threshold_dtype"], feature_t=feature_t,
        tree_funcs=tree_funcs, leaf_body=leaf_body, accumulate=accumulate, convert=convert,
    )
    header = c_models.model_h(
        "ce_random_forest", p["num_features"], p["num_classes"], p["timing_repeats"],
        "Roda a floresta BALAS_TIMING_REPEATS vezes na mesma entrada (o host divide o tempo).",
    )
    return header, cpp, _data_header(flat, p)


# ---------------------------------------------------------------------------
# Interface do loop de DSE
# ---------------------------------------------------------------------------
def estimate_cost(config: dict, input_shape=None, num_classes=None) -> dict:
    """Limite superior analítico (sem treinar): nós de uma árvore cheia até max_depth."""
    p = resolve_params(config, input_shape, num_classes)
    depth = p["max_depth"] or 20
    leaves_cap = 2 ** depth
    samples = max(1, int(p["data_samples"] * (1 - p["data_test_fraction"])))
    leaves = min(leaves_cap, max(1, samples // max(1, p["min_samples_leaf"])))
    if p["max_leaf_nodes"]:
        leaves = min(leaves, p["max_leaf_nodes"])
    trees = p["n_estimators"]
    nodes = trees * (2 * leaves - 1)
    internal, n_leaves = trees * (leaves - 1), trees * leaves
    thr_bytes = 2 if p["threshold_dtype"] == "int16" else 4
    leaf_bytes = 1 if p["voting"] == "majority" else 4 * p["num_classes"]
    # Flash do model.cpp (.text + .rodata + .data), calibrada com o arm-none-eabi-g++
    # em ~900 florestas do ce_random_forest.toml (memory_sweep, com os nós reais):
    # - o GCC do ARM alinha cada vetor estático a 4 B (2 árvores cheias de
    #   int16/majority deixavam 2 B de padding fora da conta);
    # - table: vetores do data.h + até 340 B de código (depende do número de
    #   árvores) -> 360;
    # - inline: até ~28,1 B (float) e ~18,6 B (int16) por nó interno (imediatos e
    #   desvios maiores nas florestas grandes) -> 30 e 20, mais ~40 B por função
    #   de árvore e uma base de 220 B (árvore de 3 nós int16/proba: 6 B de
    #   folga com 200).
    def a4(n: int) -> int:
        return (int(n) + 3) // 4 * 4

    leaves_table = a4(n_leaves * leaf_bytes)
    if p["layout"] == "table":
        idx_bytes = 2 if max(internal, n_leaves) + 1 < 32767 else 4
        feat_bytes = 1 if p["num_features"] < 256 else 2
        flash = (360 + a4(internal * feat_bytes) + a4(internal * thr_bytes)
                 + 2 * a4(internal * idx_bytes) + leaves_table + a4(trees * idx_bytes))
    else:
        flash = 220 + 40 * trees + internal * (20 if thr_bytes == 2 else 30) + leaves_table
    return {
        "params": int(nodes),
        "macs": 0,
        "comparisons": int(trees * depth),
        "peak_activation_bytes": int(4 * (p["num_features"] + p["num_classes"])),
        "ops": ["RANDOM_FOREST"],
        # Limite superior (árvores cheias) da flash do modelo C.
        "flash_estimate": int(flash),
        # RAM do modelo C (.data + .bss): g_input, g_features e g_output.
        "arena_estimate": int(4 * p["num_features"] + thr_bytes * p["num_features"] + 4 * p["num_classes"]),
    }


def build_c_model(config: dict, variant_name: str, tmp_dir: Path, input_shape=None, num_classes=None):
    p = resolve_params(config, input_shape, num_classes)
    data = load_tabular(p)
    p["num_features"], p["num_classes"] = data.n_features, data.n_classes
    forest = train_forest(p, data)
    flat = flatten_forest(forest, p["num_classes"], p["threshold_dtype"])
    header, cpp, data_h = generate_sources(flat, p)

    ref_out, comparisons = reference_predict(flat, data.x_test, p)
    ref_pred = ref_out.argmax(axis=1)
    sk_pred = forest.predict(data.x_test)
    n_internal = len(flat["feature"])
    n_leaves = len(flat["leaf_class"])
    metrics = {
        "params": int(n_internal + n_leaves),
        "macs": None,
        "n_trees": int(len(flat["roots"])),
        "n_internal_nodes": int(n_internal),
        "n_leaves": int(n_leaves),
        "max_depth_built": int(max(flat["depths"])),
        "mean_depth_built": float(np.mean(flat["depths"])),
        "comparisons_mean": float(comparisons.mean()),
        "comparisons_max": int(comparisons.max()),
        "accuracy": float((ref_pred == data.y_test).mean()),
        "sklearn_accuracy": float((sk_pred == data.y_test).mean()),
        "sklearn_agreement": float((ref_pred == sk_pred).mean()),
        "dataset": data.source,
        "num_features": int(p["num_features"]),
        "num_classes": int(p["num_classes"]),
    }
    rng = np.random.default_rng(p["data_seed"])
    pool = data.x_test[rng.permutation(len(data.x_test))[:256]]
    cmodel = c_models.CModel(
        builder="ce_random_forest",
        n_inputs=p["num_features"],
        n_outputs=p["num_classes"],
        timing_repeats=p["timing_repeats"],
        model_h=header,
        model_cpp=cpp,
        data_h=data_h,
        metrics=metrics,
        sample_pool=pool.astype(np.float32),
    )
    # Guardado para os testes compararem C x Python sem treinar de novo.
    cmodel.reference = lambda x: reference_predict(flat, x, p)[0]
    return cmodel
