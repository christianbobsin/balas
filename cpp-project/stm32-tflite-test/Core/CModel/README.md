# CModel

Modelos C dos builders `ce_` (`ce_random_forest`, `ce_odl_mlp`), gerados por
`python_scripts/dse/c_models.py` a cada iteração do DSE: `model.h`,
`model.cpp` e `c_model_data.h`. Não são versionados (ver `.gitignore`).

O `compile.sh` compila esta pasta no lugar do TFLM quando
`BALAS_MODEL_KIND=c` (o `run_continuous_experiment.py` define a variável
sozinho para esses builders). Na Nordic entra também o `c_model.conf`
(FPU ligada, sem TFLM); na STM32 o backend vira `c`.

Para gerar um à mão (referência do Random Forest, por exemplo), ver
`docs/045_suite_estendida_ce.md`.
