# 045 — Suíte estendida `ce_`: LSTM, Random Forest e ODL-MLP

Data: 2026-12-09. Branch: `new-models`.

## O que entrou

Três dos sete modelos de `~/Desktop/bolsa-embarcados/modelos_propostos.md`
(convertido do PDF). Os outros quatro ficaram de fora de propósito. Cada um
tem um builder, um TOML de DSE e um TOML de referência. Cada TOML abre com um
comentário que explica o tipo de rede.

| Builder | Item | Tipo | Saída do builder | TOMLs |
|---|---|---|---|---|
| `ce_lstm` | E5 | LSTM (recorrente) | `.tflite` INT8 (TFLM) | `configs/ce_lstm.toml`, `configs/ce_lstm_reference.toml` |
| `ce_random_forest` | E2a | Random Forest | C++ (`MyModel`) | `configs/ce_random_forest.toml`, `configs/ce_random_forest_reference.toml` |
| `ce_odl_mlp` | E2b | MLP treinado na placa | C++ (`MyModel`) | `configs/ce_odl_mlp.toml`, `configs/ce_odl_mlp_reference.toml` |

**Todos os parâmetros do modelo são chaves do grid.** O TOML de referência dá
um valor só a cada chave, e o `validate_grid` não reclama de nenhum dos seis.

### ce_lstm (E5)

- A referência é o pvf01: 4.941 params, 442.496 MACs e os mesmos ops
  (`UNIDIRECTIONAL_SEQUENCE_LSTM` + `STRIDED_SLICE` + `FULLY_CONNECTED`).
- O DSE varia:
  - a janela;
  - as features;
  - de 1 a 4 camadas, com largura por camada (`lstm_units_i`);
  - a Dense oculta e sua ativação;
  - o horizonte;
  - o `unit_forget_bias`.
- `estimate_cost` = `.tflite` em params, MACs e ops (testado em configurações sorteadas).
- Precisa de `tf_keras`.

### ce_random_forest (E2a)

- Treina com o scikit-learn e gera C++ no estilo do emlearn. Há dois layouts:
  - **tabela**: vetores de nós e um laço;
  - **inline**: `if/else` por árvore.
- Os limiares são float32 ou int16 (Q15), e o voto é por maioria ou por soma
  de probabilidades.
- **A saída do C é idêntica à referência em Python** nos 8 casos. Com voto
  "proba", ela concorda 100% com o `predict` do scikit-learn.
- O firmware repete a predição `timing_repeats` vezes dentro do tempo medido,
  e o loop divide pelo número de repetições. Isso é necessário porque o
  relógio da Nordic é de 32.768 Hz (30,5 us) e uma predição leva poucos us.
- Referência (escolha documentada; o E2a não publica os hiperparâmetros):
  - 10 árvores, profundidade 10, sqrt, gini;
  - 9.566 nós, 98,5 comparações por inferência;
  - 48 KB de flash e 360 B de RAM (arm-gcc -Os, Cortex-M4);
  - acurácia 0,846 no sintético.

### ce_odl_mlp (E2b)

- Cada amostra enviada à placa (features + rótulo) é **um passo de treino**:
  forward, backward e SGD, momentum ou Adam, em float32.
- O tempo medido é o de uma atualização. O map JSON guarda:
  - acurácia antes e depois de `device_updates` atualizações, simuladas no PC
    com a mesma conta em float32 (C = Python até 1e-5 em 300 passos, nas
    combinações de otimizador, perda, ativação, `trainable` e batch);
  - MACs de forward e de backward;
  - RAM por parte: pesos, gradientes, estado do otimizador, ativações.
- **A RAM analítica é igual, byte a byte, ao `.data` + `.bss` do arm-gcc.**
- Referência (escolha documentada):
  - 40 → 32 → 16 → 10, relu, SGD com lr 0,003, batch 1;
  - 2.010 params, 4.576 MACs por passo, 16.948 B de RAM;
  - acurácia 0,803 → 0,815 em 1.000 atualizações.

  Com lr 0,01, que era o meu primeiro valor, a acurácia caía para 0,792.

## Dados (RF e ODL)

- Por padrão, os dados são **sintéticos no formato do TON_IoT**: 40 features,
  10 classes, as mesmas proporções do `train_test_network.csv` e semente fixa.
  Com eles, o custo é realista e a acurácia não.
- O real entra com `dataset = ["ton_iot"]` e o CSV em `datasets/ton_iot/`.
  Ver `~/Desktop/bolsa-embarcados/guia-download-ton-iot.md`.
- O carregador (`python_scripts/dse/ce_datasets.py`):
  - usa só o módulo `csv` + numpy, sem pandas;
  - foi testado com um CSV falso nas 45 colunas do TON_IoT e com 461.043
    linhas (4,5 s).

## Como os modelos C passam pelo loop

O código é `python_scripts/dse/c_models.py` e o ramo `is_c_model` de `run_continuous_experiment.py`.

1. O builder devolve um `CModel` com:
   - `model.h`, `model.cpp` e `c_model_data.h`;
   - as métricas;
   - um conjunto de amostras reais (linhas de teste para o RF; o fluxo de
     treino, em ordem, para o ODL).
2. **Tamanho:** o arm-none-eabi-g++ compila o `model.cpp`.
   - `arena_estimated` = RAM estática (`.data` + `.bss`);
   - `tflite_bytes` = flash (`.text` + `.rodata` + `.data`).

   O filtro `does_not_fit` usa esses dois números como no TFLM.
3. **Dry-run:** o g++ do PC compila o mesmo C++ com um harness que imita o
   `main` das placas, roda as amostras e mede o `invoke()`.
4. **Placa:** `HardwareAdapter.generate_c_code` grava a pasta da placa e liga
   `BALAS_MODEL_KIND=c`. O `compile.sh` então faz, por placa:
   - **Nordic**: `-DBALAS_NORDIC_MODEL_KIND=c` + `c_model.conf`, que liga a FPU
     e a libstdc++ e não usa TFLM;
   - **STM32**: backend `c` no CMake;
   - **NXP**: grava `model.h` e `model.cpp` em `tflite-test/model/`. O próximo
     modelo TFLM recopia os templates.

O `MyModel` dos modelos C tem a mesma interface do TFLM:

- `read_input()` lê floats da serial;
- `invoke()` roda o modelo;
- `get_output()` copia a saída.

Ele também tem `is_ready()` (sempre `true`), para funcionar com o `main` da
Nordic da branch `kws-fix`.

## O que foi verificado sem placa

| Teste | Resultado |
|---|---|
| `python -m unittest python_scripts.tests.test_ce_models` | 31 testes OK |
| Suítes existentes (`test_dse_spaces`, `test_new_workloads`) | OK |
| Dry-run do loop: referências e 3 iterações do DSE do ODL | linhas completas no CSV e no map |
| Nordic `nrf52840dk`, `compile.sh` com RF e ODL | RF: FLASH 69 KB, RAM 38 KB; ODL: FLASH 31 KB, RAM 55 KB |
| Nordic no QEMU (`mps2/an386`), protocolo do host | RF: ~4 us por predição; ODL: ~60 us por passo (QEMU, só ordem de grandeza) |
| STM32 (`compile.sh`, backend `c`) | RF e ODL compilam e linkam |
| NXP | sem MCUXpresso aqui; o `model.cpp` gerado compila com os headers de `tflite-test/model/` e um `main` igual ao do `MCXN947_Project.cpp` (arm-gcc, Cortex-M33) |

## Merge com a branch `kws-fix`

As duas branches mexem no `run_continuous_experiment.py`, mas o merge é
automático. Ele foi testado num worktree temporário: o `main` da Nordic da
`kws-fix` (que chama `is_ready()`) compila com o ODL desta branch e roda no
QEMU com o envio novo do host.

## Limites e pendências

- **Medir nas três placas.** Os tempos de QEMU não valem como medida.
- **`ce_lstm` (e o pvf01) na Nordic.** O CMSIS-NN do NCS v3.4.0 tem o
  `arm_lstm_unidirectional_s8`, que o kernel LSTM do tflite-micro `fcc760af`
  chama, mas o CMake do módulo não o compila (nem o `arm_vector_sum_s8_s64`).
  O `CMakeLists.txt` do `nrf52840-tflite-test` agora compila os dois; antes, o
  resultado era `compile.sh: build_error`. O firmware linka e a sonda (QEMU)
  roda os modelos na arena mínima. Falta rodar na placa.
- **O firmware TFLM da Nordic roda sem FPU** (`# CONFIG_FPU is not set`). Para
  INT8 quase não muda nada, mas vale saber ao comparar com os modelos C, que
  ligam a FPU.
- **Resolução do relógio no ODL.** Um passo do ODL da referência deve levar
  centenas de us no nRF52840. A resolução de 30,5 us da Nordic dá alguns
  por cento de erro nas redes pequenas do DSE. Diferente do RF, o ODL não
  repete o passo dentro da medida, porque repetir treinaria mais vezes com a
  mesma amostra.
- **Hiperparâmetros de referência.** O PDF não fixa os do RF nem os do ODL.
  As escolhas estão nos cabeçalhos dos TOMLs.
- **Nova dependência: `scikit-learn`**, no `pyproject.toml`, no `uv.lock` e no
  `requirements.txt`.
