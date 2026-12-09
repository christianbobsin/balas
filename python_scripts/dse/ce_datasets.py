"""Dados tabulares para os modelos ce_ que treinam (Random Forest e ODL-MLP).

Dois modos, escolhidos pela chave ``dataset`` do TOML:

* ``synthetic`` (padrão): dados sintéticos com a forma do TON_IoT de rede
  (``train_test_network.csv``): 10 classes (normal + 9 ataques) com as mesmas
  proporções do arquivo (300.000 normais, 20.000 de cada ataque e 1.043 de mitm),
  e o número de features que sobra depois do pré-processamento abaixo (40).
  Gerado com ``sklearn.datasets.make_classification`` e semente fixa: o custo do
  modelo (profundidade, nós, latência) fica realista; a acurácia não.
* ``ton_iot``: o CSV real em ``datasets/ton_iot/train_test_network.csv`` (ver o
  guia ``~/Desktop/bolsa-embarcados/guia-download-ton-iot.md``).

Pré-processamento do TON_IoT (o mesmo para os dois builders):
  - descarta ``ts``, ``src_ip`` e ``dst_ip`` (identificam a captura, não o tráfego)
    e a outra coluna de rótulo (``label`` quando o alvo é ``type``);
  - colunas de texto viram códigos inteiros (ordem alfabética das categorias);
  - ``-`` (campo vazio no CSV) vira 0;
  - cada feature é escalada para [0, 1] com mínimo e máximo do conjunto de treino
    (no teste, o valor é cortado em [0, 1]).
Todas as features saem em float32, que é o que o host manda pela serial.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from python_scripts.config import repo_root

TON_IOT_CSV = Path("datasets/ton_iot/train_test_network.csv")
TON_IOT_DROP = ("ts", "src_ip", "dst_ip")
# Classes da coluna "type" e quantas linhas cada uma tem no train_test_network.csv.
TON_IOT_CLASS_COUNTS = {
    "normal": 300000,
    "backdoor": 20000,
    "ddos": 20000,
    "dos": 20000,
    "injection": 20000,
    "mitm": 1043,
    "password": 20000,
    "ransomware": 20000,
    "scanning": 20000,
    "xss": 20000,
}
TON_IOT_FEATURES = 40  # 45 colunas - ts, src_ip, dst_ip - label - type


def require_sklearn():
    """Importa o scikit-learn ou explica como instalar (vira build_failure no loop)."""
    try:
        import sklearn  # noqa: F401
    except ImportError as exc:
        raise ImportError(
            "scikit-learn não está instalado (ce_random_forest e ce_odl_mlp precisam dele): "
            "rode 'uv sync' na raiz do balas ou 'pip install scikit-learn'"
        ) from exc


@dataclass
class TabularData:
    x_train: np.ndarray
    y_train: np.ndarray
    x_test: np.ndarray
    y_test: np.ndarray
    n_features: int
    n_classes: int
    source: str


def class_weights(n_classes: int) -> list[float]:
    """Proporções do TON_IoT para 10 classes; uniforme para outro número."""
    if n_classes == len(TON_IOT_CLASS_COUNTS):
        counts = np.array(list(TON_IOT_CLASS_COUNTS.values()), dtype=float)
        return list(counts / counts.sum())
    if n_classes == 2:
        normal = TON_IOT_CLASS_COUNTS["normal"]
        total = sum(TON_IOT_CLASS_COUNTS.values())
        return [normal / total, 1 - normal / total]
    return [1.0 / n_classes] * n_classes


def _minmax(x_train: np.ndarray, x_test: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    lo = x_train.min(axis=0)
    span = x_train.max(axis=0) - lo
    span[span == 0] = 1.0
    train = (x_train - lo) / span
    test = np.clip((x_test - lo) / span, 0.0, 1.0)
    return train.astype(np.float32), test.astype(np.float32)


def synthetic_ton_iot(
    n_samples: int,
    n_features: int,
    n_classes: int,
    informative: int,
    class_sep: float,
    label_noise: float,
    test_fraction: float,
    seed: int,
) -> TabularData:
    require_sklearn()
    from sklearn.datasets import make_classification
    from sklearn.model_selection import train_test_split

    informative = max(2, min(int(informative), n_features))
    # make_classification exige n_classes * clusters <= 2 ** informative.
    while n_classes * 2 > 2 ** informative and informative < n_features:
        informative += 1
    x, y = make_classification(
        n_samples=int(n_samples),
        n_features=int(n_features),
        n_informative=informative,
        n_redundant=min(max(0, (n_features - informative) // 4), n_features - informative),
        n_classes=int(n_classes),
        n_clusters_per_class=2,
        weights=class_weights(int(n_classes)),
        class_sep=float(class_sep),
        flip_y=float(label_noise),
        random_state=int(seed),
    )
    x_tr, x_te, y_tr, y_te = train_test_split(
        x, y, test_size=float(test_fraction), random_state=int(seed), stratify=None
    )
    x_tr, x_te = _minmax(x_tr.astype(np.float64), x_te.astype(np.float64))
    return TabularData(x_tr, y_tr.astype(np.int64), x_te, y_te.astype(np.int64),
                       int(n_features), int(n_classes), "synthetic")


def _is_number(value: str) -> bool:
    if value in ("-", ""):
        return True
    try:
        float(value)
    except ValueError:
        return False
    return True


def load_ton_iot(path: Path, target: str, n_samples: int, test_fraction: float, seed: int) -> TabularData:
    """Carrega e pré-processa o train_test_network.csv (ver docstring do módulo).

    Só com o módulo csv e numpy (o balas não usa pandas). Duas passadas para não
    guardar as 461 mil linhas em memória:
      1. conta as linhas e descobre quais colunas têm texto;
      2. guarda só as linhas sorteadas (data_samples) e, das colunas de texto,
         as categorias do arquivo inteiro (o código não depende do sorteio).
    """
    import csv

    require_sklearn()
    from sklearn.model_selection import train_test_split

    if target not in ("type", "label"):
        raise ValueError(f"ton_iot_target deve ser 'type' ou 'label'; recebido {target!r}")
    other = "label" if target == "type" else "type"

    def rows():
        with Path(path).open(newline="", encoding="utf-8", errors="replace") as f:
            reader = csv.reader(f)
            yield [h.strip() for h in next(reader)]
            for row in reader:
                if row:
                    yield [v.strip() for v in row]

    stream = rows()
    header = next(stream)
    if target not in header:
        raise ValueError(f"{path}: coluna {target!r} ausente (é o train_test_network.csv?)")
    keep_cols = [i for i, name in enumerate(header) if name not in (*TON_IOT_DROP, target, other)]
    text_cols: set[int] = set()
    n_rows = 0
    for row in stream:
        n_rows += 1
        for i in keep_cols:
            if i not in text_cols and not _is_number(row[i] if i < len(row) else ""):
                text_cols.add(i)

    rng = np.random.default_rng(seed)
    if n_samples and n_samples < n_rows:
        selected = set(int(k) for k in rng.choice(n_rows, size=int(n_samples), replace=False))
    else:
        selected = None
    categories: dict[int, set] = {i: set() for i in text_cols}
    kept_rows = []
    stream = rows()
    next(stream)
    for k, row in enumerate(stream):
        for i in text_cols:
            categories[i].add(row[i] if i < len(row) else "")
        if selected is None or k in selected:
            kept_rows.append(row)
    codes = {i: {c: n for n, c in enumerate(sorted(values))} for i, values in categories.items()}

    def encode(row, i):
        value = row[i] if i < len(row) else ""
        if i in codes:
            return codes[i][value]
        return 0.0 if value in ("-", "") else float(value)

    x = np.array([[encode(row, i) for i in keep_cols] for row in kept_rows], dtype=np.float64)
    target_col = header.index(target)
    y_raw = [row[target_col] for row in kept_rows]
    classes = sorted(set(y_raw))
    class_index = {c: n for n, c in enumerate(classes)}
    y = np.array([class_index[v] for v in y_raw], dtype=np.int64)
    x_tr, x_te, y_tr, y_te = train_test_split(x, y, test_size=float(test_fraction), random_state=int(seed))
    x_tr, x_te = _minmax(x_tr, x_te)
    return TabularData(x_tr, y_tr, x_te, y_te, len(keep_cols), len(classes), f"ton_iot:{Path(path).name}")


def load_tabular(p: dict) -> TabularData:
    """Dados conforme as chaves data_* resolvidas pelo builder."""
    if p["dataset"] == "ton_iot":
        path = Path(p.get("dataset_path") or TON_IOT_CSV)
        if not path.is_absolute():
            path = repo_root() / path
        if not path.exists():
            raise FileNotFoundError(
                f"TON_IoT não encontrado em {path}. Baixe com o guia "
                "~/Desktop/bolsa-embarcados/guia-download-ton-iot.md ou use dataset = \"synthetic\"."
            )
        return load_ton_iot(path, p["ton_iot_target"], p["data_samples"], p["data_test_fraction"], p["data_seed"])
    if p["dataset"] != "synthetic":
        raise ValueError(f"dataset deve ser 'synthetic' ou 'ton_iot'; recebido {p['dataset']!r}")
    return synthetic_ton_iot(
        p["data_samples"], p["num_features"], p["num_classes"], p["data_informative"],
        p["data_class_sep"], p["data_label_noise"], p["data_test_fraction"], p["data_seed"],
    )
