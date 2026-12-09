# 046 — Varredura de memória antes da placa (`memory_sweep.py`)

O travamento do KWS na Nordic (doc 044) só aparecia na placa, na hora do
deploy: a arena que o pipeline gravava no firmware era menor que a que o
TFLM com CMSIS-NN precisa, `AllocateTensors()` falhava e o host esperava
para sempre. O `python_scripts/memory_sweep.py` procura esse tipo de erro em
milhares de modelos antes de qualquer placa.

## O que faz

Você escolhe um TOML de DSE e um limite. O script sorteia os modelos
exatamente como o `run_continuous_experiment.py`: seed = `base_seed` +
iteração, mesmo `sample_config` e mesmo `canonicalize`, com os hashes
repetidos pulados como no loop. Então a iteração *i* da varredura é a
iteração *i* do loop.

### Modelos TFLite (kws, vww, cifar_10, ad, ce_lstm, new_workloads)

1. Para cada modelo, roda o mesmo caminho do loop:
   - `build_and_quantize_model`;
   - `inspect_tflite`;
   - arena do pipeline (`estimate_tensor_arena_size`: stm32tflm + scratch do
     CMSIS-NN), que é o `TENSOR_ARENA_SIZE` que iria para o firmware;
   - MACs;
   - filtro `does_not_fit` de cada placa;
   - ops sem `resolver_map` (o firmware não teria o `Add*()`);
   - um `Invoke()` no interpretador do PC.
2. Com `--measure qemu` (padrão), a sonda `cpp-project/nordic-arena-probe` roda
   no QEMU, na `mps2/an386` (Cortex-M4), com o mesmo módulo tflite-micro e o
   mesmo CMSIS-NN do firmware da Nordic. Em lotes, para cada modelo, ela mede:
   - a menor arena em que `AllocateTensors()` passa (busca binária, passo de 4 B);
   - se a arena do pipeline basta (`AllocateTensors()` com exatamente esse tamanho);
   - o `Invoke()` na arena mínima;
   - a pilha usada pela main.

### Modelos C (ce_random_forest, ce_odl_mlp)

O script roda o `build_c_model`. Em seguida:

- mede RAM e flash reais com o arm-none-eabi-g++ (o que o loop usa);
- compara com o `estimate_cost`;
- aplica o filtro de cada placa;
- compila o C no PC e o compara com a referência em Python, nas 64 primeiras
  amostras ou passos de treino.

## Falhas e avisos

| Falha | Significado |
|---|---|
| `arena_do_pipeline_menor_que_a_minima` | O firmware gravaria uma arena pequena demais (o bug do KWS). |
| `invoke_falhou_na_sonda` | `Invoke()` != 0 na arena mínima. |
| `pilha_acima_da_main_da_nordic` | Pilha acima do `CONFIG_MAIN_STACK_SIZE` efetivo do `nrf52840-tflite-test`: o `prj.conf` tem 4096, mas o `compile.sh` acrescenta o `model.conf` (8192), e o último valor vale. |
| `sonda_no_output`, `sonda_build_failure`, `sonda_probe_error` | A sonda travou, caiu ou não compilou. O script isola o modelo culpado por bisseção. |
| `arena_maior_que_o_maximo_da_sonda` | Precisa de mais de 1 MiB. É falha só se o modelo caberia em alguma placa. |
| `op_sem_resolver_map` | Op que o gerador de firmware não sabe registrar. |
| `invoke_no_pc_falhou` | O `.tflite` não roda nem no PC. |
| `build_failure` | Erro no build/quantização ou no `build_c_model`. Inclui um modelo que derruba o processo de geração duas vezes sozinho. |
| `c_diferente_da_referencia` | O modelo C erra contra a referência: RF com qualquer diferença; ODL com mais de 1e-3, ou com a classe prevista mudando, fora dos casos mal condicionados (ver abaixo). |

Avisos não reprovam o modelo:

- pilha acima de 75%;
- ODL com diferença só de arredondamento (até 1e-3, mesma classe; ver abaixo);
- ODL com treino mal condicionado em float32 (`treino_mal_condicionado_em_float32`, ver abaixo);
- TFLM que aborta numa arena menor que a mínima (`tflm_aborta_com_arena_insuficiente`, ver abaixo);
- `estimate_cost` subestimando a RAM ou a flash real de um modelo C. Isso afeta
  só o `space_report`, porque o loop usa o arm-g++.

## Uso

```
python python_scripts/memory_sweep.py --config-toml configs/kws.toml --limit 10000
python python_scripts/memory_sweep.py --config-toml configs/ce_odl_mlp.toml --limit 10000 --workers 12
python python_scripts/memory_sweep.py --config-toml configs/vww.toml --limit 500 --measure none
python python_scripts/memory_sweep.py --config-toml configs/kws.toml --limit 10000 --summary-only
```

**Saída:** em `artifacts/memory_sweep/<benchmark>/` (ou `--out`), o script grava:

- `results.jsonl`: um registro por iteração; vale a última linha de cada uma;
- `summary.json` e `summary.md`: refeitos a cada 2 min;
- `failures/`: os `.tflite` que falharam.

Os demais `.tflite` são apagados depois de medidos, a menos que se passe
`--keep-models`.

**Retomada:** rodar de novo com o mesmo `--out` continua de onde parou. Os
modelos gerados que ainda não foram medidos vão direto para a sonda.

**Reproduzir no loop:**
`python python_scripts/run_continuous_experiment.py --config-toml <toml> --target nordic --iteration-index <i>`.

### Paralelismo

- `--workers`: processos de geração. O padrão é metade das CPUs; cada processo
  com TF ocupa ~0,3–1 GB.
- `--probe-workers`: builds e QEMU da sonda ao mesmo tempo, cada um na própria
  pasta de build. Os builds usam `CMAKE_BUILD_PARALLEL_LEVEL` igual à metade
  das CPUs.
- **Processo morto:** se um processo de geração morre (por exemplo, pelo OOM
  killer), o pool é recriado e os modelos em andamento são refeitos um por vez.

**Requisitos da medição:** os mesmos do `nordic_arena_probe.py` (NCS v3.4.0,
`NRFUTIL_BIN` e QEMU ARM). Para a arena do pipeline ser a do loop, o
`stm32tflm` tem de estar disponível; o relatório diz qual foi usado.

## Limites

- A sonda mede o TFLM da **Nordic**. O STM32 e o NXP usam outras versões do
  TFLM/CMSIS-NN, e a arena mínima deles pode diferir em algumas centenas de
  bytes.
- `UNIDIRECTIONAL_SEQUENCE_LSTM` (ce_lstm, pvf01) e `BATCH_MATMUL` (ecg01) não
  linkam com o CMSIS-NN do NCS v3.4.0 (doc 044). Esses modelos só passam pelas
  checagens da geração e aparecem como "pulados" na sonda.
- **Pilha:** cada tentativa (`AllocateTensors` e, na arena mínima, `Invoke`)
  roda numa thread nova da sonda, e `stack_used` é a maior marca d'água
  (`k_thread_stack_space_get`) entre as tentativas do modelo. No KWS deu
  1.264 B, contra 8.192 B da main da Nordic. A main do firmware real tem frames
  próprios (serial, profiler) que a sonda não tem.
- **`abort()` do TFLM:** com arena menor que a mínima, o TFLM do NCS pode
  abortar em vez de devolver erro (doc 044). A sonda devolve o controle ao
  kernel no `k_sys_fatal_error_handler`, conta a tentativa como falha de
  alocação e segue a busca. O modelo ganha o aviso
  `tflm_aborta_com_arena_insuficiente`. Antes disso, esses modelos saíam como
  `sonda_no_output`.
- **ODL:** o C soma em sequência e o numpy usa BLAS. Em float32, o Adam amplifica
  essa diferença. Num ODL 40→128→32→32→10, o erro começa em ~3e-7, estabiliza em
  ~2e-5 após ~30 passos e a classe prevista é a mesma em 300 de 300 passos.
  Por isso a tolerância é 1e-4, e entre 1e-4 e 1e-3 com a mesma classe conta
  como aviso.
- **ODL mal condicionado:** com lr alto, batch 1 e tanh (SGD com lr 0,03 e três
  camadas, ou Adam com tanh saturado), duas implementações float32 corretas da
  mesma conta, que só arredondam as somas de jeitos diferentes, chegam a
  terminar a 0,38 uma da outra em 64 passos. Quando o C passa da tolerância, a
  checagem roda uma segunda referência, que acumula os produtos em float64 e
  arredonda para float32, e olha só os passos em que as duas referências ainda
  concordam (até 1e-4). Se elas chegam a discordar antes do fim, se o C
  concorda nesses passos (até 1e-3) e se são pelo menos 8 passos, é aviso;
  senão, falha. Bugs injetados no C (derivada da tanh ou da sigmoid
  errada) falham já nesses primeiros passos, inclusive nos modelos mal
  condicionados.
- **tanh/exp:** o `np.tanh` e o `np.exp` do numpy em float32 erram o último bit
  em ~1/3 das entradas. A `tanhf`/`expf` da libm, que o C usa, quase nunca.
  A referência do ODL calcula em float64 e arredonda; antes disso, Adam com tanh
  saturado deixava o C a até 0,535 da referência.
