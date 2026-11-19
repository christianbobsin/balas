# Coordenadas Paralelas dos Resultados CPU x NPU (HiPlot)

**Projeto:** B.A.L.A.S  
**Data:** Novembro de 2026  
**Script:** `python_scripts/npu/parallel_coords.py`

---

## Índice
1. [Para Que Serve](#1-para-que-serve)
2. [Pré-requisitos](#2-pré-requisitos)
3. [Como Rodar](#3-como-rodar)
4. [O Que Entra no Gráfico](#4-o-que-entra-no-gráfico)
5. [Como Ler e Interagir](#5-como-ler-e-interagir)
6. [Comportamentos do HiPlot que Valem Saber](#6-comportamentos-do-hiplot-que-valem-saber)
7. [Cuidados com os Dados Atuais](#7-cuidados-com-os-dados-atuais)
8. [Como Alterar o Script](#8-como-alterar-o-script)

---

## 1. Para Que Serve

Cada variante do DSE CPU x NPU é um ponto com vários hiperparâmetros (3 a 7,
conforme o modelo) e várias métricas medidas. Um gráfico 2D ou 3D não mostra
tudo isso junto. Num gráfico de **coordenadas paralelas**, cada eixo vertical
é uma coluna e cada variante é uma linha que cruza todos os eixos. Assim dá
para ver, por exemplo, quais combinações de hiperparâmetros levam a speedup
baixo.

O script lê os CSVs gerados por `python_scripts/npu/cpu_vs_npu.py` e gera um
HTML interativo (HiPlot) por modelo.

---

## 2. Pré-requisitos

- **Rodar dentro do distrobox `balas`.** O `.venv` do projeto só funciona lá
  dentro; no host o Python não encontra os pacotes.
- **HiPlot não é dependência do projeto.** O `uv` baixa o HiPlot só para a
  execução (`--with hiplot`), sem alterar o `pyproject.toml` nem o `uv.lock`.
- Os CSVs de resultado precisam existir em `artifacts/cpu_vs_npu/`:
  `<modelo>_<modo>.csv` (ex.: `kws_dse_novo.csv`) e, para marcar a
  referência, `<modelo>_referencia.csv`.

---

## 3. Como Rodar

Da raiz do repositório, dentro do distrobox:

```bash
uv run --no-project --with hiplot python python_scripts/npu/parallel_coords.py
```

Saída: um HTML por modelo em `artifacts/cpu_vs_npu/graficos/`, por exemplo
`kws_dse_novo_parallel.html`. Os arquivos são autossuficientes: abrem direto
no navegador, sem servidor. A pasta `artifacts/cpu_vs_npu/` está no
`.gitignore`, então os gráficos não vão para o git.

### Opções

| Opção | Padrão | O que faz |
|---|---|---|
| `--modelos` | `kws,vww,ic,ad` | Quais modelos gerar, separados por vírgula |
| `--modo` | `dse_novo` | Sufixo do CSV lido (`<modelo>_<modo>.csv`), ex.: `dse`, `referencia` |
| `--saida` | `artifacts/cpu_vs_npu/graficos` | Pasta onde os HTMLs são gravados |

Exemplo, só KWS e VWW:

```bash
uv run --no-project --with hiplot python python_scripts/npu/parallel_coords.py --modelos kws,vww
```

Para cada modelo, o script imprime quantas variantes entraram, a ordem dos
eixos e se a variante de referência do MLPerf Tiny está no grid.

---

## 4. O Que Entra no Gráfico

### Linhas

Só as variantes medidas com sucesso **nos dois backends**
(`cpu_status == "ok"` e `npu_status == "ok"`). Linhas com `falha`,
`nao_cabe_flash` etc. ficam de fora, porque sem as duas medições não existe
speedup.

### Eixos (da esquerda para a direita)

| Eixo | Origem | Escala |
|---|---|---|
| `speedup` | `speedup_cpu_sobre_npu` (tempo CPU / tempo NPU) | linear |
| hiperparâmetros do grid | coluna `hiperparametros` do CSV (JSON), um eixo por chave, em ordem alfabética | linear |
| `pad_na_cpu` | 1 se sobrou um `PAD` na CPU depois da conversão para a NPU | linear |
| `macs` | `macs` | log |
| `cpu_us` | `cpu_media_us` (média do `Invoke()` na CPU) | log |
| `npu_us` | `npu_media_us` (média do `Invoke()` com NPU) | log |
| `cpu_arena_B` | `cpu_arena_usada` (arena usada na placa, CPU) | linear |
| `npu_arena_B` | `npu_arena_usada` (arena usada na placa, NPU) | linear |
| `tflite_B` | `tflite_bytes` (tamanho do modelo original) | log |

Todas as chaves do grid viram eixo, inclusive as constantes (ex.:
`first_kernel_col` do KWS) e as que sempre têm o mesmo valor que outra (ex.:
`kernel_1/2/3` do IC, presas pela restrição do grid). Assim, os gráficos de
grids futuros, que podem variar essas chaves, ficam comparáveis aos atuais.

### Colunas que só aparecem na tabela

- `referencia`: 1 na variante igual à referência do MLPerf Tiny. A comparação
  é feita pelos valores do grid, não pelo `hash_id`, porque o hash da
  referência do IC inclui chaves que o grid novo não tem.
- `variante`: nome completo da variante, igual ao do CSV.

### Cor

As linhas são coloridas por `speedup`.

---

## 5. Como Ler e Interagir

- **Selecionar um intervalo (brush):** arrastar na vertical sobre um eixo.
  Dá para selecionar em vários eixos ao mesmo tempo; fica destacada só a
  linha que passa por todas as seleções. Clicar fora da seleção limpa o eixo.
- **Reordenar eixos:** arrastar o título de um eixo para os lados. Útil para
  colocar lado a lado dois eixos que se quer comparar.
- **Mudar a cor:** clicar no título de um eixo colore as linhas por ele.
- **Tabela:** abaixo do gráfico, mostra só as linhas selecionadas, ordenadas
  por speedup decrescente. A busca da tabela filtra por texto (ex.: o nome da
  variante).
- **Keep / Exclude:** reduzem os dados à seleção atual ou removem a seleção.
  **Restore** volta aos dados completos.
- **Export:** baixa os dados selecionados em CSV.

O estado (filtros, cor, ordem dos eixos) fica na URL da página, então dá para
copiar a URL e voltar à mesma visão depois.

### Exemplos de perguntas

- *O que deixa o speedup baixo?* Selecione a parte de baixo do eixo
  `speedup` e veja onde as linhas caem nos eixos de hiperparâmetros.
- *O PAD na CPU custa caro?* No KWS, selecione `pad_na_cpu = 1` e depois
  `= 0` e compare a faixa de `speedup`.
- *Onde está a referência?* Na tabela, ordene ou busque pela coluna
  `referencia`.

---

## 6. Comportamentos do HiPlot que Valem Saber

- **Eixo constante some.** O HiPlot esconde automaticamente qualquer coluna
  com um só valor distinto. O script envia todas; quando um grid futuro
  variar a coluna, o eixo aparece sozinho. Enquanto isso, ela continua
  visível na tabela. Hoje ficam escondidos: `first_kernel_col` no KWS e
  `pad_na_cpu` em VWW, IC e AD.
- **Eixos com poucos valores viram categóricos.** Sem intervenção, o HiPlot
  ordenaria esses eixos como texto (128 abaixo de 32). O script força os
  hiperparâmetros a serem numéricos.
- **Ordem dos eixos invertida.** O HiPlot desenha a lista `order` da direita
  para a esquerda. O script já inverte a lista antes de passar.

---

## 7. Cuidados com os Dados Atuais

- **VWW está enviesado para kernel 3.** Das 60 variantes do VWW, 26 falharam
  na NPU, e quase todas têm `kernel_size = 5` (a maioria com
  `NeutronGraph failed to invoke`, algumas travando a placa). As duas
  variantes de kernel 5 que rodaram têm speedup de só ~1,8x, contra ~29x das
  de kernel 3. Como as falhas ficam fora do gráfico, o VWW de hoje representa
  basicamente kernel 3. Rodar de novo provavelmente não resolve: o problema
  parece ser o depthwise 5x5 na NPU.
- **IC com kernel_1/2/3 repetidos.** Pela restrição do grid, os três eixos
  são sempre iguais. Não é erro do gráfico.

---

## 8. Como Alterar o Script

- **Adicionar uma métrica:** acrescentar a coluna do CSV ao dicionário
  `METRICAS` (`"coluna_do_csv": "nome_do_eixo"`). Se ela varia em ordens de
  grandeza, adicionar o nome do eixo a `EIXOS_LOG`.
- **Mudar a cor inicial:** trocar `exp.colorby = "speedup"` em `gerar()`.
- **Mudar a ordem dos eixos:** editar a lista `ordem` em `gerar()`, escrita
  da esquerda para a direita (o script inverte para o HiPlot).
- **Incluir as falhas:** o filtro está em `montar_pontos()`. As falhas não
  têm speedup, então os eixos de tempo e speedup ficariam vazios nessas
  linhas.
