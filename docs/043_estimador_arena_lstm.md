# 043 — Estimador de arena: termo para LSTM

Data: 07/12/2026. Branch: `camii`.

## Problema

O pvf01 (LSTM 32 + Dense 4, entrada 96 x 4) travava na FRDM-MCXN947 com a
arena estimada pelo balas (5.168 B): a gravação funcionava, mas a placa não
respondia na serial. Com a arena dobrada à mão (10.336 B) rodava normalmente,
~22,25 ms por inferência, 10 amostras entre 22.252 e 22.255 µs (04/12/2026).

O estimador (`python_scripts/dse/tflite_inspect.py` + `tflm_arena_from_parts`
em `python_scripts/dse/builders/_graph.py`) só via os tensores de ativação do
grafo. A LSTM do TFLM usa memória que não aparece como tensor de ativação.

## O que a LSTM usa na arena

O kernel compilado na `libtensorflow-microlite.a` da NXP é o do CMSIS-NN
(`tensorflow/lite/micro/kernels/cmsis_nn/unidirectional_sequence_lstm.cc`,
que chama `arm_lstm_unidirectional_s8`). Para int8 com estado int16, por LSTM,
com B = batch e S = tamanho do estado oculto:

| Item | Tamanho | Origem |
|---|---|---|
| `OpData` persistente (`OpDataLSTM` + `cmsis_nn_lstm_params`) | 912 B | `sizeof()` no Cortex-M33, compilando os headers de `cpp-project/tflite-test/tensorflow` com `arm-none-eabi-g++` (688 + 220 B, + alinhamento) |
| 8 vetores de "kernel sum" (bias efetivo), int32 | 8 x 4·S | `CMSIS_NN_PortOpData`: entrada e recorrente de cada um dos 4 gates |
| Scratch: 3 buffers int16 | 3 x 2·B·S | `RequestScratchBufferInArena` (temp1, temp2, cell_state) |
| Estado oculto (int8) e estado da célula (int16) | B·S + 2·B·S | Tensores variáveis: o TFLM os aloca na arena; o `inspect_tflite` os tratava como constantes |

Cada alocação é arredondada para 16 B, como faz o TFLM. A conta está em
`lstm_arena_bytes(batch, state)` (`_graph.py`) e entra em
`tflm_arena_from_parts` pelo novo argumento `lstm_extra` (0 sem LSTM). O
`inspect_tflite` devolve a soma no campo `lstm_extra_bytes`.

O tamanho da sequência (T) e o número de entradas (I) não mudam esse termo: a
saída da LSTM, de B x T x S, já é um tensor do grafo e já era contada.

## Efeito

| Modelo | Antes | Depois |
|---|---|---|
| pvf01 (S = 32) | 5.168 B | 7.392 B (+2.224 B) |
| AD, KWS, IC, VWW, har01, ecg01, vib01, od01 | — | sem mudança (conferido valor a valor) |

O termo é conservador: o scratch da LSTM é somado por cima, embora o planner
do TFLM possa sobrepô-lo a ativações que não estão vivas.

O teste `test_11_arena_estimate` (`python_scripts/tests/test_new_workloads.py`)
fixa esses valores.

## Validação e limitações

- **Validado na FRDM-MCXN947 (07/12/2026):** o pvf01 com os 7.392 B estimados
  rodou pelo fluxo normal (`run_continuous_experiment.py --target nxp`), com 10
  amostras entre 22.177 e 22.180 µs (média de 22.178,5 µs). Isso confirma que a
  estimativa basta, mas não mede a sobra. Para saber a arena exata, o jeito
  mais direto é reativar no firmware o envio de `get_arena_used_bytes()`,
  comentado em `MCXN947_Project.cpp`.
- Os 912 B do `OpData` valem para a versão dos headers do TFLM da NXP. Outra
  versão da biblioteca pode mudar esse número.
- STM32 e Nordic: o termo foi deduzido do kernel CMSIS-NN. Se essas placas
  usarem o kernel de referência do TFLM (sem os "kernel sums", com 4 buffers de
  scratch), o termo superestima a arena em cerca de 1 KB, o que é seguro.
- Só cobre `UNIDIRECTIONAL_SEQUENCE_LSTM` int8 com estado int16, que é o que o
  conversor gera para os builders do balas. LSTM float ou int16 não é tratada.
