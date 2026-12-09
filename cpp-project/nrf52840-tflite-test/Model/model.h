#pragma once

#include "output.h"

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
    bool ready;

public:
    MyModel();
    // Inferência em três etapas para cronometrar só invoke(), como na tese e no
    // MLPerf Tiny: a quantização da entrada e da saída fica fora da medida.
    // read_input() lê a entrada float32 da serial e quantiza direto no tensor.
    bool read_input();
    // false quando AllocateTensors() falhou (arena pequena, op ausente etc.).
    bool is_ready() const { return ready; }
    bool invoke();
    void get_output(ModelOutput &output);
    int get_output_size();
    int get_arena_used_bytes();

private:
    // Elementos da entrada lidos direto do flatbuffer: funciona mesmo quando
    // AllocateTensors() falhou e o tensor de entrada não existe.
    int model_input_elements() const;
};
