# ecg01: Classificação de ECG com Tiny Transformer 

**Projeto:** B.A.L.A.S  
**Data:** Dezembro de 2026  
**Builder:** `python_scripts/dse/builders/ecg_classification.py`  
**Espaço de busca:** `configs/ecg.toml`  
**Referência:** `configs/new_workloads/ecg01_reference.toml`  
**Commit:** `299288e`

---

## Índice
1. [O Modelo](#1-o-modelo)
2. [Ponto de Partida](#2-ponto-de-partida)
3. [Builder Parametrizado](#3-builder-parametrizado)
4. [Custo Analítico Próprio](#4-custo-analítico-próprio)
5. [Espaço de Busca](#5-espaço-de-busca)
6. [Firmware da NPU](#6-firmware-da-npu)
7. [O Problema do SOFTMAX UINT8](#7-o-problema-do-softmax-uint8)
8. [Integração com o Experimento CPU x NPU](#8-integração-com-o-experimento-cpu-x-npu)
9. [Testes](#9-testes)
10. [Resultados na Placa](#10-resultados-na-placa)
11. [Pendências](#11-pendências)
12. [Como Rodar](#12-como-rodar)

---

## 1. O Modelo

Classificação de batimentos de ECG
com um transformer pequeno.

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

4.713 parâmetros, 86.096 MACs, 49 operadores TFLite. Simplificações em
relação ao S177 (que tem 66 tokens, embedding 16, 8 cabeças, 1 camada e FFN
128):

- Sem embedding posicional (é uma soma com constante, sem MACs).
- BatchNorm no lugar de LayerNorm: com LayerNorm o conversor insere trechos
  em float (`DEQUANTIZE`/`QUANTIZE`) no meio do modelo INT8.

---

## 2. Ponto de Partida

O builder veio do branch `camii` (commit `9238e5a`, "fase 1"), como modelo
fixo: `GRID_KEYS = ("variant",)`, sem `estimate_cost` nem `canonicalize`, e
`_check_specs` recusando outras formas de entrada. Além disso:

- O firmware `npu-tflite-test` não registrava `BATCH_MATMUL` nem `TRANSPOSE`,
  que a atenção usa. O `cpu_vs_npu` marcaria todo modelo como
  `op_nao_suportado`.
- O `GraphSpec`, usado pelos outros builders para o custo analítico, não
  representa atenção (reshape em tokens, Dense por token, `BATCH_MATMUL`,
  `TRANSPOSE`, `MEAN`).

---

## 3. Builder Parametrizado

O modelo Keras ficou parametrizado pelas chaves do grid, e os defaults
reproduzem a referência exatamente (mesmos 4.713 params, 86.096 MACs e 49
ops):

| Chave | Significado | Referência |
|---|---|---|
| `patch_size` | amostras por token (256 / patch_size tokens) | 16 |
| `embed_dim` | dimensão do embedding | 16 |
| `num_heads` | cabeças de atenção | 2 |
| `key_dim` | dimensão por cabeça | 8 |
| `num_blocks` | blocos encoder | 2 |
| `ffn_ratio` | FFN = ffn_ratio x embed_dim | 2 (FFN 32) |
| `activation` | ativação da FFN | relu |

A atenção continua sempre com softmax; só a FFN varia de ativação.
`patch_size` precisa dividir as 256 amostras de entrada (o builder recusa os
demais). Só `activation`/`leaky_slope` têm canonicalização (não há chaves
inativas).

---

## 4. Custo Analítico Próprio

Em vez de estender o `GraphSpec` com todos os nós de atenção, o builder tem o
próprio `estimate_cost`, sem TensorFlow. Com `T` tokens, `P` amostras por
token, `E` embedding, `H` cabeças, `K` key_dim, `F` FFN, `B` blocos e `C`
classes:

- **MACs:** `T·P·E + B·(3·T·E·H·K + 2·H·T²·K + T·H·K·E + 2·T·E·F) + E·C`.
  O termo `2·H·T²·K` é a atenção (Q·Kᵀ e probabilidades·V), que cresce com o
  quadrado do número de tokens.
- **Params:** pesos e bias de todas as FC, mais `E + 20` constantes que o
  `inspect_tflite` também conta (escala do BatchNorm, escala da atenção,
  formas de `RESHAPE`, permutações de `TRANSPOSE` e o eixo do `MEAN`,
  compartilhadas entre os blocos).
- **Sequência de ops:** molde por bloco, que não depende das dimensões.

Dois detalhes do conversor (TF 2.21) precisaram ser replicados para o pico
de ativação e a simulação do GreedyMemoryPlanner baterem exatamente:

1. **A escala do BatchNorm é fundida nas FC seguintes.** As FC do bloco leem
   o tensor de antes do `MUL`; o `MUL` só alimenta a soma residual.
2. **A FC de key vem antes da de query.** Com **1 cabeça** não há eixo de
   cabeça para permutar: só a key é transposta (1 `TRANSPOSE` por bloco, em
   vez de 4).

Resultado: em 34 modelos (referência, 15 sorteados, 15 aleatórios e 3
casos-limite), params, MACs, sequência de ops, pico de ativação e ativação
planejada bateram exatamente com o `.tflite`.

**Tamanho do `.tflite`.** A fórmula genérica de
`boards.estimate_tflite_bytes` (461 B por op, calibrada em convs)
superestimava 30-80% no transformer, porque metade dos ops são
`RESHAPE`/`TRANSPOSE` baratos. O builder traz a própria estimativa
(`tflite_bytes_estimate`: `params + 2,6·canais + 300·ops + 1527`, erro
máximo de 2,6% em 60 modelos), e `estimate_tflite_bytes` a usa quando o
builder a fornece.

---

## 5. Espaço de Busca

```toml
patch_size  = [8, 16, 32]        # 32, 16 ou 8 tokens
embed_dim   = [8, 16, 24, 32, 48]
num_heads   = [1, 2, 4, 8]       # o S177 usa 8 cabeças
key_dim     = [4, 8, 16]
num_blocks  = [1, 2, 3, 4]
ffn_ratio   = [1, 2, 4]
activation  = ["relu", "relu6", "leaky_relu", "hard_swish", "sigmoid", "tanh"]
leaky_slope = [0.1, 0.3]

[hyperparameters.constraints]
params_ratio = [0.3, 3.0]
```

| Medida (`space_report.py`) | Valor |
|---|---|
| Grid bruto | 25.920 combinações |
| Modelos distintos | 15.120 |
| Na faixa de params | 8.099 (exato) |
| Cabe nas 3 placas | 100% |

**O espaço é pequeno de propósito.** São só 6 dimensões, sem largura por
camada, contra milhões de modelos nos outros benchmarks. A vantagem é que,
com ~30 s por iteração, o espaço inteiro na faixa pode ser medido em cerca de
70 h. Se for preciso um espaço maior, o caminho é variar a FFN ou as cabeças
por bloco.

A faixa de params é 0,3x a 3x, o mesmo critério dos modelos do MLPerf Tiny
(diferente do har01, não há uma referência da literatura muito menor que
justifique descer).

---

## 6. Firmware da NPU

Em `cpp-project/npu-tflite-test/source/model/model_ds_cnn_ops_npu.cpp`:

- `AddBatchMatMul()` e `AddTranspose()` acrescentados; o resolver passou de
  `MicroMutableOpResolver<26>` para `<28>`. A `libtflm.a` do SDK já tinha os
  dois kernels.
- `FIRMWARE_OPS` em `cpu_vs_npu.py` inclui `BATCH_MATMUL` e `TRANSPOSE`.

O firmware compila e linka com os dois ops novos.

---

## 7. O Problema do SOFTMAX UINT8

A primeira medição da referência falhou na NPU com
`Node SOFTMAX (number 6) failed to prepare`, que o script classificou como
`nao_cabe_ram`. Não era memória:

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

A correção (`NEUTRON_ARGS` em `cpu_vs_npu.py`) converte **só o ecg** com
`--exclude-graph-passes ConvertInt8ToUint8`. Os 3 `SOFTMAX` ficam INT8 ->
INT8; em troca, os 2 `BATCH_MATMUL` de probabilidades·V passam a rodar na
CPU (os de Q·Kᵀ continuam na NPU). O passe não foi desligado para os outros
modelos porque é o mesmo que leva o `LOGISTIC` (sigmoid) para a NPU, e isso
mudaria modelos já medidos.

Junto, a classificação de erros do `cpu_vs_npu` passou a tratar
"failed to prepare" como `op_nao_suportado`, e não mais como `nao_cabe_ram`.

---

## 8. Integração com o Experimento CPU x NPU

- `python_scripts/npu/cpu_vs_npu.py`: modelo `ecg` com os modos `referencia`
  e `sincronizado`, e `NEUTRON_ARGS` (seção 7).
- `python_scripts/npu/run_nxp.py` e `python_scripts/npu/parallel_coords.py`:
  incluem o `ecg`.
- `configs/ecg.toml` fica na raiz de `configs/`: o `run_all_benchmarks.py`
  das outras placas passa a incluí-lo automaticamente (ver pendências).

---

## 9. Testes

Em `python_scripts/tests/test_dse_spaces.py`:

- O `ecg.toml` entrou em `NEW_TOMLS` e o `ecg01_reference.toml` em
  `REFERENCE_TOMLS`.
- `MEAN` foi liberado só para o ecg (`ALLOWED_OPS`). Nos outros modelos ele
  continua proibido para garantir o `AVERAGE_POOL_2D` dos `.tflite` oficiais
  do MLPerf Tiny; no ecg, a média sobre os tokens faz parte da própria Spec
  balas.
- A faixa esperada de modelos na faixa é de 5 mil a 20 mil para o ecg
  (`IN_BAND_RANGE`), e não de milhões.
- Teste próprio (`test_ecg_reference_matches_spec`): params, MACs, 49 ops,
  4 `BATCH_MATMUL`, 8 `TRANSPOSE`; 2 `TRANSPOSE` com 1 cabeça; 1 ativação
  extra por bloco com ativação não fundida; `patch_size` que não divide a
  entrada é recusado.

---

## 10. Resultados na Placa

FRDM-MCXN947, firmware `npu-tflite-test`, referência:

| | CPU | NPU |
|---|---|---|
| Latência | 8,48 ms | 4,79 ms (±0,06) |
| Arena usada | 8.740 B | 7.060 B |
| Saída vs PC (`dif_max`) | 17 | 8 |

- **Speedup de 1,77x**, baixo e coerente: 45 de 69 ops vão para a NPU; na
  CPU ficam `TRANSPOSE` x8, `RESHAPE` x4, `MUL` x6, `SOFTMAX` x3,
  `BATCH_MATMUL` x2 e `ADD` x1. O modelo fica fragmentado em várias
  `NeutronGraph`, com idas e voltas entre NPU e CPU.
- O `dif_max` de 17 na CPU (de 256 possíveis, ~7 pontos percentuais de
  probabilidade) vem de implementações int8 diferentes entre o TFLite do PC e
  o TFLM da placa no softmax e no `BATCH_MATMUL` entre ativações, acumuladas
  nos 2 blocos. Não indica erro.

Com a toolchain atual (Neutron SDK 3.2.2 e TFLM do SDK), a atenção só roda
dividida entre NPU e CPU. É o caso em que a NPU menos ajuda na suíte.

---

## 11. Pendências

- **Variantes no `sincronizado`:** rodar cerca de 10 variantes na placa,
  incluindo `num_heads = 1` (grafo diferente) e `num_heads = 8`, e
  ativações não fundidas na FFN.
- **Outras placas:** é a primeira vez que um `BATCH_MATMUL` int8 entre duas
  ativações roda nelas. Confirmar na STM32 (backend padrão stedgeai) e na
  Nordic (commit fixo do TFLM) antes de publicar o `configs/ecg.toml`.
- **Medição ponta a ponta:** a proposta da suíte estendida aponta o ecg01 como candidato natural para
  medir o pré-processamento (filtros de mediana, passa-baixas e Pan-Tompkins
  no S177). Hoje o balas mede só a inferência.

---

## 12. Como Rodar

Referência na NXP:

```bash
.venv/bin/python python_scripts/npu/run_nxp.py referencia --modelos ecg --porta /dev/ttyACM0
```

Algumas variantes do espaço de busca:

```bash
.venv/bin/python python_scripts/npu/run_nxp.py sincronizado --modelos ecg --porta /dev/ttyACM0 --max-variantes 10
```

Tamanho do espaço:

```bash
.venv/bin/python python_scripts/dse/space_report.py --config-toml configs/ecg.toml
```
