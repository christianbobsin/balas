# ecg01: Classificação de ECG com Tiny Transformer

**Projeto:** B.A.L.A.S  
**Data:** Dezembro de 2026  
**Builder:** `python_scripts/dse/builders/ecg_classification.py`  
**Espaço de busca:** `configs/ecg01.toml` (da camii)  
**Referência:** `configs/new_workloads/ecg01_reference.toml`

---

## Índice
1. [O Modelo](#1-o-modelo)
2. [Histórico: Dois Trabalhos em Paralelo](#2-histórico-dois-trabalhos-em-paralelo)
3. [Builder Parametrizado](#3-builder-parametrizado)
4. [Custo Analítico](#4-custo-analítico)
5. [Espaço de Busca](#5-espaço-de-busca)
6. [Firmware da NPU](#6-firmware-da-npu)
7. [Bug da FULLY_CONNECTED na CPU (Dense por Canal)](#7-bug-da-fully_connected-na-cpu-dense-por-canal)
8. [Arena Estimada](#8-arena-estimada)
9. [O Problema do SOFTMAX UINT8](#9-o-problema-do-softmax-uint8)
10. [Integração com o Experimento CPU x NPU](#10-integração-com-o-experimento-cpu-x-npu)
11. [Testes](#11-testes)
12. [Resultados na Placa](#12-resultados-na-placa)
13. [Pendências](#13-pendências)
14. [Como Rodar](#14-como-rodar)

---

## 1. O Modelo

Classificação de batimentos de ECG com um transformer pequeno.

- **Dataset:** MIT-BIH Arrhythmia, derivação MLII, 5 classes AAMI.
- **Estudos de origem:** S177 (Busia et al., 2025, GAP9) e S203 (Jung et
  al., 2025, GAP9 e STM32H743).
- **Papel na suíte:** é o único workload com **atenção** (softmax, produtos
  entre ativações e normalização), que nenhum outro tem.

**Spec balas (versão simplificada do S177):**

```
Entrada 256x1 -> 16 tokens de 16 amostras -> Dense 16 por token
2 blocos encoder:
    MultiHeadAttention (2 cabeças, key_dim 8) -> soma residual -> BN
    -> Dense 32 ReLU -> Dense 16 -> soma residual -> BN
Média sobre os tokens -> Dense 5 softmax
```

86.096 MACs e 49 operadores TFLite. Parâmetros: 4.805 pela conta do Keras
(com as BatchNorm) e 4.713 tensores constantes no `.tflite` (seção 4).
Simplificações em relação ao S177 (que tem 66 tokens, embedding 16, 8
cabeças, 1 camada e FFN 128):

- Sem embedding posicional (é uma soma com constante, sem MACs).
- BatchNorm no lugar de LayerNorm: com LayerNorm o conversor insere trechos
  em float (`DEQUANTIZE`/`QUANTIZE`) no meio do modelo INT8.

---

## 2. Histórico: Dois Trabalhos em Paralelo

O builder veio da "fase 1" do branch `camii` (commit `9238e5a`) como modelo
fixo. A partir dele, dois trabalhos foram feitos em paralelo e depois
juntados no merge de `origin/camii` em `alexandreim` (10/12/2026):

| | `alexandreim` (`299288e`) | `camii` (`c189aa1`, `9dbf161`) |
|---|---|---|
| Espaço de busca | `configs/ecg.toml` (descartado) | `configs/ecg01.toml` (**adotado**) |
| Custo analítico | exato: params do `.tflite`, MACs, ops, pico, planejamento | params (Keras) e MACs |
| CPU na NXP (`tflite-test`) | — | Dense por canal (seção 7) |
| Arena estimada | fórmula antiga | pico do planejamento e `BATCH_MATMUL` (seção 8) |
| NPU (`cpu_vs_npu`) | SOFTMAX INT8 via opção do compilador (seção 9) | identificado; kernel próprio testado, não adotado |
| Firmware NPU | `BATCH_MATMUL` e `TRANSPOSE` no `npu-tflite-test` | cópia própria do firmware (`cpu_vs_npu_novos.py`) |

No merge ficaram o espaço de busca e os dois fixes da camii, o fix da NPU
daqui, e o custo analítico exato daqui, portado para as chaves da camii.

---

## 3. Builder Parametrizado

As chaves do grid (as da camii) e os defaults, que reproduzem a referência:

| Chave | Significado | Referência |
|---|---|---|
| `patch_len` | amostras por token (256 / patch_len tokens) | 16 |
| `d_model` | dimensão de cada token | 16 |
| `num_heads` | cabeças de atenção | 2 |
| `key_dim` | dimensão por cabeça | 8 |
| `num_blocks` | blocos encoder | 2 |
| `ffn_mult` | FFN = d_model x ffn_mult | 2 (FFN 32) |
| `activation` | ativação da FFN | relu |

- A atenção continua sempre com softmax; só a FFN varia de ativação.
- `patch_len` precisa dividir as 256 amostras de entrada.
- A entrada (256 x 1) e a saída (5 classes) são fixas.
- O `ecg01_reference.toml` usa só `variant = ["reference"]`: com o config
  vazio sai a referência.

---

## 4. Custo Analítico

O `GraphSpec`, usado pelos outros builders, não representa atenção. O
builder tem o próprio `estimate_cost`, sem TensorFlow. Com `T` tokens, `P`
amostras por token, `E` = d_model, `H` cabeças, `K` key_dim, `F` FFN, `B`
blocos e `C` classes:

- **MACs:** `T·P·E + B·(3·T·E·H·K + 2·H·T²·K + T·H·K·E + 2·T·E·F) + E·C`.
  O termo `2·H·T²·K` é a atenção (Q·Kᵀ e probabilidades·V), que cresce com o
  quadrado do número de tokens.
- **Dois números de parâmetros:**
  - `params`: pesos e bias das Dense mais as duas BatchNorm por bloco (conta
    do Keras, 4.805 na referência). É o que o filtro `params_ratio` usa;
    trocar essa conta mudaria os modelos sorteados em cada iteração.
  - `params_tflite`: tensores constantes do `.tflite`, a regra do
    `inspect_tflite` (4.713 na referência): pesos e bias das FC, mais
    `E + 20` constantes compartilhadas entre os blocos (escala do BatchNorm,
    escala da atenção, formas de `RESHAPE`, permutações de `TRANSPOSE` e o
    eixo do `MEAN`).
- **Sequência de ops, pico de ativação, ativação planejada e arena:** o
  builder monta o grafo de tensores do `.tflite` e aplica a mesma liveness,
  o mesmo GreedyMemoryPlanner e a mesma conta de arena (seção 8).

Detalhes do conversor (TF 2.21) replicados para os números baterem:

1. **A escala do BatchNorm é fundida nas FC seguintes.** As FC do bloco leem
   o tensor de antes do `MUL`; o `MUL` só alimenta a soma residual.
2. **A FC de key vem antes da de query.**
3. **Com 1 cabeça** só a key é transposta (1 `TRANSPOSE` por bloco, em vez
   de 4), mas os operandos do `BATCH_MATMUL` seguem 4-D (eixo de cabeça de
   tamanho 1), o que importa para a arena.

Resultado: em 65 modelos do `ecg01.toml` (referência, 30 sorteados, 30
aleatórios e 4 casos-limite), `params_tflite`, MACs, sequência de ops, pico,
ativação planejada e arena estimada bateram **exatamente** com o `.tflite`
(`inspect_tflite` e `estimate_tflm_arena`).

**Tamanho do `.tflite`.** A fórmula genérica de
`boards.estimate_tflite_bytes` (461 B por op, calibrada em convs) erra muito
no transformer, porque metade dos ops são `RESHAPE`/`TRANSPOSE` baratos. O
builder traz a própria estimativa (`tflite_bytes_estimate`:
`params_tflite + 26,4·canais + 291,5·ops + 1612`; os ~26 B por canal de
saída vêm da quantização por canal das Dense). Erro máximo de 1,6% em 65
modelos. `estimate_tflite_bytes` a usa quando o builder a fornece.

---

## 5. Espaço de Busca

```toml
patch_len  = [8, 16, 32]      # 32, 16 ou 8 tokens
d_model    = [8, 12, 16, 24, 32]
num_blocks = [1, 2, 3]
num_heads  = [1, 2, 4]
key_dim    = [4, 8, 16]
ffn_mult   = [1, 2, 4]
activation = ["relu", "relu6", "leaky_relu", "hard_swish", "sigmoid", "tanh"]
leaky_slope = [0.1, 0.3]

[hyperparameters.constraints]
params_ratio = [0.3, 3.5]
```

| Medida (`space_report.py`, contagem exata) | Valor |
|---|---|
| Grid bruto | 14.580 combinações |
| Modelos distintos | 7.290 |
| Na faixa de params | 5.820 (80%) |
| Params / referência (p5, p50, p95) | 0,36x, 1,05x, 2,84x |
| MACs / referência (p5, p50, p95) | 0,22x, 1,10x, 5,32x |
| Arena estimada da referência | 14.592 B |
| Cabe nas 3 placas | 100% |

O espaço é pequeno (6 dimensões, sem largura por camada), contra milhões de
modelos nos benchmarks do MLPerf Tiny. Com ~30 s por iteração, dá para medir
todos os modelos da faixa em cerca de 50 h.

---

## 6. Firmware da NPU

Em `cpp-project/npu-tflite-test/source/model/model_ds_cnn_ops_npu.cpp`:

- `AddBatchMatMul()` e `AddTranspose()` acrescentados; o resolver passou de
  `MicroMutableOpResolver<26>` para `<28>`. A `libtflm.a` do SDK já tinha os
  dois kernels.
- `FIRMWARE_OPS` em `cpu_vs_npu.py` inclui `BATCH_MATMUL` e `TRANSPOSE`.

O `cpu_vs_npu_novos.py` da camii, que usa uma cópia própria do firmware com
os mesmos ops e a LSTM, continua no repositório para o pvf01.

---

## 7. Bug da FULLY_CONNECTED na CPU (Dense por Canal)

Fix da camii (`c189aa1`). Pelo fluxo das 3 placas (`run_continuous_experiment`,
firmware `tflite-test`), a placa travava rodando o ecg01 na CPU.

- O gdb mostrou `AbortImpl()` em `EvalQuantizedInt8` da `FULLY_CONNECTED`.
  Com saída 3-D (uma Dense por token, como as da MultiHeadAttention),
  profundidade múltipla de 4 e peso quantizado por tensor, o kernel CMSIS-NN
  faz `TFLITE_DCHECK_GE(data.buffer_conv_1x1_idx, 4)` sobre o índice de um
  scratch (0, 1, 2...), que quase sempre é menor que 4. A checagem está
  errada no tflite-micro desde set/2024, e a biblioteca do SDK vem com os
  DCHECKs ligados.
- **Correção:** as Dense do ecg01 são quantizadas **por canal**
  (`quantize_to_tflite(..., per_channel_dense=True)`); o kernel segue outro
  caminho, sem a checagem. Grafo, operadores, parâmetros e MACs não mudam.
  Os outros builders continuam por tensor, como os `.tflite` oficiais.
- No `cpu_vs_npu` (firmware `npu-tflite-test`) o modelo por tensor rodava sem
  travar, provavelmente por uma biblioteca compilada sem DCHECKs; com a
  quantização por canal, a NPU continua convertendo as FC (45 de 69 ops na
  referência, como antes).

---

## 8. Arena Estimada

Fix da camii (`c189aa1`). A estimativa de arena estava **otimista**:

- Depois do `AllocateTensors()` a arena usada era de 8,7 KB (por tensor) a
  10,7 KB (por canal), mas o `AllocateTensors()` só passava com 12,7 a
  13,3 KB.
- Faltavam o **pico temporário do planejamento** do TFLM
  (`CommitStaticMemoryPlan`: 24 B por tensor, 40 B por buffer planejado e
  12 B por pedido de scratch), que no ecg01 (86 tensores, ~1,8 KB de
  ativações) passa das ativações, e as **cópias transpostas** que cada
  `BATCH_MATMUL` guarda na arena (1.216 B no ecg01).
- A estimativa da referência foi de 10.864 B para 14.592 B. vib01 e AD sobem
  um pouco; os outros modelos não mudam.

O custo analítico do builder usa a mesma conta (`tflm_planning_peak_bytes`,
`batch_matmul_arena_bytes`, `tflm_arena_from_parts`) e bate com a estimativa
feita sobre o `.tflite`.

No `cpu_vs_npu` a arena do firmware é fixa em 340 KB, então isso só afeta a
previsão de "cabe". No fluxo das 3 placas, a arena é dimensionada pela
estimativa, e por isso o `AllocateTensors()` falhava.

---

## 9. O Problema do SOFTMAX UINT8

A medição na NPU falhava com `Node SOFTMAX (number 6) failed to prepare`.

- O neutron_compiler tem um passe, `ConvertInt8ToUint8`, que troca a saída
  dos `SOFTMAX` da atenção de INT8 para **UINT8** (escala 1/256, zero-point
  0), porque o `BATCH_MATMUL` seguinte (probabilidades·V), quando roda na
  NPU, quer probabilidades sem sinal.
- O `SOFTMAX` em si fica na CPU, e o TFLM não tem kernel INT8 -> UINT8 (só
  INT8 -> INT8, INT8 -> INT16 e INT16 -> INT16). O Prepare falha.
- O próprio `--help` do compilador admite a limitação: a troca é
  "numericamente correta", mas "não tem suporte no runtime TFLite".

O que foi testado:

| Tentativa | Saída do SOFTMAX |
|---|---|
| `--exclude-operator-types BATCH_MATMUL` | continua UINT8 |
| `--exclude-operator-plugins SoftmaxPluginC` | continua UINT8 |
| `--exclude-graph-passes FixTransformerQuantization` | continua UINT8 |
| `--exclude-graph-passes ConvertInt8ToUint8` | **INT8** |
| Kernel próprio INT8 -> UINT8 no firmware (camii) | funciona; não adotado para não alterar o runtime |

A correção adotada (`NEUTRON_ARGS` em `cpu_vs_npu.py`) converte **só o ecg**
com `--exclude-graph-passes ConvertInt8ToUint8`. Os 3 `SOFTMAX` ficam INT8 ->
INT8; em troca, os 2 `BATCH_MATMUL` de probabilidades·V passam a rodar na
CPU (os de Q·Kᵀ continuam na NPU). O passe não foi desligado para os outros
modelos porque é o mesmo que leva o `LOGISTIC` (sigmoid) para a NPU, e isso
mudaria modelos já medidos.

A classificação de erros do `cpu_vs_npu` passou a tratar "failed to prepare"
como `op_nao_suportado`, e não mais como `nao_cabe_ram`.

---

## 10. Integração com o Experimento CPU x NPU

- `python_scripts/npu/cpu_vs_npu.py`: modelo `ecg` com os modos `referencia`
  (`new_workloads/ecg01_reference.toml`) e `sincronizado`
  (`configs/ecg01.toml`), e `NEUTRON_ARGS` (seção 9).
- `python_scripts/npu/run_nxp.py` e `python_scripts/npu/parallel_coords.py`:
  incluem o `ecg`.
- `configs/ecg01.toml` fica na raiz de `configs/`: o `run_all_benchmarks.py`
  das outras placas o inclui automaticamente. Como o sorteio é o mesmo, a
  iteração i do `cpu_vs_npu` mede o mesmo modelo que a iteração i das outras
  placas.

---

## 11. Testes

- `python_scripts/tests/test_new_workloads.py` (camii): referência, espaço de
  busca (`TestNewWorkloadSpaces`) e o teste de que nenhuma Dense do ecg01 cai
  no caminho do bug da FC.
- `python_scripts/tests/test_dse_spaces.py`:
  - `ecg01.toml` em `NEW_TOMLS` e `ecg01_reference.toml` em
    `REFERENCE_TOMLS`: o ecg01 passa pelos mesmos testes dos outros modelos
    (custo analítico igual ao `.tflite`, canonicalização, restrições,
    `space_report`).
  - A comparação de parâmetros com o `.tflite` usa `params_tflite` quando o
    builder o fornece.
  - `MEAN` liberado só para o ecg (`ALLOWED_OPS`); nos outros modelos ele
    continua proibido para garantir o `AVERAGE_POOL_2D` dos `.tflite`
    oficiais do MLPerf Tiny.
  - Faixa esperada de 5 mil a 20 mil modelos (`IN_BAND_RANGE`), e não
    milhões.
  - `test_ecg_reference_matches_spec`: 4.805 / 4.713 params, MACs, 49 ops,
    `BATCH_MATMUL`, `TRANSPOSE` (2 com 1 cabeça), ativação não fundida e
    `patch_len` inválido.

---

## 12. Resultados na Placa

Medições **anteriores ao merge**, com pesos por tensor e o espaço de busca
descartado (`configs/ecg.toml`). Os CSVs foram renomeados em
`artifacts/cpu_vs_npu/` (`ecg_referencia.csv.por_tensor_antes_merge` e
`ecg_sincronizado.csv.espaco_antigo`) e servem só como indicação:

| Referência (por tensor) | CPU | NPU |
|---|---|---|
| Latência | 8,48 ms | 4,79 ms (±0,06) |
| Arena usada | 8.740 B | 7.060 B |
| Saída vs PC (`dif_max`) | 17 | 8 |

- **Speedup de 1,77x**, baixo e coerente: na CPU ficam `TRANSPOSE` x8,
  `RESHAPE` x4, `MUL` x6, `SOFTMAX` x3, `BATCH_MATMUL` x2 e `ADD` x1. O
  modelo fica fragmentado em várias `NeutronGraph`, com idas e voltas entre
  NPU e CPU.
- No espaço antigo, 2.474 variantes mediram CPU e NPU `ok`, com speedup de
  1,17x a 3,6x (mediana 1,51x).
- O `dif_max` de 17 na CPU (de 256 possíveis, ~7 pontos percentuais de
  probabilidade) vem de implementações int8 diferentes entre o TFLite do PC e
  o TFLM da placa no softmax e no `BATCH_MATMUL` entre ativações, acumuladas
  nos 2 blocos. Não indica erro.

Com a toolchain atual (Neutron SDK 3.2.2 e TFLM do SDK), a atenção só roda
dividida entre NPU e CPU. É o caso em que a NPU menos ajuda na suíte.

---

## 13. Pendências

- **Medir de novo:** a referência (o hash mudou para `68c897e9…` com a chave
  `variant`, e as Dense agora são por canal) e o espaço `ecg01.toml`.
- **Outras placas:** é a primeira vez que um `BATCH_MATMUL` int8 entre duas
  ativações roda nelas. Confirmar na STM32 (backend padrão stedgeai) e na
  Nordic (commit fixo do TFLM).
- **Medição ponta a ponta:** a proposta da suíte estendida aponta o ecg01
  como candidato natural para medir o pré-processamento (filtros de mediana,
  passa-baixas e Pan-Tompkins no S177). Hoje o balas mede só a inferência.

---

## 14. Como Rodar

Referência na NXP:

```bash
.venv/bin/python python_scripts/npu/run_nxp.py referencia --modelos ecg --porta /dev/ttyACM0
```

Espaço de busca:

```bash
.venv/bin/python python_scripts/npu/run_nxp.py sincronizado --modelos ecg --porta /dev/ttyACM0
```

Tamanho do espaço:

```bash
.venv/bin/python python_scripts/dse/space_report.py --config-toml configs/ecg01.toml
```
