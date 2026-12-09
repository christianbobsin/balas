"""Varredura de memória: gera N modelos de um TOML de DSE e confere, antes da
placa, se a memória que o pipeline reserva basta para cada um.

Usa o mesmo sorteio do ``run_continuous_experiment`` (``sample_config`` com
seed = base_seed + iteração, pulando hashes repetidos) e as mesmas funções de
build, de estimativa de arena e de filtro de placa. Por modelo:

* ``.tflite`` (kws, vww, cifar_10, ad, ce_lstm, ...): build + quantização,
  arena do pipeline (``estimate_tensor_arena_size``: stm32tflm + scratch do
  CMSIS-NN, a que vai para o TENSOR_ARENA_SIZE do firmware), cabe/não cabe em
  cada placa (``boards.fit_failure_reason``), ops sem ``resolver_map`` (o
  firmware não teria o Add*()) e um Invoke() no interpretador do PC.
  Com ``--measure qemu`` (padrão), a sonda ``cpp-project/nordic-arena-probe``
  roda no QEMU (mps2/an386, Cortex-M4, mesmo módulo tflite-micro e mesmo
  CMSIS-NN do firmware da Nordic) e mede a menor arena em que
  AllocateTensors() passa, o Invoke() nela e a pilha da main.
* modelo C (ce_random_forest, ce_odl_mlp): ``build_c_model``, RAM e flash
  reais com o arm-none-eabi-g++ (o que o loop usa) contra ``estimate_cost``,
  cabe em cada placa, e o C compilado no PC contra a referência em Python.

Falhas (o modelo quebraria na placa ou no pipeline): arena do pipeline menor
que a mínima medida (o travamento do KWS na Nordic), Invoke() != 0, pilha
acima da main da Nordic, sonda sem resposta, op sem resolver_map, erro de
build, Invoke() no PC falhando, modelo C diferente da referência.

Saída em ``--out``: ``results.jsonl`` (um registro por iteração; a última linha
de cada iteração vale), ``failures/`` (os .tflite que falharam, para
reproduzir), ``summary.json`` e ``summary.md``. Retomável: rodar de novo com o
mesmo ``--out`` continua de onde parou.

Exemplos (venv do balas):

  python python_scripts/memory_sweep.py --config-toml configs/kws.toml --limit 10000
  python python_scripts/memory_sweep.py --config-toml configs/ce_random_forest.toml --limit 2000 --workers 8
  python python_scripts/memory_sweep.py --config-toml configs/vww.toml --limit 500 --measure none

Para reproduzir um modelo que falhou no loop de verdade:

  python python_scripts/run_continuous_experiment.py --config-toml <toml> --target nordic --iteration-index <i>
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import queue
import re
import shutil
import sys
import tempfile
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

NORDIC_PRJ_CONF = REPO_ROOT / "cpp-project" / "nrf52840-tflite-test" / "prj.conf"
# compile.sh passa -DEXTRA_CONF_FILE=model.conf quando o firmware leva modelo.
NORDIC_MODEL_CONF = NORDIC_PRJ_CONF.with_name("model.conf")
PROBE_MAIN_CPP = REPO_ROOT / "cpp-project" / "nordic-arena-probe" / "src" / "main.cpp"
DEFAULT_PROBE_MAX_ARENA = 1024 * 1024  # o mps2/an386 tem 4 MB de SRAM
DEFAULT_PROBE_BATCH_BYTES = 3 * 1024 * 1024  # 4 MB de flash no QEMU, menos o firmware


# ---------------------------------------------------------------------------
# Constantes lidas do firmware
# ---------------------------------------------------------------------------
def nordic_main_stack_bytes(conf_files=None) -> int:
    """CONFIG_MAIN_STACK_SIZE efetivo do firmware da Nordic com modelo.

    O compile.sh monta o firmware com o prj.conf e, por cima, o model.conf
    (EXTRA_CONF_FILE). Como no Kconfig, a última atribuição vale: hoje 4096 no
    prj.conf e 8192 no model.conf, e o build/zephyr/.config sai com 8192. A
    sonda roda com uma pilha maior e só mede.
    """
    value = 4096
    for conf in conf_files or (NORDIC_PRJ_CONF, NORDIC_MODEL_CONF):
        if Path(conf).exists():
            for match in re.finditer(r"^CONFIG_MAIN_STACK_SIZE=(\d+)", Path(conf).read_text(), re.M):
                value = int(match.group(1))
    return value


def probe_resolver_methods() -> set[str]:
    """Os resolver.AddXxx() que a sonda registra (linhas comentadas não contam)."""
    methods = set()
    for line in PROBE_MAIN_CPP.read_text().splitlines():
        code = line.split("//", 1)[0]
        methods.update(re.findall(r"resolver\.(Add\w+)\(", code))
    return methods


# ---------------------------------------------------------------------------
# Fase 1: geração (processos)
# ---------------------------------------------------------------------------
_W: dict = {}


def _init_worker(toml: str, models_dir: str, work_root: str) -> None:
    os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
    os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
    from python_scripts.dse.builders import get_builder_module
    from python_scripts.dse.config_loader import DRY_RUN_TARGET, load_dse_config

    cfg = load_dse_config(toml, target=DRY_RUN_TARGET)
    _W.update(
        cfg=cfg,
        builder=get_builder_module(cfg["benchmark"]),
        models_dir=Path(models_dir),
        tmp=Path(tempfile.mkdtemp(prefix="msweep_", dir=work_root)),
    )


def _fits(flash_bytes: int, ram_bytes: int) -> dict:
    from python_scripts.dse.boards import BOARDS, fit_failure_reason

    return {name: fit_failure_reason(board, flash_bytes, ram_bytes) for name, board in BOARDS.items()}


def _host_invoke(path: Path) -> str:
    """Um Invoke() no interpretador do PC (como o dry-run do loop)."""
    import numpy as np

    from python_scripts.dse.tflite_inspect import make_interpreter

    try:
        interpreter = make_interpreter(path, mode="builtin", num_threads=1)
        interpreter.allocate_tensors()
        rng = np.random.default_rng(0)
        for detail in interpreter.get_input_details():
            dtype = np.dtype(detail["dtype"])
            if np.issubdtype(dtype, np.integer):
                info = np.iinfo(dtype)
                value = rng.integers(info.min, info.max, size=detail["shape"], endpoint=True).astype(dtype)
            else:
                value = rng.random(detail["shape"]).astype(dtype)
            interpreter.set_tensor(detail["index"], value)
        interpreter.invoke()
        for detail in interpreter.get_output_details():
            interpreter.get_tensor(detail["index"])
        return "ok"
    except Exception as exc:  # noqa: BLE001 - qualquer falha vira registro
        return f"{type(exc).__name__}: {exc}"[:500]


def _generate_tflite(config: dict, variant: str, iteration: int, hash_id: str) -> dict:
    from python_scripts.arena_estimator.estimator import estimate_tensor_arena_size
    from python_scripts.code_generator.resolver_map import resolver_map
    from python_scripts.dse.tflite_inspect import estimate_tflm_arena, inspect_tflite
    from python_scripts.mac_calculator.mac_calculator import count_macs

    cfg, builder = _W["cfg"], _W["builder"]
    path = Path(builder.build_and_quantize_model(
        config, variant, _W["tmp"], input_shape=cfg["input_shape"], num_classes=cfg.get("num_classes"),
    ))
    info = inspect_tflite(path)
    arena = estimate_tensor_arena_size(str(path))
    record = {
        "kind": "tflite",
        "tflite_bytes": int(info["tflite_bytes"]),
        "params": int(info["params"]),
        "macs": int(count_macs(str(path))),
        "ops": sorted(set(info["ops"])),
        "n_ops": len(info["ops"]),
        "arena_pipeline": int(arena),
        "arena_liveness": int(estimate_tflm_arena(info)),
        "max_scratch": int(info["max_scratch_bytes"]),
        "unmapped_ops": sorted({op for op in info["ops"] if op not in resolver_map}),
        "fits": _fits(int(info["tflite_bytes"]), int(arena)),
        "host_invoke": _host_invoke(path),
    }
    dst = _W["models_dir"] / f"it{iteration:06d}_{hash_id}.tflite"
    shutil.move(str(path), dst)
    record["model_file"] = dst.name
    return record


# Treino no aparelho (ODL): C (somas em sequência) e numpy (BLAS) arredondam
# diferente em float32 e o Adam amplifica isso; num ODL de 128-32-32 o erro
# começa em ~3e-7 e para em ~2e-5 (300 passos, mesma classe em todos). Erro de
# lógica dá ordens de grandeza acima.
C_HOST_TOLERANCE = 1e-4
C_HOST_WARN_TOLERANCE = 1e-3
# Treino em que duas implementações float32 corretas (somas arredondadas de
# jeitos diferentes) passam a discordar além de C_HOST_TOLERANCE: o treino
# amplifica o arredondamento (SGD com lr 0,03, batch 1 e três camadas tanh, ou
# Adam com tanh saturado). Vira aviso, não falha, se o C concordar (até
# C_HOST_WARN_TOLERANCE) enquanto as duas ainda concordam.
MAL_CONDICIONADO = "mal_condicionado"
# Passos em que as duas referências concordam, exigidos para aceitar um caso
# mal condicionado: abaixo disso, o C quase não foi comparado.
C_HOST_MIN_TRUSTED_STEPS = 8


def _c_host_check(cmodel) -> tuple[str, float]:
    """O C compilado no PC contra a referência em Python: (veredito, erro máximo)."""
    import numpy as np

    from python_scripts.dse import c_models

    x = cmodel.sample_pool[:64]
    run = c_models.run_on_host(cmodel, x, workdir=_W["tmp"] / "host")
    if not np.isfinite(run.outputs).all():
        return "saída não finita", float("nan")
    if hasattr(cmodel, "reference"):
        expected = cmodel.reference(x)
        if not np.array_equal(run.outputs, expected):
            wrong = int((run.outputs != expected).any(axis=1).sum())
            return f"difere da referência em {wrong} de {len(x)} amostras", float(np.max(np.abs(run.outputs - expected)))
        return "ok", 0.0
    reference = cmodel.reference_factory()
    expected = np.array([reference.step(row[:-1], int(row[-1])) for row in x])
    err = float(np.max(np.abs(run.outputs - expected)))
    if err <= C_HOST_TOLERANCE:
        return "ok", err
    same_class = bool((run.outputs.argmax(axis=1) == expected.argmax(axis=1)).all())
    if err <= C_HOST_WARN_TOLERANCE and same_class:
        return "ok_com_arredondamento", err
    # Erro de lógica ou treino mal condicionado? Uma segunda referência float32,
    # que só arredonda as somas de outro jeito (acumula em float64), decide.
    # Enquanto as duas referências concordam (C_HOST_TOLERANCE), o arredondamento
    # ainda não foi amplificado e o C tem de concordar também. Se o C só se
    # afasta depois que as duas referências já se afastaram entre si, é o treino
    # que é mal condicionado em float32, não o C que está errado.
    alt_ref = cmodel.reference_factory(np.float32, np.float64)
    alternative = np.array([alt_ref.step(row[:-1], int(row[-1])) for row in x])
    noise = np.abs(expected - alternative).max(axis=1)
    c_step = np.abs(run.outputs - expected).max(axis=1)
    broken = np.flatnonzero(np.maximum.accumulate(noise) > C_HOST_TOLERANCE)
    trusted = int(broken[0]) if broken.size else len(x)
    c_trusted = float(c_step[:trusted].max()) if trusted else float("inf")
    detail = (f"as duas referências float32 a {float(noise.max()):.3g} entre si; nos {trusted} "
              f"primeiros passos, em que concordam, C a {c_trusted:.3g}")
    if trusted < len(x) and trusted >= C_HOST_MIN_TRUSTED_STEPS and c_trusted <= C_HOST_WARN_TOLERANCE:
        return f"{MAL_CONDICIONADO}: erro {err:.3g}; {detail}", err
    return f"erro máximo {err:.3g} contra a referência (mesma classe: {same_class}; {detail})", err


def _generate_c(config: dict, variant: str) -> dict:
    from python_scripts.dse import c_models

    cfg, builder = _W["cfg"], _W["builder"]
    cmodel = builder.build_c_model(
        config, variant, _W["tmp"], input_shape=cfg["input_shape"], num_classes=cfg.get("num_classes"),
    )
    sizes = c_models.arm_section_sizes(cmodel)
    if sizes is None:
        raise RuntimeError("nenhum arm-none-eabi-g++ (defina BALAS_ARM_GXX)")
    est = builder.estimate_cost(config, cfg["input_shape"], cfg.get("num_classes"))
    metrics = {k: v for k, v in cmodel.metrics.items() if isinstance(v, (int, float, str, bool))}
    return {
        "kind": "c",
        "ram_arm": int(sizes["ram"]),
        "flash_arm": int(sizes["flash"]),
        "ram_est": est.get("arena_estimate"),
        "flash_est": est.get("flash_estimate"),
        "params": metrics.get("params"),
        "macs": metrics.get("macs"),
        "metrics": metrics,
        "fits": _fits(int(sizes["flash"]), int(sizes["ram"])),
    } | dict(zip(("host_check", "host_err"), _c_host_check(cmodel)))


def generate(job: tuple) -> dict:
    """Processo de geração: nunca levanta exceção, devolve o registro."""
    iteration, seed, config, hash_id, variant = job
    if str(iteration) == os.environ.get("BALAS_MEMORY_SWEEP_TEST_CRASH"):
        os._exit(1)  # só para teste: simula o OOM killer matando o processo
    record = {"iteration": iteration, "seed": seed, "hash": hash_id, "variant": variant, "config": config}
    start = time.monotonic()
    try:
        if getattr(_W["builder"], "MODEL_FORMAT", "tflite") == "c_source":
            record.update(_generate_c(config, variant))
        else:
            record.update(_generate_tflite(config, variant, iteration, hash_id))
        record["status"] = "ok"
    except Exception as exc:  # noqa: BLE001
        record["status"] = "build_failure"
        record["error"] = (f"{type(exc).__name__}: {exc}\n" + traceback.format_exc(limit=4))[-3000:]
    finally:
        shutil.rmtree(_W["tmp"], ignore_errors=True)
        _W["tmp"].mkdir(parents=True, exist_ok=True)
    record["t_gen_s"] = round(time.monotonic() - start, 2)
    return record


# ---------------------------------------------------------------------------
# Fase 2: sonda no QEMU (threads; cada uma com a própria pasta de build)
# ---------------------------------------------------------------------------
def probe_name(record: dict) -> str:
    return f"it{record['iteration']:06d}"


def probe_skip_reason(record: dict, methods: set[str]) -> str | None:
    from python_scripts.code_generator.resolver_map import resolver_map

    missing = sorted({op for op in record["ops"] if resolver_map.get(op) not in methods})
    if missing:
        return "ops fora da sonda (o NCS não linka ou a sonda não registra): " + ", ".join(missing)
    return None


def make_batches(records: list[dict], max_count: int, max_bytes: int) -> list[list[dict]]:
    batches, current, size = [], [], 0
    for record in records:
        if current and (len(current) >= max_count or size + record["tflite_bytes"] > max_bytes):
            batches.append(current)
            current, size = [], 0
        current.append(record)
        size += record["tflite_bytes"]
    if current:
        batches.append(current)
    return batches


def probe_batch(batch: list[dict], slot: Path, models_dir: Path, max_arena: int, timeout: float) -> dict:
    """Mede um lote; isola por bisseção o modelo que quebra o build ou derruba o QEMU."""
    from python_scripts import nordic_arena_probe as probe

    models = [(probe_name(r), models_dir / r["model_file"], r["arena_pipeline"]) for r in batch]
    header_dir = slot / "models"
    probe.write_models_header(models, header_dir)
    try:
        elf = probe.build(header_dir, slot / "build", max_arena)
    except probe.ProbeBuildError as exc:
        if len(batch) == 1:
            return {probe_name(batch[0]): {"status": "build_failure", "error": str(exc)[-1500:]}}
        half = len(batch) // 2
        result = probe_batch(batch[:half], slot, models_dir, max_arena, timeout)
        result.update(probe_batch(batch[half:], slot, models_dir, max_arena, timeout))
        return result
    got = probe.parse(probe.run(elf, timeout))
    missing = [r for r in batch if probe_name(r) not in got]
    if missing and len(batch) > 1:
        # Um modelo que trava ou derruba o QEMU corta a saída dos seguintes.
        if len(missing) == len(batch):
            half = len(batch) // 2
            got.update(probe_batch(batch[:half], slot, models_dir, max_arena, timeout))
            got.update(probe_batch(batch[half:], slot, models_dir, max_arena, timeout))
        else:
            got.update(probe_batch(missing, slot, models_dir, max_arena, timeout))
    elif missing:
        got[probe_name(batch[0])] = {"status": "no_output"}
    return got


# ---------------------------------------------------------------------------
# Classificação e relatório
# ---------------------------------------------------------------------------
def classify(record: dict, stack_limit: int) -> tuple[list[str], list[str]]:
    """(falhas, avisos) de um registro."""
    failures, warnings = [], []
    status = record.get("status")
    if status in ("sampling_failure", "build_failure"):
        failures.append(status)
        return failures, warnings
    if status != "ok":
        return failures, warnings
    if record.get("unmapped_ops"):
        failures.append("op_sem_resolver_map")
    if record.get("host_invoke", "ok") != "ok":
        failures.append("invoke_no_pc_falhou")
    host_check = record.get("host_check", "ok")
    if host_check == "ok_com_arredondamento":
        warnings.append("c_difere_da_referencia_só_no_arredondamento")
    elif host_check.startswith(MAL_CONDICIONADO):
        warnings.append("treino_mal_condicionado_em_float32")
    elif host_check != "ok":
        failures.append("c_diferente_da_referencia")
    if record.get("kind") == "c":
        if record.get("ram_est") is not None and record["ram_est"] < record["ram_arm"]:
            warnings.append("ram_subestimada_pelo_estimate_cost")
        if record.get("flash_est") is not None and record["flash_est"] < record["flash_arm"]:
            warnings.append("flash_subestimada_pelo_estimate_cost")
    probe = record.get("probe") or {}
    probe_status = probe.get("status")
    fits_somewhere = any(reason is None for reason in (record.get("fits") or {}).values())
    if probe_status == "ok":
        if not probe.get("pipeline_ok"):
            failures.append("arena_do_pipeline_menor_que_a_minima")
        if probe.get("invoke") != 0:
            failures.append("invoke_falhou_na_sonda")
        stack = probe.get("stack_used", 0)
        if stack > stack_limit:
            failures.append("pilha_acima_da_main_da_nordic")
        elif stack > 0.75 * stack_limit:
            warnings.append("pilha_acima_de_75%_da_main_da_nordic")
        if probe.get("aborts"):
            # Numa arena menor que a mínima, o TFLM abortou em vez de devolver
            # erro: no firmware real, uma arena insuficiente travaria a placa em
            # vez de responder -2 (doc 044). Com a arena do pipeline o modelo roda.
            warnings.append("tflm_aborta_com_arena_insuficiente")
    elif probe_status == "alloc_fail_at_max":
        (failures if fits_somewhere else warnings).append("arena_maior_que_o_maximo_da_sonda")
    elif probe_status is not None:
        # no_output, build_failure, probe_error ou qualquer status desconhecido.
        failures.append(f"sonda_{probe_status}")
    return failures, warnings


def _pct(values: list[float], q: float):
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(q * (len(values) - 1)))]


def summarize(records: dict[int, dict], meta: dict) -> dict:
    stack_limit = meta["nordic_main_stack"]
    by_status: dict[str, int] = {}
    failures, warnings_count, failure_counts = [], {}, {}
    fits = {}
    margins, margin_pct, liveness_err, stacks, gen_times = [], [], [], [], []
    ram_err, flash_ratio, host_err = [], [], []
    probed = skipped = 0
    skip_reasons: dict[str, int] = {}
    for it in sorted(records):
        r = records[it]
        by_status[r.get("status", "?")] = by_status.get(r.get("status", "?"), 0) + 1
        fails, warns = classify(r, stack_limit)
        for w in warns:
            warnings_count[w] = warnings_count.get(w, 0) + 1
        if fails:
            for f in fails:
                failure_counts[f] = failure_counts.get(f, 0) + 1
            failures.append({"iteration": it, "hash": r.get("hash"), "failures": fails,
                             "error": (r.get("error") or (r.get("probe") or {}).get("error") or "")[-400:],
                             "arena_pipeline": r.get("arena_pipeline"), "probe": r.get("probe"),
                             "config": r.get("config")})
        if r.get("status") != "ok":
            continue
        if r.get("t_gen_s"):
            gen_times.append(r["t_gen_s"])
        for board, reason in (r.get("fits") or {}).items():
            fits.setdefault(board, [0, 0])
            fits[board][0] += reason is None
            fits[board][1] += 1
        probe = r.get("probe") or {}
        if probe.get("status") == "ok":
            probed += 1
            margin = r["arena_pipeline"] - probe["min"]
            margins.append(margin)
            margin_pct.append(100.0 * margin / probe["min"])
            liveness_err.append(r["arena_liveness"] - probe["min"])
            stacks.append(probe.get("stack_used", 0))
        elif probe.get("skipped"):
            skipped += 1
            skip_reasons[probe["skipped"]] = skip_reasons.get(probe["skipped"], 0) + 1
        if r.get("kind") == "c":
            if r.get("ram_est") is not None:
                ram_err.append(r["ram_est"] - r["ram_arm"])
            if r.get("flash_est"):
                flash_ratio.append(r["flash_est"] / max(1, r["flash_arm"]))
            if r.get("host_err") is not None and r["host_err"] == r["host_err"]:
                host_err.append(r["host_err"])
    worst = sorted(
        (it for it in records if (records[it].get("probe") or {}).get("status") == "ok"),
        key=lambda it: records[it]["arena_pipeline"] - records[it]["probe"]["min"],
    )[:10]
    stats = lambda xs: None if not xs else {
        "min": min(xs), "p1": _pct(xs, 0.01), "p5": _pct(xs, 0.05), "p50": _pct(xs, 0.5),
        "p95": _pct(xs, 0.95), "max": max(xs),
    }
    return {
        **meta,
        "iterations": len(records),
        "by_status": by_status,
        "failure_counts": failure_counts,
        "warning_counts": warnings_count,
        "failures": failures,
        "fits": {b: {"fits": v[0], "total": v[1]} for b, v in fits.items()},
        "probed": probed,
        "probe_skipped": skipped,
        "probe_skip_reasons": skip_reasons,
        "pending_probe": 0 if meta["measure"] != "qemu" else sum(
            1 for r in records.values() if r.get("status") == "ok" and r.get("kind") == "tflite" and "probe" not in r),
        "margin_pipeline_minus_min_bytes": stats(margins),
        "margin_pipeline_minus_min_pct": stats([round(m, 2) for m in margin_pct]),
        "liveness_minus_min_bytes": stats(liveness_err),
        "liveness_below_min": sum(1 for e in liveness_err if e < 0),
        "stack_used": stats(stacks),
        "c_ram_est_minus_arm": stats(ram_err),
        "c_flash_est_over_arm": stats([round(x, 3) for x in flash_ratio]),
        "c_host_max_abs_err": stats(host_err),
        "gen_seconds_per_model": stats(gen_times),
        "worst_margins": [
            {"iteration": it, "hash": records[it]["hash"], "arena_pipeline": records[it]["arena_pipeline"],
             "min": records[it]["probe"]["min"], "margin": records[it]["arena_pipeline"] - records[it]["probe"]["min"]}
            for it in worst
        ],
    }


def _probe_section(summary: dict, lines: list[str]) -> None:
    lines.append("## Medição na sonda (QEMU, TFLM + CMSIS-NN da Nordic)")
    lines.append("")
    lines.append(f"- Medidos: {summary['probed']}; pulados: {summary['probe_skipped']} "
                 f"{summary['probe_skip_reasons'] or ''}; pendentes: {summary['pending_probe']}")
    lines.append(f"- Folga arena do pipeline − mínima (B): {summary['margin_pipeline_minus_min_bytes']}")
    lines.append(f"- Folga em % da mínima: {summary['margin_pipeline_minus_min_pct']}")
    lines.append(f"- Estimativa por liveness − mínima (B): {summary['liveness_minus_min_bytes']} "
                 f"(abaixo da mínima em {summary['liveness_below_min']})")
    lines.append(f"- Pilha usada (B): {summary['stack_used']}")
    if summary["worst_margins"]:
        lines.append("")
        lines.append("Menores folgas:")
        lines.append("")
        lines.append("| iteração | hash | arena pipeline | mínima | folga |")
        lines.append("|---|---|---|---|---|")
        for w in summary["worst_margins"]:
            lines.append(f"| {w['iteration']} | {w['hash']} | {w['arena_pipeline']} | {w['min']} | {w['margin']} |")
    lines.append("")


def write_markdown(summary: dict, path: Path) -> None:
    lines = [f"# Varredura de memória — {summary['benchmark']}", ""]
    lines.append(f"- TOML: `{summary['toml']}`; iterações {summary['start']}–{summary['start'] + summary['limit'] - 1}"
                 f" ({summary['iterations']} processadas)")
    lines.append(f"- Arena do pipeline: `estimate_tensor_arena_size` com stm32tflm = "
                 f"`{summary['stm32tflm'] or 'ausente (fallback por liveness)'}`")
    lines.append(f"- Pilha da main da Nordic: {summary['nordic_main_stack']} B; arena máxima da sonda: "
                 f"{summary['probe_max_arena']} B; medição: {summary['measure']}")
    lines.append(f"- Status: {summary['by_status']}")
    lines.append("")
    lines.append(f"## Falhas: {len(summary['failures'])}")
    lines.append("")
    if summary["failure_counts"]:
        for name, count in sorted(summary["failure_counts"].items()):
            lines.append(f"- {name}: {count}")
        lines.append("")
        lines.append("| iteração | hash | falhas | arena pipeline | sonda |")
        lines.append("|---|---|---|---|---|")
        for f in summary["failures"][:200]:
            probe = f.get("probe") or {}
            lines.append(f"| {f['iteration']} | {f['hash']} | {', '.join(f['failures'])} | "
                         f"{f.get('arena_pipeline')} | {probe.get('status')} min={probe.get('min')} |")
        if len(summary["failures"]) > 200:
            lines.append(f"| ... | | mais {len(summary['failures']) - 200} em summary.json | | |")
    else:
        lines.append("Nenhuma.")
    lines.append("")
    if summary["warning_counts"]:
        lines.append("## Avisos")
        lines.append("")
        for name, count in sorted(summary["warning_counts"].items()):
            lines.append(f"- {name}: {count}")
        lines.append("")
    if summary["measure"] == "qemu":
        _probe_section(summary, lines)
    if summary["c_ram_est_minus_arm"] or summary["c_flash_est_over_arm"]:
        lines.append("")
        lines.append("## Modelos C (arm-none-eabi-g++)")
        lines.append("")
        lines.append(f"- RAM estimate_cost − RAM real (B): {summary['c_ram_est_minus_arm']}")
        lines.append(f"- Flash estimate_cost / flash real: {summary['c_flash_est_over_arm']}")
        lines.append(f"- Erro máximo do C (PC) contra a referência em Python: {summary['c_host_max_abs_err']}")
    lines.append("")
    lines.append("## Cabe na placa (mesmo filtro does_not_fit do loop)")
    lines.append("")
    for board, v in sorted(summary["fits"].items()):
        lines.append(f"- {board}: {v['fits']}/{v['total']}")
    lines.append("")
    lines.append(f"Tempo de geração por modelo (s): {summary['gen_seconds_per_model']}")
    lines.append("")
    lines.append("Reproduzir no loop: `python python_scripts/run_continuous_experiment.py "
                 f"--config-toml {summary['toml']} --target nordic --iteration-index <iteração>`")
    path.write_text("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Principal
# ---------------------------------------------------------------------------
def load_records(path: Path) -> dict[int, dict]:
    records: dict[int, dict] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip():
                record = json.loads(line)
                records[record["iteration"]] = record
    return records


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config-toml", required=True)
    parser.add_argument("--limit", type=int, required=True, help="Quantas iterações (sorteios) varrer.")
    parser.add_argument("--start", type=int, default=0, help="Primeira iteração (padrão 0, como o loop).")
    parser.add_argument("--out", help="Pasta de saída (padrão artifacts/memory_sweep/<benchmark>).")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) // 2),
                        help="Processos de geração (padrão: metade das CPUs).")
    parser.add_argument("--measure", choices=("qemu", "none"), default="qemu",
                        help="qemu: mede a arena real na sonda da Nordic (padrão); none: só a geração.")
    parser.add_argument("--probe-workers", type=int, default=3, help="Builds/QEMU da sonda em paralelo.")
    parser.add_argument("--probe-batch", type=int, default=60, help="Modelos por firmware da sonda.")
    parser.add_argument("--probe-batch-bytes", type=int, default=DEFAULT_PROBE_BATCH_BYTES)
    parser.add_argument("--probe-max-arena", type=int, default=DEFAULT_PROBE_MAX_ARENA)
    parser.add_argument("--probe-timeout", type=float, default=900.0)
    parser.add_argument("--keep-models", action="store_true", help="Guarda todos os .tflite (padrão: só os que falharam).")
    parser.add_argument("--tasks-per-worker", type=int, default=40,
                        help="Recria o processo de geração a cada N modelos (o TF acumula memória).")
    parser.add_argument("--summary-only", action="store_true",
                        help="Só refaz summary.json/summary.md a partir do results.jsonl de --out.")
    args = parser.parse_args()

    os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
    # Builds da sonda: um build completo com -j de todas as CPUs abre ~18
    # compiladores de ~250 MB cada; somado aos processos do TF, falta RAM.
    os.environ.setdefault("CMAKE_BUILD_PARALLEL_LEVEL", str(max(2, (os.cpu_count() or 4) // 2)))
    from python_scripts.config import find_stm32tflm
    from python_scripts.dse.builders import get_builder_module
    from python_scripts.dse.config_loader import DRY_RUN_TARGET, load_dse_config
    from python_scripts.dse.sampling import sample_config

    toml = str(Path(args.config_toml).resolve())
    cfg = load_dse_config(toml, target=DRY_RUN_TARGET)
    builder = get_builder_module(cfg["benchmark"])
    is_c = getattr(builder, "MODEL_FORMAT", "tflite") == "c_source"
    measure = "none" if is_c else args.measure
    out = Path(args.out or REPO_ROOT / "artifacts" / "memory_sweep" / cfg["benchmark"]).resolve()
    models_dir, failures_dir, work = out / "models", out / "failures", out / "work"
    for d in (models_dir, failures_dir, work):
        d.mkdir(parents=True, exist_ok=True)
    results_path = out / "results.jsonl"
    records = load_records(results_path)
    results_file = results_path.open("a")

    meta = {
        "toml": args.config_toml, "benchmark": cfg["benchmark"], "start": args.start, "limit": args.limit,
        "stm32tflm": None if is_c else find_stm32tflm(), "nordic_main_stack": nordic_main_stack_bytes(),
        "probe_max_arena": args.probe_max_arena, "measure": measure,
    }
    methods = probe_resolver_methods() if measure == "qemu" else set()

    def save(record: dict) -> None:
        records[record["iteration"]] = record
        results_file.write(json.dumps(record, default=str) + "\n")
        results_file.flush()

    def finish_model(record: dict) -> None:
        """Depois da última fase: guarda o .tflite que falhou e apaga o resto."""
        name = record.get("model_file")
        if not name or not (models_dir / name).exists():
            return
        fails, _ = classify(record, meta["nordic_main_stack"])
        if fails:
            shutil.copy2(models_dir / name, failures_dir / name)
        if not args.keep_models:
            (models_dir / name).unlink()

    def write_summary() -> dict:
        summary = summarize({it: r for it, r in records.items() if args.start <= it < args.start + args.limit}, meta)
        (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str))
        write_markdown(summary, out / "summary.md")
        return summary

    if args.summary_only:
        results_file.close()
        summary = write_summary()
        print(f"[memory_sweep] relatório refeito: {len(summary['failures'])} com falha em "
              f"{summary['iterations']} iterações; {out / 'summary.md'}", flush=True)
        return 1 if summary["failures"] else 0

    # --- Sorteio (no processo principal, na ordem do loop) -------------------
    seen = {r["hash"] for it, r in records.items() if r.get("status") not in ("duplicate", "sampling_failure")}
    jobs = []
    for it in range(args.start, args.start + args.limit):
        if it in records:
            continue
        seed = cfg["base_seed"] + it
        try:
            sample = sample_config(cfg, builder, seed)
        except Exception as exc:  # noqa: BLE001
            save({"iteration": it, "seed": seed, "status": "sampling_failure", "error": f"{type(exc).__name__}: {exc}"})
            continue
        if sample.hash_id in seen:
            save({"iteration": it, "seed": seed, "hash": sample.hash_id, "status": "duplicate"})
            continue
        seen.add(sample.hash_id)
        jobs.append((it, seed, sample.config, sample.hash_id, sample.variant_name))

    pending_probe = [r for it, r in sorted(records.items())
                     if r.get("status") == "ok" and r.get("kind") == "tflite" and "probe" not in r
                     and (models_dir / r.get("model_file", "")).exists()]
    print(f"[memory_sweep] {cfg['benchmark']}: {len(jobs)} modelos a gerar, {len(pending_probe)} a medir; "
          f"saída em {out}", flush=True)

    # --- Geração e sonda em paralelo -------------------------------------------
    def new_gen_pool() -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            max_workers=args.workers, mp_context=mp.get_context("spawn"),
            initializer=_init_worker, initargs=(toml, str(models_dir), str(work)),
            max_tasks_per_child=args.tasks_per_worker,
        )

    gen_pool = new_gen_pool()
    # Quando um processo morre, o pool quebra e todos os jobs em andamento falham
    # juntos, sem dizer quem foi. Eles viram suspeitos e são refeitos um por vez;
    # só conta como morte de um modelo a que acontece com ele sozinho no pool.
    suspects: list[tuple] = []
    solo: dict = {}
    deaths: dict[int, int] = {}
    probe_pool = ThreadPoolExecutor(max_workers=args.probe_workers) if measure == "qemu" else None
    slots: queue.Queue = queue.Queue()
    for k in range(args.probe_workers):
        slots.put(work / f"probe_slot{k}")

    def run_probe(batch: list[dict]) -> dict:
        slot = slots.get()
        try:
            return probe_batch(batch, slot, models_dir, args.probe_max_arena, args.probe_timeout)
        except Exception as exc:  # noqa: BLE001
            return {probe_name(r): {"status": "probe_error", "error": f"{type(exc).__name__}: {exc}"[-1500:]}
                    for r in batch}
        finally:
            slots.put(slot)

    window = args.workers * 4
    job_iter = iter(jobs)
    gen_futures: dict = {}
    probe_futures: dict = {}
    to_probe: list[dict] = []
    done_gen = 0
    t0 = time.monotonic()
    last_summary = time.monotonic()

    def submit_gen():
        if suspects:
            if not gen_futures:
                job = suspects.pop()
                future = gen_pool.submit(generate, job)
                gen_futures[future] = job
                solo["future"] = future
            return
        while len(gen_futures) < window:
            job = next(job_iter, None)
            if job is None:
                return
            gen_futures[gen_pool.submit(generate, job)] = job

    def queue_for_probe(record: dict) -> None:
        reason = probe_skip_reason(record, methods)
        if reason:
            record["probe"] = {"skipped": reason}
            save(record)
            finish_model(record)
        else:
            to_probe.append(record)

    def flush_probe(force: bool) -> None:
        if probe_pool is None:
            return
        size = sum(r["tflite_bytes"] for r in to_probe)
        while to_probe and (force or len(to_probe) >= args.probe_batch or size >= args.probe_batch_bytes):
            batch = make_batches(to_probe, args.probe_batch, args.probe_batch_bytes)[0]
            del to_probe[:len(batch)]
            size = sum(r["tflite_bytes"] for r in to_probe)
            probe_futures[probe_pool.submit(run_probe, batch)] = batch

    for record in pending_probe:
        queue_for_probe(record)
    submit_gen()
    try:
        while gen_futures or probe_futures or to_probe:
            flush_probe(force=not gen_futures)
            waiting = list(gen_futures) + list(probe_futures)
            if not waiting:
                break
            done, _ = wait(waiting, timeout=60, return_when=FIRST_COMPLETED)
            broken = False
            for future in done:
                if future in gen_futures:
                    job = gen_futures.pop(future)
                    try:
                        record = future.result()
                    except Exception as exc:  # noqa: BLE001 - processo morreu (ex.: falta de memória)
                        broken = True
                        if solo.get("future") is not future:
                            suspects.append(job)
                            continue
                        deaths[job[0]] = deaths.get(job[0], 0) + 1
                        if deaths[job[0]] < 2:
                            suspects.append(job)
                            continue
                        record = {"iteration": job[0], "seed": job[1], "hash": job[3], "variant": job[4],
                                  "config": job[2], "status": "build_failure",
                                  "error": "o processo de geração morreu 2 vezes com este modelo sozinho: "
                                           f"{type(exc).__name__}: {exc}"}
                    save(record)
                    done_gen += 1
                    if record.get("status") == "ok" and record.get("kind") == "tflite":
                        if measure == "qemu":
                            queue_for_probe(record)
                        else:
                            finish_model(record)
                else:
                    batch = probe_futures.pop(future)
                    results = future.result()
                    for record in batch:
                        record["probe"] = results.get(probe_name(record), {"status": "no_output"})
                        save(record)
                        finish_model(record)
            if broken or any(f.done() and isinstance(f.exception(), BrokenProcessPool) for f in gen_futures):
                for future, job in list(gen_futures.items()):
                    gen_futures.pop(future)
                    suspects.append(job)
                gen_pool.shutdown(wait=False, cancel_futures=True)
                print(f"[memory_sweep] {time.strftime('%H:%M:%S')} um processo de geração morreu "
                      f"(falta de memória?); recriando o pool e refazendo {len(suspects)} modelos um a um",
                      flush=True)
                gen_pool = new_gen_pool()
            submit_gen()
            if time.monotonic() - last_summary > 120 or not (gen_futures or probe_futures or to_probe):
                summary = write_summary()
                rate = done_gen / max(1e-9, time.monotonic() - t0)
                left = (len(jobs) - done_gen) / rate if rate else float("inf")
                print(f"[memory_sweep] {time.strftime('%H:%M:%S')} gerados {done_gen}/{len(jobs)} "
                      f"({rate * 60:.0f}/min, faltam ~{left / 60:.0f} min) | medidos {summary['probed']} "
                      f"| na fila da sonda {len(to_probe) + sum(len(b) for b in probe_futures.values())} "
                      f"| falhas {len(summary['failures'])} {summary['failure_counts']}", flush=True)
                last_summary = time.monotonic()
    finally:
        gen_pool.shutdown(wait=True, cancel_futures=True)
        if probe_pool is not None:
            probe_pool.shutdown(wait=True, cancel_futures=True)
        results_file.close()

    summary = write_summary()
    print(f"[memory_sweep] fim: {summary['iterations']} iterações, {len(summary['failures'])} com falha; "
          f"relatório em {out / 'summary.md'}", flush=True)
    return 1 if summary["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
