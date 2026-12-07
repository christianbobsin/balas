# har01: Atividade Humana com CNN 1D 

**Projeto:** B.A.L.A.S  
**Data:** Dezembro de 2026  
**Builder:** `python_scripts/dse/builders/human_activity.py`  
**Espaço de busca:** `configs/har.toml`  
**Referência:** `configs/new_workloads/har01_reference.toml`  
**Commit:** `08e85d7`

---

## Índice
1. [O Modelo](#1-o-modelo)
2. [Ponto de Partida](#2-ponto-de-partida)
3. [O Que Foi Feito](#3-o-que-foi-feito)
4. [Espaço de Busca](#4-espaço-de-busca)
5. [Por Que Esse Espaço (TinyTNAS)](#5-por-que-esse-espaço-tinytnas)
6. [Integração com o Experimento CPU x NPU](#6-integração-com-o-experimento-cpu-x-npu)
7. [Testes](#7-testes)
8. [Resultados na Placa](#8-resultados-na-placa)
9. [Pendências](#9-pendências)
10. [Como Rodar](#10-como-rodar)

---

## 1. O Modelo

O har01 classifica atividade humana a
partir de sinais inerciais brutos, sem features extraídas.

- **Dataset de referência:** UCI-HAR (6 classes, 9 canais inerciais, janelas
  de 128 amostras a 50 Hz).
- **Estudos de origem:** S29, S148, S162, S165 e S265. É a evidência mais
  forte da proposta (19 workloads em 18 estudos).
- **Papel na suíte:** não traz operação nova; cobre a lacuna das séries
  temporais, que o MLPerf Tiny não tem.

**Spec balas (referência):**

```
Entrada 128x1x9
Conv(5x1) 16 -> BN -> ReLU -> MaxPool(2x1)
Conv(5x1) 32 -> BN -> ReLU -> MaxPool(2x1)
Conv(3x1) 64 -> BN -> ReLU
AvgPool global -> Flatten -> Dense 6 softmax
```

9.926 parâmetros, 452.992 MACs. A convolução 1D é feita com `Conv2D` de
kernel `(k, 1)` sobre a entrada `(T, 1, C)`, o que gera `CONV_2D` direto, sem
os `RESHAPE`/`EXPAND_DIMS` que o `Conv1D` do Keras insere.

---

## 2. Ponto de Partida

O builder veio do branch `camii` (commit `9238e5a`, "fase 1"). Era um modelo
fixo:

- `GRID_KEYS = ("variant",)`: a chave existia só para o TOML ter um grid
  válido; o builder ignorava o config.
- `_check_specs` recusava qualquer `input_shape` ou `num_classes` diferente.
- Não tinha `estimate_cost` nem `canonicalize`.

Sem essas funções, o modelo não funciona com a amostragem dos outros quatro
benchmarks (`python_scripts/dse/sampling.py`). Ela aplica as restrições de
tamanho com o custo analítico, sem TensorFlow, e usa a canonicalização para
que modelos iguais tenham o mesmo hash.

---

## 3. O Que Foi Feito

### 3.1 MaxPool no GraphSpec

O `GraphSpec` (`python_scripts/dse/builders/_graph.py`) é a representação
analítica comum aos builders: a partir dele saem o modelo Keras e o custo
(params, MACs, sequência de ops, pico de ativação e simulação do
GreedyMemoryPlanner do TFLM). Ele tinha `avgpool`, mas não `maxpool`, e a
referência do HAR usa MaxPool. Foi acrescentado:

- `GraphSpec.maxpool(name, x, pool)`: padding `valid`, stride igual ao pool
  (default do Keras).
- `MAX_POOL_2D` no mapeamento de ops do `summary()`.
- `MaxPooling2D` no `build_keras()`.

### 3.2 Builder parametrizado

`human_activity.py` foi reescrito no formato GraphSpec, como os builders de
KWS, VWW, IC e AD:

- `architecture(config)` monta o grafo; `estimate_cost` e
  `build_keras_model` saem dele.
- Os defaults reproduzem exatamente a Spec balas (mesmos params, MACs e
  sequência de ops).
- `canonicalize` anula ou normaliza as chaves sem efeito:
  - `downsample_blocks` é limitado a `conv_blocks - 1` (o último bloco nunca
    reduz, como na referência);
  - `downsample` vira `None` quando `downsample_blocks = 0`;
  - `kernel_mid` vira `None` com 2 blocos (só existem o primeiro e o último).
- `window_length` muda o comprimento da entrada, como o `input_size` do VWW.

Estrutura de cada bloco `i`:

| `conv_type` | Operações |
|---|---|
| `standard` | Conv (k x 1) -> BN -> ativação |
| `separable` | DepthwiseConv (k x 1) -> BN -> ativação -> Conv 1x1 -> BN -> ativação |

- Kernel: `kernel_first` no bloco 1, `kernel_last` no último, `kernel_mid`
  nos demais.
- Canais: `base_channels` no bloco 1; depois `int(anterior * channel_growth)`.
- Se `i <= downsample_blocks`, o bloco reduz o tempo pela metade ao final:
  MaxPool ou AvgPool (2x1) depois do bloco, ou stride 2 na conv (no
  depthwise, se separável).
- Cabeça: AvgPool global (gera `AVERAGE_POOL_2D`, não `MEAN`), Dense oculta
  opcional (`dense_units`) e Dense de classificação.

---

## 4. Espaço de Busca

```toml
conv_blocks       = [2, 3, 4, 5, 6]
base_channels     = [4, 8, 12, 16, 24, 32]
channel_growth    = [1.0, 1.5, 2.0]          # 1,5 = TinyTNAS; 2,0 = referência
kernel_first      = [3, 5, 7, 9]
kernel_mid        = [3, 5, 7]
kernel_last       = [3, 5, 7]
conv_type         = ["standard", "separable"]
downsample        = ["maxpool", "stride", "avgpool"]
downsample_blocks = [0, 1, 2, 3]
dense_units       = [0, 16, 32]
window_length     = [64, 128, 256]           # 1,28 s, 2,56 s e 5,12 s a 50 Hz
activation        = ["relu", "relu6", "leaky_relu", "hard_swish", "sigmoid", "tanh"]
leaky_slope       = [0.1, 0.3]

[hyperparameters.constraints]
params_ratio = [0.1, 3.0]
```

| Medida (`space_report.py`, 30.000 amostras) | Valor |
|---|---|
| Grid bruto | 8.398.080 combinações |
| Modelos distintos | 3.129.840 |
| Na faixa de params | ~1,92 milhão (61%) |
| Cabe nas 3 placas | 100% |

Decisões:

- **`downsample_blocks` até 3:** com janela de 64 e 3 reduções, o mapa
  termina em 8 amostras, sempre maior que o maior kernel aplicado depois da
  redução (7). Assim não é preciso limitar o kernel ao comprimento, como o
  `_capped_kernel` do VWW, nem lidar com modelos duplicados por causa disso.
- **`params_ratio` começa em 0,1, e não em 0,3** como nos quatro modelos do
  MLPerf Tiny. Ver a seção 5.
- O HAR é pequeno (cerca de 10 mil params e 3 KB de ativação): todos os
  modelos cabem nas três placas. A entrada (até 256 x 9 floats, ~9 KB) cabe no
  heap de 32 KB da NXP.

---

## 5. Por Que Esse Espaço (TinyTNAS)

Um dos estudos de origem é o TinyTNAS (S265, repositório `BidyutSaha/TinyTNAS`, arXiv
2408.16535), um NAS para séries temporais em MCU que usa o UCI-HAR. O espaço
dele foi avaliado como base:

- **Molde fixo:** `SeparableConv1D(k, 3)` -> `c` vezes [`MaxPool1D(2)` ->
  `SeparableConv1D`, canais x1,5] -> `GlobalAveragePooling1D` ->
  `Dense(1,5 n)` -> `Dense(classes)`. Sempre ReLU, sem BatchNorm.
- **Só 2 dimensões buscadas:** `k` (filtros iniciais) e `c` (blocos, de 0 a
  4). Kernel, stride, pool e ativação fixos.
- **Objetivo:** maior acurácia dentro de 20 KB de RAM, 64 KB de flash e 60
  mil MACs. No UCI-HAR, 93,4% com ~53 mil MACs (~0,12x a referência do
  balas).

Sozinho, ele não serve ao objetivo do experimento (comparar o desempenho de
modelos com parâmetros diferentes, com e sem NPU):

1. Variar só largura e profundidade gera modelos que diferem quase só em
   escala. Para a NPU importam kernel, conv padrão ou separável, MaxPool ou
   stride, e a ativação (fundida ou não).
2. Todos os modelos dele ficam abaixo de 0,3x a referência, faixa que o
   filtro dos outros benchmarks exclui.
3. Ele otimiza acurácia; o balas mede custo com pesos aleatórios.

Por isso o molde do TinyTNAS entrou como uma **região** do grid, e não como
o grid inteiro: `base_channels` 4 e 8, `channel_growth = 1.5`, kernel 3,
`conv_type = separable`, MaxPool depois de cada bloco e Dense oculta. O
`params_ratio` desceu para 0,1 para incluir modelos desse tamanho, que são o
que a literatura de HAR em MCU usa.

---

## 6. Integração com o Experimento CPU x NPU

- `python_scripts/npu/cpu_vs_npu.py`: modelo `har` com os modos `referencia`
  e `sincronizado`. O `--modelos all` passou a incluir só os modelos que têm
  o modo pedido (o har não tem os grids antigos `dse` e `dse_novo`).
- `python_scripts/npu/run_nxp.py` e `python_scripts/npu/parallel_coords.py`:
  incluem o `har`.
- O firmware `npu-tflite-test` já registrava todos os ops do HAR
  (`MAX_POOL_2D` inclusive). O `resolver_map` do gerador de código das outras
  placas também.
- `configs/har.toml` fica na raiz de `configs/`: o `run_all_benchmarks.py`
  das outras placas passa a incluir o HAR automaticamente, medindo os mesmos
  `iteration_index`.

---

## 7. Testes

Em `python_scripts/tests/test_dse_spaces.py`:

- O `har.toml` entrou em `NEW_TOMLS` e o `har01_reference.toml` em
  `REFERENCE_TOMLS`: o HAR passa pelos mesmos testes dos outros modelos
  (canonicalização, restrições, determinismo, contagem de distintos, todas as
  ativações sorteadas, custo analítico igual ao `.tflite`).
- `MAX_POOL_2D` foi liberado só para o HAR (`ALLOWED_OPS`). Nos outros
  modelos ele continua proibido, porque nenhuma referência do MLPerf Tiny o
  usa.
- A checagem de pooling global vale só para o último `AVERAGE_POOL_2D` (o HAR
  também reduz o tempo com AvgPool entre blocos).
- A tolerância da estimativa do tamanho do `.tflite` é de 30% para o HAR (20%
  nos outros): modelos de ~1 mil params com muitas ativações não fundidas são
  superestimados em até ~21% (lado seguro).
- Testes próprios: referência igual à Spec balas, molde do TinyTNAS
  alcançável pelo grid, regras de canonicalização.

Validação extra: em 45 modelos (40 sorteados e 5 extremos), params, MACs,
sequência de ops e ativação planejada bateram exatamente com o `.tflite`.

---

## 8. Resultados na Placa

FRDM-MCXN947, firmware `npu-tflite-test`:

| Referência | CPU | NPU | Speedup |
|---|---|---|---|
| har01 | 9,18 ms | 0,72 ms | 12,7x |

Na NPU ficam só `PAD` e `SOFTMAX` na CPU, como nos outros modelos.

Primeiras 60 iterações do `sincronizado`:

- 51 com CPU e NPU `ok`; 9 com NPU `op_nao_suportado` por causa do `SLICE`
  (seção 9, já corrigido; essas 9 iterações foram retiradas do CSV para serem
  medidas de novo).
- Speedup de 0,91x a 20,6x (mediana 1,68x); em 12 variantes a NPU foi mais
  lenta que a CPU.
- O padrão é o mesmo dos outros modelos: ativação fundida (relu, relu6) dá
  speedup alto; sigmoid, tanh, leaky_relu e hard_swish deixam convs na CPU e
  o speedup cai para perto de 1x.
- **O neutron_compiler não converte depthwise com kernel 9.** Nas variantes
  separáveis com `kernel_first = 9`, o depthwise 9x1 do primeiro bloco fica
  na CPU; os de kernel 3, 5 e 7 vão para a NPU. Não foi testado se o mesmo
  vale para conv padrão.
- Cerca de 29 s por iteração, quase tudo custo fixo de compilar e gravar.

---

## 9. Pendências e Problemas Resolvidos

### SLICE no modelo convertido (resolvido)

Em 9 das 60 primeiras variantes, a NPU ficou `op_nao_suportado`: o
neutron_compiler inseriu um `SLICE`, que o firmware não registra. Exemplo
(`987c64c83d7285e9`, separável, canais 16 -> 24 -> 36 -> 54):

```
PAD            [1,64,1,9]  -> [1,64,1,12]
NeutronGraph   [1,64,1,12] -> [1,56]        convs + AvgPool
SLICE          [1,56]      -> [1,54]        begin=[0,0] size=[1,54]
NeutronGraph   [1,54]      -> [1,6]         Dense oculta + classificador
SOFTMAX
```

- A Neutron trabalha com canais em múltiplos de 8: preenche 54 até 56. Quando
  o grafo é partido em duas `NeutronGraph` num tensor desalinhado, o
  compilador recorta de volta com um `SLICE`.
- Só acontece no HAR (nenhum `SLICE` em mais de 16 mil variantes de IC, KWS,
  VWW e AD, cujos grids usam larguras múltiplas de 8), e só com
  `channel_growth = 1.5` (9 de 22 variantes), que gera canais irregulares.
- A `libtflm.a` do SDK não tem o kernel `SLICE` (só `STRIDED_SLICE`), então
  não bastava registrá-lo. Nenhuma opção do compilador evita o recorte
  (`--exclude-graph-passes ConvertStridedSliceToSlice` foi testado).

**Correção** (`trocar_slice_por_strided_slice` em `cpu_vs_npu.py`, chamada
pelo `converter_npu`): depois da conversão, cada `SLICE` é trocado por um
`STRIDED_SLICE` equivalente (`end = begin + size`, stride 1), que o firmware
já registra. O custo na CPU é copiar algumas dezenas de bytes.

- O empacotador Python do schema TFLite ignora o `force_align: 16` dos
  buffers. A reescrita reempacota mantendo os dados alinhados a 16 bytes,
  como o conversor grava (os pesos e o microcódigo das `NeutronGraph` podem
  depender disso). Conferido no modelo acima: nenhum buffer desalinhado,
  conteúdo dos buffers e opções das `NeutronGraph` preservados.
- Num modelo de teste com `tf.slice`, a saída é idêntica antes e depois da
  troca; o firmware compila com o modelo do HAR reescrito.
- Modelos sem `SLICE` não são reescritos. O campo `slices_reescritos` em
  `detalhes.json` (pasta de cada variante) diz quantos foram trocados; no CSV,
  a troca aparece como `STRIDED_SLICE` em `npu_ops_que_ficam_na_cpu`.

As 9 iterações afetadas foram retiradas do `har_sincronizado.csv` (cópia em
`har_sincronizado.csv.antes_strided_slice`) e são medidas de novo na próxima
execução.

### Pendências

- **Medição ponta a ponta.** A proposta da suíte estendida pede, para séries
  temporais, latência só da inferência e ponta a ponta (com o
  pré-processamento). O har01 usa sinal
  bruto, mas o UCI-HAR tem filtros na origem (mediana e passa-baixas). Hoje o
  balas mede só a inferência.
- **Outras placas:** confirmar que STM32 e Nordic medem o `configs/har.toml`.

---

## 10. Como Rodar

Referência na NXP:

```bash
.venv/bin/python python_scripts/npu/run_nxp.py referencia --modelos har --porta /dev/ttyACM0
```

Espaço de busca, com rodízio por tempo junto de outros modelos:

```bash
.venv/bin/python python_scripts/npu/run_nxp.py sincronizado --modelos ic,ad,har --porta /dev/ttyACM0 --fatia-min 60 --tempo-total-h 84
```

Tamanho do espaço:

```bash
.venv/bin/python python_scripts/dse/space_report.py --config-toml configs/har.toml
```
