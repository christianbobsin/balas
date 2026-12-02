#pragma once

#include "output.h"

#if defined(BALAS_STM32_USE_STEDGEAI)

#include "ai_platform.h"

class MyModel {
private:
    ai_handle network;
    ai_buffer *input_buffer;
    ai_buffer *output_buffer;

public:
    MyModel();
    // Inferência em três etapas para cronometrar só invoke(), como na tese e no
    // MLPerf Tiny: a quantização da entrada e da saída fica fora da medida.
    // read_input() lê a entrada float32 da serial e quantiza direto no tensor.
    void read_input();
    void invoke();
    void get_output(ModelOutput &output);
    void print_outputs(ModelOutput &output);
    int get_input_size();
    int get_output_size();
    int get_arena_used_bytes();
};

#else

#include "tensorflow/lite/micro/kernels/micro_ops.h"
#include "tensorflow/lite/micro/micro_interpreter.h"
#include "tensorflow/lite/micro/micro_mutable_op_resolver.h"
#include "tensorflow/lite/schema/schema_generated.h"

#define TENSOR_ARENA_SIZE 81920
#define N_OPS 9

class MyModel {
private:
    const tflite::Model *model;
    tflite::MicroMutableOpResolver<N_OPS> resolver;
    tflite::MicroInterpreter interpreter;

public:
    MyModel();
    // Inferência em três etapas para cronometrar só invoke(), como na tese e no
    // MLPerf Tiny: a quantização da entrada e da saída fica fora da medida.
    // read_input() lê a entrada float32 da serial e quantiza direto no tensor.
    void read_input();
    void invoke();
    void get_output(ModelOutput &output);
    void print_outputs(ModelOutput &output);
    int get_input_size();
    int get_output_size();
    int get_arena_used_bytes();
};

#endif
