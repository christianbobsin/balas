cmake_minimum_required(VERSION 3.20.0)

# Sonda de arena do TFLM da Nordic (mesmo módulo tflite-micro e mesmo CMSIS-NN do
# firmware nrf52840-tflite-test), para rodar no QEMU (mps2/an386, Cortex-M4).
# Ver python_scripts/nordic_arena_probe.py.
find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(nordic_arena_probe LANGUAGES C CXX)

target_sources(app PRIVATE src/main.cpp)
target_include_directories(app PRIVATE src ${PROBE_MODELS_DIR})
target_compile_definitions(app PRIVATE PROBE_MAX_ARENA=${PROBE_MAX_ARENA} PROBE_WORKER_STACK=16384)
target_compile_features(app PRIVATE cxx_std_17)
target_compile_options(app PRIVATE
    $<$<COMPILE_LANGUAGE:CXX>:-fno-exceptions>
    $<$<COMPILE_LANGUAGE:CXX>:-fno-rtti>
)
