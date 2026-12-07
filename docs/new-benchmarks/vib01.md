# vib01: Anomalia em Vibração com Autoencoder 

**Projeto:** B.A.L.A.S  
**Data:** Dezembro de 2026  
**Builder:** `python_scripts/dse/builders/anomaly_detection.py` (o mesmo do AD)  
**Espaço de busca:** `configs/vib.toml`  
**Referência:** `configs/new_workloads/vib01_reference.toml`  
**Commit:** `299288e`

---

## Índice
1. [O Modelo](#1-o-modelo)
2. [Ponto de Partida](#2-ponto-de-partida)
3. [O Que Foi Feito](#3-o-que-foi-feito)
4. [Espaço de Busca](#4-espaço-de-busca)
5. [Pareamento com o AD](#5-pareamento-com-o-ad)
6. [Integração com o Experimento CPU x NPU](#6-integração-com-o-experimento-cpu-x-npu)
7. [Testes](#7-testes)
8. [Resultados na Placa](#8-resultados-na-placa)
9. [Pendências](#9-pendências)
10. [Como Rodar](#10-como-rodar)

---

## 1. O Modelo

Detecção de anomalia em rolamentos.

- **Datasets:** CWRU ou IMS Bearing (públicos).
- **Estudos de origem:** S12, S39, S89, S117 e S192, de cinco famílias
  diferentes (clustering, autoencoder com aprendizado online, Isolation
  Forest, CNN, MLP/KMeans). Quatro dos cinco usam dados próprios.
- **Modelo de referência:** em aberto, porque a literatura não converge. A
  proposta usa o **autoencoder denso do AD do MLPerf Tiny**, "para comparar
  áudio e vibração com o mesmo modelo".

**Spec balas (referência):**

```
Entrada 512 (espectro de magnitude de uma FFT de 1.024 amostras)
4 x Dense 128 -> Dense 8 -> 4 x Dense 128 -> Dense 512 (saída linear)
```

232.968 parâmetros, 231.424 MACs. É a topologia do AD (entrada 640) com
entrada e saída de 512.

---

## 2. Ponto de Partida

A fase 1 (branch `camii`, commit `9238e5a`) já mapeava o benchmark
`vibration_anomaly` para o builder do AD em `BUILDER_MAP`
(`python_scripts/dse/builders/__init__.py`), e o
`vib01_reference.toml` gerava a referência com as chaves do AD
(`hidden_units`, `bottleneck_units`, `num_hidden_layers`).

Diferente do har01 e do ecg01, o builder do AD já estava no formato de
espaço de busca: GraphSpec, `estimate_cost`, `canonicalize`, profundidade
separada do encoder e do decoder, largura por camada, gargalo e ativação, e
aceita qualquer tamanho de entrada. **O builder não precisou mudar.**

---

## 3. O Que Foi Feito

- `configs/vib.toml`: cópia do grid do `configs/ad.toml` com
  `benchmark = "vibration_anomaly"`, entrada e saída de 512 e saídas
  `dse_vib.csv` / `dse_vib_map.json`.
- `configs/ad.toml`: um comentário avisando que o grid deve mudar junto com
  o do `vib.toml`, para manter o pareamento (seção 5).
- Integração com o `cpu_vs_npu` e testes (seções 6 e 7).

---

## 4. Espaço de Busca

O mesmo grid do AD:

```toml
enc_layers = [1, 2, 3, 4]
dec_layers = [1, 2, 3, 4]
enc_units_1 = [64, 128, 256, 512]   # ... até enc_units_4
dec_units_1 = [64, 128, 256, 512]   # ... até dec_units_4
bottleneck_units = [4, 8, 12, 16, 24, 32]
activation = ["relu", "relu6", "leaky_relu", "hard_swish", "sigmoid", "tanh"]
leaky_slope = [0.1, 0.3]

[hyperparameters.constraints]
params_ratio = [0.3, 3.5]

[model_specs]
input_shape = [1, 512]
num_classes = 512
```

| Medida (`space_report.py`, 30.000 amostras) | AD (640) | vib01 (512) |
|---|---|---|
| Grid bruto | 75.497.472 | 75.497.472 |
| Modelos distintos | 4.855.200 | 4.855.200 |
| Na faixa de params | ~4,15 milhões | ~4,06 milhões |
| Cabe nas 3 placas | 92,6% | 100% |

**Faixa relativa ou absoluta.** A faixa de params foi mantida relativa à
referência do próprio vib01 (0,3x a 3,5x), o mesmo critério de todos os
outros modelos. Como a referência do vib01 é 12% menor que a do AD, o maior
modelo também é menor (~815 mil params), e todos cabem nas três placas (o AD
só deixa de caber por flash). A alternativa, usar a mesma faixa absoluta de
params do AD, manteria a fração de modelos que não cabem, mas reduziria o
pareamento (seção 5) de 98% para 96%.

---

## 5. Pareamento com o AD

Como o grid, o `base_seed` (72) e as restrições são iguais aos do AD, a
amostragem (`sample_config`) sorteia, para a mesma iteração, a mesma
combinação de hiperparâmetros nos dois modelos. A única diferença está nas
rejeições da restrição de params, que dependem do tamanho da entrada.

- Em 500 iterações, **492 (98%)** sorteiam o mesmo modelo (mesmo hash) no AD
  e no vib01.
- Conferido contra dados reais: as iterações 0 a 3 do vib01 têm os mesmos
  hashes das iterações 0 a 3 do `artifacts/cpu_vs_npu/ad_sincronizado.csv`,
  que já tem mais de 5.600 iterações medidas.

Na prática, o experimento fica pareado: a mesma arquitetura medida com
entrada de 640 (áudio) e de 512 (vibração). **Ao mudar o grid de um dos dois
TOMLs, é preciso mudar o do outro.** Há um teste que garante isso (seção 7).

---

## 6. Integração com o Experimento CPU x NPU

- `python_scripts/npu/cpu_vs_npu.py`: modelo `vib` com os modos `referencia`
  e `sincronizado`.
- `python_scripts/npu/run_nxp.py` e `python_scripts/npu/parallel_coords.py`:
  incluem o `vib`.
- O vib01 só usa `FULLY_CONNECTED` e as ativações, que o firmware
  `npu-tflite-test` já registra e que o AD já exercitou milhares de vezes na
  placa.
- `configs/vib.toml` fica na raiz de `configs/`: o `run_all_benchmarks.py`
  das outras placas passa a incluí-lo automaticamente.

---

## 7. Testes

Em `python_scripts/tests/test_dse_spaces.py`:

- O `vib.toml` entrou em `NEW_TOMLS` e o `vib01_reference.toml` em
  `REFERENCE_TOMLS`: o vib01 passa pelos mesmos testes dos outros modelos.
- Teste próprio (`test_vib_grid_matches_ad_and_iterations_pair`):
  - grid, restrições e `base_seed` iguais aos do `ad.toml`;
  - entrada `(1, 512)` e saída 512;
  - `vibration_anomaly` e `anomaly_detection` usam o mesmo módulo;
  - referência com 232.968 params e 231.424 MACs;
  - pelo menos 95 das primeiras 100 iterações com o mesmo modelo do AD.

---

## 8. Resultados na Placa

FRDM-MCXN947, firmware `npu-tflite-test`, comparado com a referência do AD:

| | AD (640) | vib01 (512) | vib/AD |
|---|---|---|---|
| MACs | 264.192 | 231.424 | 0,876 |
| CPU | 5,26 ms | 4,64 ms | 0,883 |
| NPU | 0,69 ms | 0,61 ms | 0,879 |
| Speedup da NPU | 7,6x | 7,6x | — |

- A latência caiu na mesma proporção dos MACs, nos dois backends.
- Conversão completa: 10 de 10 ops na NPU.
- Saída fiel ao PC (`dif_max` 4 na CPU e 1 na NPU).
- A arena estimada (15,5 KB) é bem maior que a usada (2,5 KB): a estimativa
  soma o overhead fixo do TFLM, e as ativações do autoencoder são mínimas. É
  o mesmo comportamento conservador do AD.

---

## 9. Pendências

- **Medição ponta a ponta.** Pela regra de medição da proposta da suíte estendida, a entrada do
  vib01 é o espectro de uma FFT de 1.024 amostras; a medição ponta a ponta
  incluiria essa FFT. Hoje o balas mede só a inferência (o mesmo vale para o
  AD, KWS e HAR).
- **Outras placas:** confirmar que STM32 e Nordic medem o `configs/vib.toml`.

---

## 10. Como Rodar

Referência na NXP:

```bash
.venv/bin/python python_scripts/npu/run_nxp.py referencia --modelos vib --porta /dev/ttyACM0
```

Espaço de busca, de preferência junto do AD (os dois são os mais leves):

```bash
.venv/bin/python python_scripts/npu/run_nxp.py sincronizado --modelos ad,vib --porta /dev/ttyACM0 --fatia-min 60 --tempo-total-h 84
```

Tamanho do espaço, lado a lado com o AD:

```bash
.venv/bin/python python_scripts/dse/space_report.py --config-toml configs/ad.toml configs/vib.toml
```
