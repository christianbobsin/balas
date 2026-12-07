"""
Coordenadas paralelas (HiPlot) dos resultados do DSE CPU x NPU.

Gera um HTML interativo por modelo a partir de artifacts/cpu_vs_npu/<modelo>_<modo>.csv.
Cada linha do gráfico é uma variante; os eixos são, da esquerda para a direita,
o speedup, todos os hiperparâmetros do grid (inclusive os constantes) e as
demais métricas medidas.

Entram só as variantes medidas com sucesso nos DOIS backends (cpu_status e
npu_status == "ok"); falhas e "nao_cabe_flash" ficam de fora.

No HTML:
  - arrastar verticalmente sobre um eixo seleciona um intervalo (brush);
    vários eixos podem ter seleção ao mesmo tempo;
  - arrastar o título de um eixo muda a ordem dos eixos;
  - clicar no título de um eixo colore as linhas por ele;
  - a tabela abaixo mostra só as linhas selecionadas.

Uso (hiplot não está nas dependências do projeto; o uv baixa só para esta execução,
rode dentro do distrobox):

  uv run --no-project --with hiplot python python_scripts/npu/parallel_coords.py
  uv run --no-project --with hiplot python python_scripts/npu/parallel_coords.py --modelos kws,vww
"""

import argparse
import csv
import json
from pathlib import Path

import hiplot as hip

REPO_ROOT = Path(__file__).resolve().parents[2]
RESULTADOS_DIR = REPO_ROOT / "artifacts" / "cpu_vs_npu"
MODELOS = ["kws", "vww", "ic", "ad", "har", "vib", "ecg"]

# Métricas (colunas do CSV) -> nome do eixo no gráfico.
METRICAS = {
    "macs": "macs",
    "cpu_media_us": "cpu_us",
    "npu_media_us": "npu_us",
    "speedup_cpu_sobre_npu": "speedup",
    "cpu_arena_usada": "cpu_arena_B",
    "npu_arena_usada": "npu_arena_B",
    "tflite_bytes": "tflite_B",
}
# Eixos em escala log: variam de ordens de grandeza entre variantes.
EIXOS_LOG = {"macs", "cpu_us", "npu_us", "tflite_B"}


def ler_csv(caminho: Path) -> list[dict]:
    with caminho.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def numero(valor: str):
    v = float(valor)
    return int(v) if v.is_integer() else v


def hiperparametros_da_referencia(modelo: str) -> dict | None:
    caminho = RESULTADOS_DIR / f"{modelo}_referencia.csv"
    if not caminho.exists():
        return None
    linhas = [l for l in ler_csv(caminho) if l["cpu_status"] == "ok"]
    return json.loads(linhas[0]["hiperparametros"]) if linhas else None


def montar_pontos(modelo: str, modo: str) -> tuple[list[dict], list[str]]:
    """Retorna (pontos, chaves de hiperparâmetro que variam no grid)."""
    linhas = ler_csv(RESULTADOS_DIR / f"{modelo}_{modo}.csv")
    ok = [l for l in linhas if l["cpu_status"] == "ok" and l["npu_status"] == "ok"]
    hps = [json.loads(l["hiperparametros"]) for l in ok]

    # Todas as chaves do grid viram eixo, mesmo as constantes ou repetidas
    # (ex.: first_kernel_col do KWS, kernel_1/2/3 do IC): grids futuros podem
    # variá-las e os gráficos ficam comparáveis entre experimentos.
    chaves = sorted({k for hp in hps for k in hp})

    # A referência é reconhecida pelos valores do grid, não pelo hash: o hash
    # do IC de referência inclui chaves que o grid novo não tem.
    ref = hiperparametros_da_referencia(modelo)

    pontos = []
    for linha, hp in zip(ok, hps):
        p = {k: hp.get(k) for k in chaves}
        # 1 se um PAD ficou na CPU depois da conversão para a NPU.
        p["pad_na_cpu"] = int("PAD" in linha["npu_ops_que_ficam_na_cpu"])
        for coluna, eixo in METRICAS.items():
            p[eixo] = numero(linha[coluna])
        p["referencia"] = int(ref is not None and all(ref.get(k) == hp[k] for k in hp))
        p["variante"] = linha["variante"]
        pontos.append(p)

    return pontos, chaves + ["pad_na_cpu"]


def gerar(modelo: str, modo: str, saida: Path) -> Path:
    pontos, chaves = montar_pontos(modelo, modo)
    exp = hip.Experiment.from_iterable(pontos)

    # Com poucos valores distintos o HiPlot trata o eixo como categórico e
    # ordena como texto (128 abaixo de 32); força numérico.
    for eixo in chaves:
        exp.parameters_definition[eixo].type = hip.ValueType.NUMERIC
    for eixo in EIXOS_LOG:
        exp.parameters_definition[eixo].type = hip.ValueType.NUMERIC_LOG
    exp.colorby = "speedup"

    # speedup na ponta esquerda, depois os hiperparâmetros e as demais métricas.
    ordem = ["speedup"] + chaves + [m for m in METRICAS.values() if m != "speedup"]
    exp.display_data(hip.Displays.PARALLEL_PLOT).update({
        # O HiPlot desenha "order" da direita para a esquerda.
        "order": ordem[::-1],
        "hide": ["uid", "from_uid", "variante", "referencia"],
    })
    exp.display_data(hip.Displays.TABLE).update({
        "hide": ["uid", "from_uid"],
        "order_by": [["speedup", "desc"]],
    })

    saida.mkdir(parents=True, exist_ok=True)
    destino = saida / f"{modelo}_{modo}_parallel.html"
    exp.to_html(str(destino))
    n_ref = sum(p["referencia"] for p in pontos)
    print(f"{modelo}: {len(pontos)} variantes, eixos {ordem} "
          f"(referência {'incluída' if n_ref else 'fora do grid'}) -> {destino.relative_to(REPO_ROOT)}")
    return destino


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--modelos", default=",".join(MODELOS), help="kws,vww,ic,ad,har,vib,ecg (padrão: todos)")
    p.add_argument("--modo", default="dse_novo", help="sufixo do CSV (padrão: dse_novo)")
    p.add_argument("--saida", type=Path, default=RESULTADOS_DIR / "graficos",
                   help="pasta dos HTMLs (padrão: artifacts/cpu_vs_npu/graficos)")
    args = p.parse_args()
    for modelo in args.modelos.split(","):
        gerar(modelo.strip(), args.modo, args.saida)


if __name__ == "__main__":
    main()
