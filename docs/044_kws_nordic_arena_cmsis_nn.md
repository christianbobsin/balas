# 044 — KWS travando na Nordic: arena sem o rascunho do CMSIS-NN

Data: 2026-12-09. Branch: `kws-fix`.

## Sintoma

No DSE do `configs/kws.toml` na nRF52840-DK, a partir do 2º, 3º ou 4º modelo, o
deploy chegava a `[5/5] 100% Programmed` e o loop não andava mais. Em 02/12 o
modelo que travou foi o #4 (`--iteration-index 3`, hash `232c4adc7dcf80f0`:
hard_swish, 3 blocos DS de 48 canais, depthwise 5x5). O `west` e o `nrfutil` já
tinham saído; o processo preso era o `run_continuous_experiment.py`.

## Causa

Foram dois defeitos juntos.

1. **A arena gravada no firmware era pequena demais para o TFLM com CMSIS-NN.**
   - A arena vem do `stm32tflm` (`python_scripts/arena_estimator/estimator.py`).
     Ele mede a arena com kernels que não pedem rascunho.
   - O firmware da Nordic compila o TFLM com `CONFIG_TENSORFLOW_LITE_MICRO_CMSIS_NN_KERNELS=y`.
     No Cortex-M4 (DSP), o depthwise do CMSIS-NN que não é 3x3 pede um rascunho
     de `canais x kh x kw x 2` B na arena (`RequestScratchBufferInArena`).
   - O KWS sorteia `ds_kernel_size` em {3, 5, 7}. Todo modelo com kernel 5 ou 7
     e canais suficientes ficava sem espaço, e o `AllocateTensors()` falhava.
2. **Com o modelo sem carregar, o firmware não lia a entrada, e o host esperava sem prazo.**
   - `MyModel::read_input()` voltava `false` sem consumir a entrada.
   - O `main` mandava `-1` em laço, sem ler a serial.
   - A UART da Nordic usa controle de fluxo por hardware (`hw-flow-control` no
     overlay, `rtscts=True` no pyserial). Como a placa não lia, o CTS ficava baixo.
   - O `ser.flush()` do host (`tcdrain`, sem timeout) esperava para sempre.
     O timeout de 60 s só vale para a leitura, que nunca chegava a acontecer.

## Medida (sem a placa)

Ferramentas novas:

- **`cpp-project/nordic-arena-probe/`**: um app Zephyr com o MESMO módulo
  tflite-micro (`fcc760af`) e o MESMO CMSIS-NN do NCS v3.4.0. Roda no QEMU
  (`mps2/an386`, Cortex-M4) e mede, para cada modelo:
  - a arena mínima, por busca binária no `AllocateTensors()`;
  - o `Invoke()` nessa arena;
  - a pilha usada pela `main`.
- **`python_scripts/nordic_arena_probe.py`**: gera o firmware da sonda com vários
  `.tflite`, compila com o `nrfutil sdk-manager` e roda no QEMU.

Resultados:

- **60 primeiros modelos do kws.toml** (dados em `testdata/nordic_arena_probe/kws_iter0_59.json`):
  - com a arena antiga (só o `stm32tflm`), **27 de 60 não alocam**. O #4 pede
    31.196 B e o firmware tinha 30.208 B. A maior falta é de 16.004 B (it040).
  - com a arena nova (`stm32tflm` + maior rascunho do CMSIS-NN, alinhado a
    16 B), **60 de 60 alocam**. A menor folga é de +1.156 B.
  - `Invoke()` = 0 em todos.
  - A pilha da `main` chega a no máximo 1.480 B dos 8.192 B: pilha, heap e
    operadores ausentes foram descartados como causa.
- **CIFAR-10, VWW e AD** (20 iterações cada): nenhuma falha nem com a arena antiga
  (folga mínima de 1.844 B, 5.428 B e 764 B). O AD não tem depthwise, então a
  fórmula nova não muda nada nele. Os 4 modelos do CIFAR que pedem mais de
  240 KB não cabem na Nordic de qualquer jeito (viram `does_not_fit`).
- **Firmware real no QEMU**: o `main_model.cpp` da Nordic, compilado pelo
  próprio `compile.sh` com `NORDIC_BOARD=mps2/an386`, falando o protocolo pelo
  `send_array_and_get_int`:
  - **antes**: firmware original + arena de 30.208 B → `-1` na hora, sem ler a
    entrada, e mais de 4 KB de `-1` sobrando na serial (na placa, com CTS, isso
    é o travamento);
  - **firmware corrigido + arena de 30.208 B** → um `-2` por amostra, protocolo sincronizado;
  - **firmware corrigido + arena nova de 32.608 B** → tempos positivos.
- O build para a `nrf52840dk` reproduz byte a byte o log da placa de 02/12
  (FLASH 152.316 B, RAM 68.236 B), então o firmware medido é o mesmo que travou.

## Correções

| Onde | O quê |
|---|---|
| `arena_estimator/estimator.py` | `Ram:` do `stm32tflm` + `cmsis_nn_scratch_bytes()`: o maior entre o maior rascunho do CMSIS-NN e o quanto o planner cresce com os rascunhos dentro do plano (ver "Fragmentação do planner" abaixo), alinhado a 16 B. Vale para todas as placas, porque todas usam CMSIS-NN. A estimativa por liveness (sem `stm32tflm`) já somava esse rascunho; só o caminho do `stm32tflm` não somava. |
| `nrf52840-tflite-test/Model/model.cpp` | Sem `AllocateTensors()`, `read_input()` consome a entrada inteira (tamanho lido do flatbuffer) com `serial_discard()`. |
| `nrf52840-tflite-test/src/main_model.cpp` | Responde `-2` quando o modelo não carregou e `-1` quando o `Invoke()` falha. |
| `profiler/profiler.py` | `write_with_deadline()` no lugar de `write()` + `flush()`: escreve direto no descritor com `select` e vira `TimeoutError` depois de `BALAS_SERIAL_TIMEOUT_SEC` **sem progresso**. Um envio longo que está andando não falha (110 KB do VWW levam ~10 s). O `write_timeout` do pyserial não foi usado porque vale para a chamada inteira e, ao estourar, não diz quantos bytes saíram. |
| `run_continuous_experiment.py` | `-2` vira `runtime_failure:` (determinístico, o `run_all` não repete). Watchdog (`SIGALRM`) na fase serial de cada modelo: `BALAS_MODEL_SERIAL_TIMEOUT_SEC`, padrão `BALAS_SERIAL_TIMEOUT_SEC` x (amostras + 1). |

## Fragmentação do planner (achado da varredura de memória)

A `python_scripts/memory_sweep.py` (doc 046) mediu na sonda os 10 mil
primeiros sorteios do `kws.toml`. Com a primeira versão da correção
(`stm32tflm` + maior rascunho), 5 modelos em ~1.500 ainda não passavam do
`AllocateTensors()` na Nordic: faltavam de 84 a 1.636 B. Os cinco têm
`LEAKY_RELU` (ativação fora do conv) e depthwise 5x5 de 128 canais
(rascunho de 6.400 B).

**Causa.** O `GreedyMemoryPlanner` do TFLM não põe os rascunhos "por cima" das
ativações. Cada `RequestScratchBufferInArena` vira um buffer do plano, vivo só
no próprio op. O planner ordena tudo por tamanho e encaixa no primeiro buraco.
Com os rascunhos no meio, a ordem muda e a fragmentação pode custar mais que o
maior rascunho. Na réplica do planner (`_graph.greedy_memory_plan`, conferida
contra o `print_allocations` do TFLM), o plano com os rascunhos passa de
"plano sem rascunho + maior rascunho" em +1.568, +3.584 e +3.328 B nos três
primeiros casos.

**Correção.**
- O `inspect_tflite` guarda cada pedido de rascunho, com tamanho e op, e
  planeja os rascunhos junto com os tensores (`planned_with_scratch_bytes`).
- O `cmsis_nn_scratch_bytes()` passa a devolver o maior entre o maior rascunho
  e esse crescimento do plano. O fallback por liveness faz o mesmo.
- Validação em 204 modelos medidos (os 200 do probe e mais os 5 casos): 0
  falhas e folga mínima de 1.028 B. Os 5 casos ficaram com sobra de 1.476 a
  2.028 B.
- A varredura de 10 mil com a correção está em
  `artifacts/memory_sweep/keyword_spotting/summary.md`. A anterior, com o
  estimador desta primeira versão, está em `.../keyword_spotting_estimador_doc044/`.

## Testes

`python -m unittest python_scripts.tests.test_kws_nordic_fix -v` (15 testes):

- a fórmula nova cobre a arena mínima real dos 60 modelos, e a antiga ainda
  detecta os 27 que falhavam;
- o estimador soma o rascunho ao `Ram:` do `stm32tflm` (com um `stm32tflm` falso);
- num pty que ninguém lê, a escrita do host vira `TimeoutError` em menos de 5 s;
  quando alguém lê, o envio completa, mesmo devagar e levando mais que o prazo;
- o watchdog interrompe uma chamada presa e restaura o handler anterior;
- `-2` → `runtime_failure` (não crítico para o `run_all`); `-1` → `serial_failure`.

## Como reproduzir a sonda

```sh
# modelos: qualquer pasta com .tflite (ex.: gerados do kws.toml)
NRFUTIL_BIN=$PWD/external/nordic/nrfutil \
python python_scripts/nordic_arena_probe.py --models pasta_com_tflites --out probe.json
```

Requer o NCS v3.4.0 com o módulo tflite-micro do README e um QEMU ARM com
`mps2-an386` (sem sudo: o xPack QEMU em `~/opt/xpack-qemu`).

## Pendências e limites

- **Validar na placa.** Rodar o `kws.toml` na nRF52840-DK pelo `run_all_benchmarks.py`. Os modelos de 1 a 60 devem rodar. Um modelo que ainda falhar em geral responde `-2` e segue; a exceção está no item sobre o `abort()` abaixo.
- **A arena aumenta em todas as placas.** O `arena_estimated` do CSV passa a incluir o rascunho, então valores antigos e novos não são comparáveis. Alguns modelos no limite podem virar `does_not_fit`.
- **Arena insuficiente nem sempre vira `-2`.** No TFLM do NCS v3.4.0, o
  `CalculateOpDataDepthwiseConv` (`depthwise_conv_common.cc`) não confere a
  alocação temporária do bias. Se a arena acaba exatamente ali, ele chama
  `DeallocateTempTfLiteTensor(nullptr)`, o `TFLITE_DCHECK` dispara `abort()`, e
  a placa trava em vez de responder `-2`. O watchdog serial do
  `run_continuous_experiment.py` evita que o loop pare, mas o modelo sai como
  `serial_failure` depois do timeout, e não como `runtime_failure`. Na varredura
  de 10 mil KWS, a busca binária da sonda caiu nessa janela em 4 modelos (it3187,
  it5097, it5982, it7715; depthwise de 80 a 112 canais). A busca testa só uns 18
  tamanhos por modelo, então outros modelos podem ter a mesma janela. Com a
  arena do pipeline (≥ a mínima, folga ≥ 948 B nos 9.973 medidos) todos rodam;
  o problema só aparece com arena menor que a mínima. A sonda agora roda cada
  tentativa numa thread e sobrevive ao `abort()` (campo `aborts`).
- **STM32 e NXP não ganharam o dreno.** O firmware delas não tem controle de fluxo, então uma falha de `AllocateTensors()` termina em timeout de 60 s (`serial_failure`) e não em travamento.
- **LSTM e BATCH_MATMUL na Nordic (NCS v3.4.0 + tflite-micro `fcc760af`).** Os
  fontes existem, mas os módulos não os compilam: o CMake do CMSIS-NN só pega
  `LSTMFunctions/*_s16.c` e `FullyConnectedFunctions/*_s8.c` (ficam de fora
  `arm_lstm_unidirectional_s8.c` e `arm_vector_sum_s8_s64.c`), e o do tflite-micro
  deixa de fora o `batch_matmul_common.cc`. O pvf01/ce_lstm e o ecg01 davam
  `compile.sh: build_error`. O `CMakeLists.txt` do `nrf52840-tflite-test` agora
  compila os três; o firmware linka com o pvf01 de referência, o ecg01 de
  referência e um ce_lstm, e o KWS continua compilando. Na sonda (QEMU), os
  três rodam o `Invoke()` na arena mínima e cabem na arena do pipeline
  (ecg01: mínima 13.780 B, pipeline 14.592 B; pvf01: 6.728 B e 7.392 B). Falta
  rodar na placa. Se uma versão futura do NCS passar a compilar esses fontes,
  o link acusa símbolo duplicado e as linhas saem do `CMakeLists.txt`.
- **Com arena insuficiente, a LSTM também derruba a CPU.** Depois de uma
  alocação que falha no Prepare da LSTM, os buffers temporários ficam alocados,
  e o `GreedyMemoryPlanner` (ou o `TfLiteEvalTensorByteLength`) lê ponteiros
  inválidos: bus fault, a placa trava. Como no `abort()` do depthwise, só com
  arena menor que a mínima. A sonda conta essas tentativas em `faults`.
