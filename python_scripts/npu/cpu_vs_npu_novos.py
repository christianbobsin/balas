"""
DSE CPU x NPU dos modelos novos (pvf01 = LSTM, ecg01 = transformer).

É o mesmo teste do ``cpu_vs_npu.py`` (mesmas etapas, mesmo CSV, mesmos
argumentos), sem alterar aquele script nem o firmware original:

  - cadastra só os dois modelos novos (apelidos ``pvf01`` e ``ecg01``);
  - compila numa cópia própria do firmware, ignorada pelo git: uma cópia base
    de cpp-project/npu-tflite-test em cpp-project/npu-placas/novos/_base,
    compilada uma vez com a MCUXpresso em modo headless (como o compile.sh), e
    dela uma cópia por placa em cpp-project/npu-placas/novos/<placa>. O projeto
    original não é alterado nem compilado;
  - nessa cópia, registra os 3 operadores que o firmware original não tem e os
    modelos novos usam: UNIDIRECTIONAL_SEQUENCE_LSTM (pvf01), BATCH_MATMUL e
    TRANSPOSE (atenção do ecg01). A libtflm.a do projeto já tem os três kernels.

Uso (da raiz do balas), igual ao cpu_vs_npu.py:

  # Sem placa: só constrói, converte e diz o que cabe
  .venv/bin/python python_scripts/npu/cpu_vs_npu_novos.py --modelos pvf01,ecg01 \\
      --modo sincronizado --max-variantes 20 --sem-placa

  # Uma placa, os dois modelos em rodízio de 30 min, por até 72 h
  .venv/bin/python python_scripts/npu/cpu_vs_npu_novos.py --modelos pvf01,ecg01 \\
      --modo sincronizado --max-variantes 60000 --fatia-min 30 --tempo-total-h 72 --sim

No modo sincronizado, --max-variantes conta seeds, não modelos: seeds que caem
num modelo já medido são pulados. O pvf01 tem 2.244 modelos distintos e o
sorteio só cobre todos depois de ~48.700 seeds; o ecg01 entrega ~2.300 modelos
nas primeiras ~2.800 seeds.

Saída: artifacts/cpu_vs_npu/pvf01_sincronizado.csv e ecg01_sincronizado.csv.

Duas placas: um processo por placa e por modelo (cada CSV tem uma trava), com
--porta /dev/serial/by-id/<placa>; as gravações se revezam sozinhas.

Resultado da execução de 07-08/12/2026 (2.244 pvf01 + 2.305 ecg01): todos
rodam na CPU; nenhum roda na NPU, por limitações das ferramentas da NXP
(neutron_compiler/TFLM do SDK 3.2.2), não do modelo:
  - pvf01 (falha_conversao): o neutron_compiler aborta na LSTM ("Variable
    tensor ... must have a single producer").
  - ecg01 (op_nao_suportado): o neutron_compiler deixa a SOFTMAX da atenção
    na CPU com entrada int8 e saída uint8, e o SOFTMAX CMSIS-NN do TFLM do SDK
    recusa a combinação ("Input and output data types are not supported
    together"). Testado e não adotado: um kernel próprio int8->uint8 faz o
    ecg01 rodar na NPU (1,5-2x mais rápido que a CPU em 3 modelos), mas
    alteraria o runtime da NXP; o estudo usa as ferramentas como vêm.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cpu_vs_npu as base  # noqa: E402

MODELOS_NOVOS = {
    "pvf01": {"referencia": "configs/new_workloads/pvf01_reference.toml", "dse": "configs/pvf01.toml",
              "dse_novo": "configs/pvf01.toml", "sincronizado": "configs/pvf01.toml"},
    "ecg01": {"referencia": "configs/new_workloads/ecg01_reference.toml", "dse": "configs/ecg01.toml",
              "dse_novo": "configs/ecg01.toml", "sincronizado": "configs/ecg01.toml"},
}

# Operador TFLite -> chamada no MicroMutableOpResolver.
OPS_EXTRAS = {
    "UNIDIRECTIONAL_SEQUENCE_LSTM": "AddUnidirectionalSequenceLSTM",
    "BATCH_MATMUL": "AddBatchMatMul",
    "TRANSPOSE": "AddTranspose",
}

RESOLVER_RELATIVO = Path("source") / "model" / "model_ds_cnn_ops_npu.cpp"


def acrescentar_ops(firmware_dir: Path) -> None:
    """Registra OPS_EXTRAS no resolver da cópia do firmware (idempotente)."""
    arquivo = firmware_dir / RESOLVER_RELATIVO
    texto = arquivo.read_text(encoding="utf-8")
    faltando = [f for f in OPS_EXTRAS.values() if f"{f}()" not in texto]
    if not faltando:
        return
    padrao = re.compile(r"MicroMutableOpResolver<(\d+)>")
    achado = padrao.search(texto)
    if achado is None or "return s_microOpResolver;" not in texto:
        raise RuntimeError(f"formato inesperado em {arquivo}; não sei onde registrar os operadores")
    texto = padrao.sub(f"MicroMutableOpResolver<{int(achado.group(1)) + len(faltando)}>", texto, count=1)
    linhas = "".join(f"    s_microOpResolver.{f}();\n" for f in faltando)
    texto = texto.replace(
        "\n    return s_microOpResolver;",
        "\n    // cpu_vs_npu_novos.py: operadores dos modelos novos (LSTM e atenção).\n"
        + linhas + "\n    return s_microOpResolver;",
        1,
    )
    arquivo.write_text(texto, encoding="utf-8")


ORIGINAL_DIR = base.FIRMWARE_ORIGINAL_DIR  # cpp-project/npu-tflite-test (só leitura)
NOVOS_DIR = base.FIRMWARE_COPIAS_DIR / "novos"
# Cópia base do firmware, já com os operadores extras e compilada uma vez (o
# Debug/ com os makefiles que o cpu_vs_npu.py exige). As cópias por placa saem dela.
BASE_DIR = NOVOS_DIR / "_base"
WORKSPACE_DIR = NOVOS_DIR / "_workspace"
MCUXPRESSO_IDE = Path(os.environ.get("MCUXPRESSO_IDE_BIN", "/usr/local/mcuxpressoide/ide/mcuxpressoide"))


def preparar_base() -> None:
    """Cria e compila a cópia base (só na primeira vez), sem tocar no projeto original."""
    if (BASE_DIR / "Debug" / "makefile").exists():
        acrescentar_ops(BASE_DIR)
        return
    print(f"Preparando a cópia base do firmware em {BASE_DIR.relative_to(REPO_ROOT)} "
          "(primeira vez: compila o SDK inteiro, alguns minutos)...", flush=True)
    shutil.copytree(ORIGINAL_DIR, BASE_DIR, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(".settings", "Release", "Debug"))
    acrescentar_ops(BASE_DIR)
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    comum = [str(MCUXPRESSO_IDE), "-nosplash", "--launcher.suppressErrors", "-application",
             "org.eclipse.cdt.managedbuilder.core.headlessbuild", "-data", str(WORKSPACE_DIR)]
    log = NOVOS_DIR / "_base_build.log"
    with open(log, "w") as saida:
        subprocess.run(comum + ["-import", str(BASE_DIR)], stdout=saida, stderr=subprocess.STDOUT, check=False)
        subprocess.run(comum + ["-build", f"{base.FIRMWARE_PROJECT}/Debug"], stdout=saida,
                       stderr=subprocess.STDOUT, check=False)
    if not (BASE_DIR / "Debug" / f"{base.FIRMWARE_PROJECT}.axf").exists():
        raise RuntimeError(f"a compilação da cópia base falhou; veja {log.relative_to(REPO_ROOT)}")


def reclassificar(r: dict) -> dict:
    """Separa "operador que não prepara" de "falta de RAM".

    O cpu_vs_npu.py marca nao_cabe_ram sempre que o log tem "AllocateTensors()
    failed". No ecg01 a falha na NPU é outra: o neutron_compiler 3.2.2 deixa o
    SOFTMAX da atenção na CPU com entrada int8 e saída uint8, combinação que o
    SOFTMAX do TFLM não aceita ("Node SOFTMAX ... failed to prepare"). Sem
    mensagem de falta de memória, isso é op_nao_suportado.
    """
    erro = str(r.get("erro", ""))
    sem_memoria = re.search(r"Failed to resize buffer|too small", erro)
    if r.get("status") == "nao_cabe_ram" and "failed to prepare" in erro and not sem_memoria:
        r["status"] = "op_nao_suportado"
    return r


# Teto de seeds por modelo no modo sincronizado (vale o menor entre este e o
# --max-variantes). Objetivo: ~2.300 modelos de cada, a média das execuções
# do Alexandre (1.248 a 3.481 por modelo). pvf01: as 2.244 combinações saem
# até a seed ~48.700. ecg01: ~2.300 modelos nas primeiras 2.830 seeds.
LIMITE_SEEDS = {"pvf01": 49000, "ecg01": 2830}


def configurar() -> None:
    base.MODELOS.clear()
    base.MODELOS.update(MODELOS_NOVOS)
    base.FIRMWARE_OPS.update(OPS_EXTRAS)
    base.FIRMWARE_COPIAS_DIR = NOVOS_DIR

    preparar_base_original = base.preparar_copia_firmware

    def preparar_copia_firmware(destino):
        preparar_base()
        preparar_base_original(destino)

    # As cópias por placa saem da cópia base (os makefiles dela apontam para ela;
    # o preparar_copia_firmware original troca esse caminho pelo da placa).
    base.FIRMWARE_ORIGINAL_DIR = BASE_DIR
    base.preparar_copia_firmware = preparar_copia_firmware

    variantes_original = base.variantes

    def variantes(apelido, modo, max_variantes):
        limite = LIMITE_SEEDS.get(apelido) if modo == "sincronizado" else None
        if limite is not None:
            max_variantes = limite if max_variantes is None else min(max_variantes, limite)
        return variantes_original(apelido, modo, max_variantes)

    base.variantes = variantes

    rodar_backend_original = base.rodar_backend
    base.rodar_backend = lambda *a, **k: reclassificar(rodar_backend_original(*a, **k))

    usar_placa_original = base.usar_placa

    def usar_placa(probe, sem_placa):
        usar_placa_original(probe, sem_placa)
        if not sem_placa:
            acrescentar_ops(base.FIRMWARE_DIR)

    base.usar_placa = usar_placa


if __name__ == "__main__":
    configurar()
    sys.exit(base.main())
