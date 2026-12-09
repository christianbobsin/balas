cmake_minimum_required(VERSION 3.20.0)

find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(nrf52840_tflite_test LANGUAGES C CXX)

option(BALAS_NORDIC_ENABLE_MODEL "Build the BALAS TFLM profiling firmware" OFF)

target_include_directories(app PRIVATE
    include
)

target_sources(app PRIVATE
    src/serial_io.cpp
    src/timer.cpp
)

if(BALAS_NORDIC_ENABLE_MODEL)
    target_sources(app PRIVATE
        src/main_model.cpp
        Model/model.cpp
        Model/quantization.cpp
    )
    target_include_directories(app PRIVATE Model)
    target_compile_definitions(app PRIVATE BALAS_NORDIC_ENABLE_MODEL=1)
    # Fontes que os kernels CMSIS-NN de LSTM e BATCH_MATMUL do TFLM chamam e
    # que os módulos do NCS v3.4.0 não compilam: o do CMSIS-NN só pega
    # LSTMFunctions/*_s16.c e FullyConnectedFunctions/*_s8.c (fica de fora o
    # arm_vector_sum_s8_s64.c), e o do tflite-micro deixa de fora o
    # batch_matmul_common.cc. Sem eles, modelos com LSTM (pvf01, ce_lstm) não
    # linkam. Os mesmos três estão na nordic-arena-probe, que mede esses
    # modelos no QEMU.
    target_sources(app PRIVATE
        ${ZEPHYR_CMSIS_NN_MODULE_DIR}/Source/LSTMFunctions/arm_lstm_unidirectional_s8.c
        ${ZEPHYR_CMSIS_NN_MODULE_DIR}/Source/FullyConnectedFunctions/arm_vector_sum_s8_s64.c
        ${ZEPHYR_TFLITE_MICRO_MODULE_DIR}/tensorflow/lite/micro/kernels/batch_matmul_common.cc
    )
else()
    target_sources(app PRIVATE src/main_bringup.cpp)
endif()

target_compile_features(app PRIVATE cxx_std_17)
target_compile_options(app PRIVATE
    $<$<COMPILE_LANGUAGE:CXX>:-fno-exceptions>
    $<$<COMPILE_LANGUAGE:CXX>:-fno-rtti>
)
