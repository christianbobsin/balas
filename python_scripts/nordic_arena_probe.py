"""Mede a arena real do TFLM da Nordic para vários .tflite, sem a placa.

Compila a sonda ``cpp-project/nordic-arena-probe`` (o mesmo módulo tflite-micro
e o mesmo CMSIS-NN do firmware ``nrf52840-tflite-test``, com
CONFIG_TENSORFLOW_LITE_MICRO_CMSIS_NN_KERNELS=y) para a placa ``mps2/an386``
(Cortex-M4) e roda no QEMU. Para cada modelo, imprime:

  used            arena_used_bytes() com arena folgada
  min             menor arena em que AllocateTensors() passa (busca binária)
  invoke          status do Invoke() na arena mínima (0 = ok)
  pipeline_ok     1/0 se a arena que o pipeline gravaria (--index) basta
  stack_used      pilha máxima da main (a da Nordic tem 8192 B)

Uso típico (no venv do balas e com o NCS instalado):

  python python_scripts/nordic_arena_probe.py --models dir_com_tflites --out probe.json

Requisitos: nrfutil + sdk-manager com o NCS (NORDIC_NCS_VERSION, padrão v3.4.0)
e o módulo tflite-micro documentado no README; QEMU ARM com a máquina
mps2-an386 (``QEMU_SYSTEM_ARM``, padrão ``qemu-system-arm`` no PATH ou o xPack
em ~/opt/xpack-qemu).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROBE_APP = REPO_ROOT / "cpp-project" / "nordic-arena-probe"
LINE = re.compile(r"PROBE name=(\S+) status=(\S+)(.*)")


class ProbeBuildError(RuntimeError):
    """O west build da sonda falhou (a mensagem traz o fim do log)."""


def _find_qemu() -> str:
    env = os.environ.get("QEMU_SYSTEM_ARM")
    if env:
        return env
    found = shutil.which("qemu-system-arm")
    if found:
        return found
    for candidate in sorted(Path.home().glob("opt/xpack-qemu/xpack-qemu-arm-*/bin/qemu-system-arm")):
        return str(candidate)
    raise SystemExit("QEMU ARM não encontrado (defina QEMU_SYSTEM_ARM).")


def _c_name(index: int) -> str:
    return f"probe_model_{index}"


def write_models_header(models: list[tuple[str, Path, int]], out_dir: Path) -> None:
    """Gera o probe_models.h; os .tflite entram por .incbin.

    Com os bytes escritos como array C, um lote de ~3 MB custava ao GCC vários
    GB de RAM e minutos por build; o .incbin deixa o assembler copiar o arquivo.
    O nome de cada .tflite muda o header, então o ninja recompila quando o lote
    muda (ele não acompanha o arquivo do .incbin).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    parts = ["#pragma once\n#include <cstdint>\n\n"]
    for index, (_, path, _) in enumerate(models):
        name = _c_name(index)
        resolved = str(Path(path).resolve())
        if '"' in resolved or "\\" in resolved:
            raise ValueError(f"caminho inválido para .incbin: {resolved}")
        parts.append(
            f'__asm__(".section .rodata.{name},\\"a\\",%progbits\\n"\n'
            f'        ".balign 16\\n"\n'
            f'        ".global {name}\\n"\n'
            f'        "{name}:\\n"\n'
            f'        ".incbin \\"{resolved}\\"\\n"\n'
            f'        ".previous\\n");\n'
            f'extern "C" const unsigned char {name}[];\n'
        )
    parts.append("struct ProbeModel { const char *name; const unsigned char *data; int pipeline_arena; };\n")
    parts.append("static const ProbeModel kProbeModels[] = {\n")
    for index, (name, _, arena) in enumerate(models):
        parts.append(f'    {{"{name}", {_c_name(index)}, {int(arena)}}},\n')
    parts.append("};\n")
    parts.append(f"static const int kProbeModelCount = {len(models)};\n")
    (out_dir / "probe_models.h").write_text("".join(parts))


def build(models_dir: Path, build_dir: Path, max_arena: int) -> Path:
    nrfutil = os.environ.get("NRFUTIL_BIN") or str(REPO_ROOT / "external" / "nordic" / "nrfutil")
    ncs_version = os.environ.get("NORDIC_NCS_VERSION", "v3.4.0")
    ncs_dir = Path(os.environ.get("NORDIC_NCS_DIR", Path.home() / "ncs" / ncs_version))
    tflm_dir = Path(os.environ.get("NORDIC_TFLM_MODULE_DIR", ncs_dir / "optional/modules/lib/tflite-micro"))
    cmd = [
        nrfutil, "sdk-manager", "toolchain", "launch", "--ncs-version", ncs_version, "--chdir", str(ncs_dir),
        "--", "west", "build", "--no-sysbuild", "-b", "mps2/an386", "-d", str(build_dir), str(PROBE_APP),
        "--", f"-DZEPHYR_EXTRA_MODULES={tflm_dir}", f"-DPROBE_MODELS_DIR={models_dir}",
        f"-DPROBE_MAX_ARENA={max_arena}",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise ProbeBuildError(result.stdout[-4000:] + result.stderr[-4000:])
    return build_dir / "zephyr" / "zephyr.elf"


def run(elf: Path, timeout: float) -> list[str]:
    """Roda o ELF no QEMU e devolve as linhas da serial até o PROBE_DONE.

    Lê o descritor cru (``os.read``) e separa as linhas aqui. Com
    ``select`` + ``readline()`` de um arquivo com buffer, as linhas que o
    ``readline`` já tinha puxado para o buffer não deixam o descritor legível:
    o PROBE_DONE ficava preso ali, a QEMU parada em WFI, e cada lote só voltava
    no timeout (900 s na memory_sweep, ~10x o tempo real).
    """
    import select
    import time

    cmd = [_find_qemu(), "-machine", "mps2-an386", "-cpu", "cortex-m4", "-nographic",
           "-monitor", "none", "-serial", "stdio", "-kernel", str(elf)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    lines: list[str] = []
    pending = b""
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        done = False
        while not done:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            ready, _, _ = select.select([fd], [], [], min(left, 1.0))
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            *complete, pending = (pending + chunk).split(b"\n")
            for raw in complete:
                line = raw.decode(errors="replace").rstrip("\r")
                lines.append(line)
                if line.startswith("PROBE_DONE"):
                    done = True
                    break
        if pending and not done:
            lines.append(pending.decode(errors="replace").rstrip("\r"))
    finally:
        proc.kill()
        proc.wait()
    return lines


def parse(lines: list[str]) -> dict:
    results = {}
    for line in lines:
        match = LINE.match(line.strip())
        if not match:
            continue
        name, status, rest = match.groups()
        entry = {"status": status}
        for key, value in re.findall(r"(\w+)=(-?\d+)", rest):
            entry[key] = int(value)
        results[name] = entry
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--models", required=True, help="pasta com .tflite (ou um .tflite)")
    parser.add_argument("--index", help="JSON {nome: {stm32tflm|pipeline_arena: int}} com a arena do pipeline")
    parser.add_argument("--out", required=True, help="JSON de saída")
    parser.add_argument("--max-arena", type=int, default=240 * 1024)
    parser.add_argument("--batch", type=int, default=20, help="modelos por firmware (limite de flash do QEMU)")
    parser.add_argument("--work", default="/tmp/balas_nordic_probe")
    parser.add_argument("--timeout", type=float, default=600)
    args = parser.parse_args()

    src = Path(args.models)
    paths = sorted(src.glob("*.tflite")) if src.is_dir() else [src]
    index = json.loads(Path(args.index).read_text()) if args.index else {}
    models = []
    for path in paths:
        meta = index.get(path.stem, {})
        arena = meta.get("pipeline_arena", meta.get("stm32tflm", 0))
        models.append((path.stem, path, int(arena or 0)))

    work = Path(args.work)
    results = {}
    for start in range(0, len(models), args.batch):
        chunk = models[start:start + args.batch]
        models_dir = work / f"models_{start}"
        write_models_header(chunk, models_dir)
        try:
            elf = build(models_dir, work / "build", args.max_arena)
        except ProbeBuildError as exc:
            sys.stderr.write(str(exc))
            raise SystemExit("build da sonda falhou") from exc
        lines = run(elf, args.timeout)
        got = parse(lines)
        missing = [name for name, _, _ in chunk if name not in got]
        for name in missing:
            got[name] = {"status": "no_output"}
        results.update(got)
        for name, _, _ in chunk:
            print(name, got[name], flush=True)
    Path(args.out).write_text(json.dumps(results, indent=1))


if __name__ == "__main__":
    main()
