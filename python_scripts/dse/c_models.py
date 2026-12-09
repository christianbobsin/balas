"""Modelos em C (fora do TFLite) para o loop de DSE: Random Forest e ODL-MLP.

Os builders ``ce_random_forest`` e ``ce_odl_mlp`` não geram .tflite: geram o
código C++ de um ``MyModel`` com a mesma interface que o firmware das três
placas já usa (``read_input``, ``invoke``, ``get_output``, ``get_output_size``).
Assim o ``main`` de cada placa, o protocolo serial (float32 por elemento na
ida, int32 com o tempo em microssegundos na volta) e o runner do host continuam
os mesmos.

Onde o código vai em cada placa (``write_board_sources``):

* nordic: ``cpp-project/nrf52840-tflite-test/CModel/``; o CMake usa essa pasta
  quando ``BALAS_MODEL_KIND=c`` (o compile.sh repassa a variável).
* stm32: ``cpp-project/stm32-tflite-test/Core/CModel/``; backend ``c`` no CMake.
* nxp: o MCUXpresso compila todos os .cpp da pasta ``model``, então o gerador
  sobrescreve ``model.h``/``model.cpp`` ali. O gerador TFLM da NXP copia os
  templates a cada modelo, o que desfaz a troca no modelo seguinte.

O mesmo código roda no PC (``run_on_host``): um harness em C++ troca a serial
por um buffer e mede cada ``invoke()`` com ``steady_clock``. O dry-run usa
isso, e os testes comparam a saída com a referência em Python de cada builder.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from python_scripts.config import repo_root

MODEL_FORMAT = "c_source"

BOARD_C_MODEL_DIRS = {
    "nordic": Path("cpp-project/nrf52840-tflite-test/CModel"),
    "stm32": Path("cpp-project/stm32-tflite-test/Core/CModel"),
    "nxp": Path("cpp-project/tflite-test/model"),
}

# Cabeçalho comum: a Nordic usa read_input()/invoke() que devolvem bool; STM32
# e NXP usam void. O mesmo código serve às três com esta macro.
MODEL_H_PRELUDE = """#pragma once
// Gerado por python_scripts/dse/c_models.py ({builder}). Não editar à mão.
#include <cstdint>

#include "output.h"

#if defined(BALAS_NORDIC_ENABLE_MODEL)
#define BALAS_STATUS bool
#define BALAS_RETURN(x) return (x)
#else
#define BALAS_STATUS void
#define BALAS_RETURN(x) \\
    do {{                \\
        (void)(x);      \\
        return;         \\
    }} while (0)
#endif

#define BALAS_C_MODEL 1
#define BALAS_MODEL_INPUTS {n_inputs}
#define BALAS_MODEL_OUTPUTS {n_outputs}
#define BALAS_TIMING_REPEATS {repeats}

class MyModel {{
public:
    MyModel();
    // Lê BALAS_MODEL_INPUTS floats da serial (o mesmo protocolo do TFLM).
    BALAS_STATUS read_input();
    // {invoke_doc}
    BALAS_STATUS invoke();
    void get_output(ModelOutput &output);
    void print_outputs(ModelOutput &output) {{ (void)output; }}
    int get_input_size() {{ return BALAS_MODEL_INPUTS * 4; }}
    int get_output_size() {{ return BALAS_MODEL_OUTPUTS; }}
    int get_arena_used_bytes() {{ return 0; }}
    // Modelo C não tem AllocateTensors(): está sempre pronto (main da Nordic).
    bool is_ready() const {{ return true; }}
}};
"""


@dataclass
class CModel:
    """Resultado de um builder de modelo em C."""

    builder: str
    n_inputs: int
    n_outputs: int
    timing_repeats: int
    model_h: str
    model_cpp: str
    data_h: str
    # Métricas analíticas do builder (params, nós, MACs por atualização etc.).
    metrics: dict = field(default_factory=dict)
    # Amostras de entrada realistas (float32, n_inputs cada) para o profiling.
    sample_pool: np.ndarray | None = None

    def sources(self) -> dict[str, str]:
        return {"model.h": self.model_h, "model.cpp": self.model_cpp, "c_model_data.h": self.data_h}

    def write(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        for name, text in self.sources().items():
            (directory / name).write_text(text, encoding="utf-8")


def model_h(builder: str, n_inputs: int, n_outputs: int, repeats: int, invoke_doc: str) -> str:
    return MODEL_H_PRELUDE.format(
        builder=builder, n_inputs=n_inputs, n_outputs=n_outputs, repeats=repeats, invoke_doc=invoke_doc
    )


def c_float(value: float) -> str:
    """Literal float32 exato (9 dígitos significativos bastam para ida e volta)."""
    v = float(np.float32(value))
    if not np.isfinite(v):
        raise ValueError(f"valor não finito no modelo C: {value}")
    text = f"{v:.9g}"
    if "e" not in text and "." not in text:
        text += ".0"
    return text + "f"


def c_array(ctype: str, name: str, values, per_line: int = 12, fmt=None, qualifiers="static const") -> str:
    values = list(values)
    fmt = fmt or (c_float if "float" in ctype else (lambda v: str(int(v))))
    lines = []
    for start in range(0, len(values), per_line):
        lines.append("    " + ", ".join(fmt(v) for v in values[start:start + per_line]) + ",")
    body = "\n".join(lines) if lines else "    0,"
    size = max(1, len(values))
    return f"{qualifiers} {ctype} {name}[{size}] = {{\n{body}\n}};\n"


def write_board_sources(cmodel: CModel, target: str) -> Path:
    """Grava o modelo C na pasta da placa e devolve a pasta."""
    if target not in BOARD_C_MODEL_DIRS:
        raise ValueError(f"Placa sem suporte a modelos C: {target}")
    directory = repo_root() / BOARD_C_MODEL_DIRS[target]
    cmodel.write(directory)
    return directory


# ---------------------------------------------------------------------------
# Execução no PC (dry-run e testes)
# ---------------------------------------------------------------------------
_HOST_SERIAL_H = """#pragma once
#include <cstddef>
#include <cstdint>
void serial_read(uint8_t *dst, unsigned long n_bytes);
void serial_write(const uint8_t *src, unsigned long n_bytes);
"""

_HOST_OUTPUT_H = """#pragma once
class ModelOutput {
public:
    float *data;
    int size;
    explicit ModelOutput(int element_count) : data(new float[element_count]), size(element_count) {}
};
"""

# Harness: lê todas as amostras de um arquivo, roda read_input/invoke/get_output
# como o main das placas e grava, por amostra, o tempo do invoke() em ns e as
# saídas em float32.
_HOST_MAIN_CPP = """#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

#include "model.h"
#include "serial_io.h"

static std::vector<uint8_t> g_in;
static size_t g_pos = 0;

void serial_read(uint8_t *dst, unsigned long n_bytes)
{
    if (g_pos + n_bytes > g_in.size()) {
        std::fprintf(stderr, "harness: entrada acabou\\n");
        std::exit(2);
    }
    std::memcpy(dst, g_in.data() + g_pos, n_bytes);
    g_pos += n_bytes;
}

void serial_write(const uint8_t *src, unsigned long n_bytes) { (void)src; (void)n_bytes; }

int main(int argc, char **argv)
{
    if (argc != 4) {
        return 1;
    }
    FILE *f = std::fopen(argv[1], "rb");
    if (!f) {
        return 1;
    }
    std::fseek(f, 0, SEEK_END);
    g_in.resize(static_cast<size_t>(std::ftell(f)));
    std::fseek(f, 0, SEEK_SET);
    if (std::fread(g_in.data(), 1, g_in.size(), f) != g_in.size()) {
        return 1;
    }
    std::fclose(f);
    const int samples = std::atoi(argv[2]);
    FILE *out = std::fopen(argv[3], "wb");
    MyModel model;
    ModelOutput output(model.get_output_size());
    for (int s = 0; s < samples; ++s) {
        model.read_input();
        const auto t0 = std::chrono::steady_clock::now();
        model.invoke();
        const auto t1 = std::chrono::steady_clock::now();
        model.get_output(output);
        const double ns = std::chrono::duration<double, std::nano>(t1 - t0).count();
        std::fwrite(&ns, sizeof(ns), 1, out);
        std::fwrite(output.data, sizeof(float), static_cast<size_t>(output.size), out);
    }
    std::fclose(out);
    return 0;
}
"""


@dataclass
class HostRun:
    """Saída do harness: tempo de cada invoke() (ns) e as saídas de cada amostra."""

    invoke_ns: np.ndarray
    outputs: np.ndarray


def host_compiler() -> str | None:
    for name in (os.environ.get("CXX"), "g++", "clang++"):
        if name and shutil.which(name):
            return name
    return None


def run_on_host(cmodel: CModel, inputs: np.ndarray, *, opt: str = "-O2", workdir: Path | None = None,
                extra_flags: tuple[str, ...] = ()) -> HostRun:
    """Compila o modelo C com o compilador do PC e roda as amostras pelo harness."""
    cxx = host_compiler()
    if cxx is None:
        raise RuntimeError("nenhum compilador C++ no PC (g++/clang++) para rodar o modelo C")
    inputs = np.ascontiguousarray(inputs, dtype=np.float32)
    if inputs.ndim != 2 or inputs.shape[1] != cmodel.n_inputs:
        raise ValueError(f"entradas {inputs.shape}; o modelo espera (N, {cmodel.n_inputs})")
    cleanup = workdir is None
    work = Path(workdir or tempfile.mkdtemp(prefix="balas_cmodel_"))
    try:
        work.mkdir(parents=True, exist_ok=True)
        cmodel.write(work)
        (work / "serial_io.h").write_text(_HOST_SERIAL_H)
        (work / "output.h").write_text(_HOST_OUTPUT_H)
        (work / "host_main.cpp").write_text(_HOST_MAIN_CPP)
        exe = work / "host_model"
        cmd = [cxx, "-std=c++17", opt, "-ffp-contract=off", *extra_flags, "-I", str(work),
               str(work / "model.cpp"), str(work / "host_main.cpp"), "-o", str(exe), "-lm"]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"g++ falhou no modelo C:\n{result.stderr[-3000:]}")
        (work / "in.bin").write_bytes(inputs.tobytes())
        subprocess.run([str(exe), str(work / "in.bin"), str(len(inputs)), str(work / "out.bin")],
                       check=True, capture_output=True, timeout=600)
        raw = (work / "out.bin").read_bytes()
        record = 8 + 4 * cmodel.n_outputs
        if len(raw) != record * len(inputs):
            raise RuntimeError(f"harness gravou {len(raw)} B; esperado {record * len(inputs)} B")
        ns = np.empty(len(inputs))
        outs = np.empty((len(inputs), cmodel.n_outputs), dtype=np.float32)
        for i in range(len(inputs)):
            chunk = raw[i * record:(i + 1) * record]
            ns[i] = struct.unpack("<d", chunk[:8])[0]
            outs[i] = np.frombuffer(chunk[8:], dtype=np.float32)
        return HostRun(ns, outs)
    finally:
        if cleanup:
            shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# Memória: tamanho real das seções com o arm-none-eabi-gcc (Cortex-M4)
# ---------------------------------------------------------------------------
_ARM_GXX_GLOBS = (
    # Toolchain do nRF Connect SDK (nrfutil sdk-manager), Linux e macOS.
    "~/ncs/toolchains/*/opt/zephyr-sdk/gnu/arm-zephyr-eabi/bin/arm-zephyr-eabi-g++",
    "~/ncs/toolchains/*/opt/zephyr-sdk/arm-zephyr-eabi/bin/arm-zephyr-eabi-g++",
    # GCC do MCUXpresso IDE.
    "/usr/local/mcuxpressoide*/ide/tools/bin/arm-none-eabi-g++",
    "/Applications/MCUXpressoIDE*/ide/tools/bin/arm-none-eabi-g++",
)


def find_arm_gxx() -> tuple[str, str] | None:
    """(g++, size) de um GCC para Cortex-M: BALAS_ARM_GXX, PATH, NCS ou MCUXpresso."""
    import glob

    candidates = []
    if os.environ.get("BALAS_ARM_GXX"):
        candidates.append(os.environ["BALAS_ARM_GXX"])
    if shutil.which("arm-none-eabi-g++"):
        candidates.append(shutil.which("arm-none-eabi-g++"))
    for pattern in _ARM_GXX_GLOBS:
        candidates += sorted(glob.glob(os.path.expanduser(pattern)), reverse=True)
    for gxx in candidates:
        size = gxx[: -len("g++")] + "size"
        if os.access(gxx, os.X_OK) and os.access(size, os.X_OK):
            return gxx, size
    return None


def arm_section_sizes(cmodel: CModel, cpu: str = "cortex-m4") -> dict | None:
    """text/data/bss do model.cpp compilado para a MCU, ou None sem o compilador.

    ``text`` inclui o código e as constantes (.rodata) que ficam na flash;
    ``data`` + ``bss`` é a RAM estática do modelo (pesos treináveis, gradientes,
    estado do otimizador, buffers). Mede com -Os e -ffunction-sections, como os
    builds das placas, que descartam o que não é usado no link.
    """
    found = find_arm_gxx()
    if found is None:
        return None
    gxx, size = found
    with tempfile.TemporaryDirectory(prefix="balas_cmodel_arm_") as tmp:
        work = Path(tmp)
        cmodel.write(work)
        (work / "serial_io.h").write_text(_HOST_SERIAL_H)
        (work / "output.h").write_text(_HOST_OUTPUT_H)
        obj = work / "model.o"
        cmd = [gxx, f"-mcpu={cpu}", "-mthumb", "-mfloat-abi=hard", "-mfpu=fpv4-sp-d16", "-Os",
               "-std=c++17", "-fno-exceptions", "-fno-rtti", "-ffunction-sections", "-fdata-sections",
               "-I", str(work), "-c", str(work / "model.cpp"), "-o", str(obj)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"{Path(gxx).name} falhou no modelo C:\n{result.stderr[-3000:]}")
        out = subprocess.run([size, "-A", str(obj)], capture_output=True, text=True, check=True).stdout
    text = data = bss = 0
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2 or not parts[1].isdigit():
            continue
        name, nbytes = parts[0], int(parts[1])
        if name.startswith((".text", ".rodata")):
            text += nbytes
        elif name.startswith(".data"):
            data += nbytes
        elif name.startswith(".bss"):
            bss += nbytes
    return {"text": text, "data": data, "bss": bss, "flash": text + data, "ram": data + bss}
