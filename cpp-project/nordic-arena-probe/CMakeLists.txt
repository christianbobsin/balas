cmake_minimum_required(VERSION 3.20.0)

# Sonda de arena do TFLM da Nordic (mesmo módulo tflite-micro e mesmo CMSIS-NN do
# firmware nrf52840-tflite-test), para rodar no QEMU (mps2/an386, Cortex-M4).
# Ver python_scripts/nordic_arena_probe.py.
find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(nordic_arena_probe LANGUAGES C CXX)

target_sources(app PRIVATE src/main.cpp)

# Fontes que os kernels CMSIS-NN de LSTM e BATCH_MATMUL do TFLM chamam e que os
# módulos do NCS v3.4.0 não compilam: o do CMSIS-NN só pega
# LSTMFunctions/*_s16.c e FullyConnectedFunctions/*_s8.c (fica de fora o
# arm_vector_sum_s8_s64.c), e o do tflite-micro deixa de fora o
# batch_matmul_common.cc. Sem eles o link falha (doc 044).
target_sources(app PRIVATE
    ${ZEPHYR_CMSIS_NN_MODULE_DIR}/Source/LSTMFunctions/arm_lstm_unidirectional_s8.c
    ${ZEPHYR_CMSIS_NN_MODULE_DIR}/Source/FullyConnectedFunctions/arm_vector_sum_s8_s64.c
    ${ZEPHYR_TFLITE_MICRO_MODULE_DIR}/tensorflow/lite/micro/kernels/batch_matmul_common.cc
)
target_include_directories(app PRIVATE src ${PROBE_MODELS_DIR})
target_compile_definitions(app PRIVATE PROBE_MAX_ARENA=${PROBE_MAX_ARENA} PROBE_WORKER_STACK=16384)
target_compile_features(app PRIVATE cxx_std_17)
target_compile_options(app PRIVATE
    $<$<COMPILE_LANGUAGE:CXX>:-fno-exceptions>
    $<$<COMPILE_LANGUAGE:CXX>:-fno-rtti>
)
