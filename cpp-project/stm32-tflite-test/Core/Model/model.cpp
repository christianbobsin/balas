#include "model.h"

#include <cstdint>

#include "main.h"
#include "model_data.h"
#include "quantization.h"
#include "serial_io.h"

extern "C" {
void balas_tflm_conv_diag_reset(void);
void balas_tflm_conv_diag_read(uint32_t *out, int out_count);
}

#if defined(__GNUC__)
#define BALAS_ALIGNED(bytes) __attribute__((aligned(bytes)))
#else
#define BALAS_ALIGNED(bytes)
#endif

static uint8_t tensor_arena[TENSOR_ARENA_SIZE] BALAS_ALIGNED(16);

MyModel::MyModel()
    : model(tflite::GetModel(model_data)),
      resolver(),
      interpreter(model, resolver, tensor_arena, TENSOR_ARENA_SIZE)
{
    if (model == nullptr) {
        while (1) {
        }
    }

    if (model->version() != TFLITE_SCHEMA_VERSION) {
        while (1) {
        }
    }

// BALAS_GENERATED_RESOLVER_OPS_BEGIN
	resolver.AddConv2D();
	resolver.AddAdd();
	resolver.AddAveragePool2D();
	resolver.AddShape();
	resolver.AddStridedSlice();
	resolver.AddPack();
	resolver.AddReshape();
	resolver.AddFullyConnected();
	resolver.AddSoftmax();
// BALAS_GENERATED_RESOLVER_OPS_END

    if (interpreter.AllocateTensors() != kTfLiteOk) {
        while (1) {
        }
    }
}

void MyModel::read_input()
{
    TfLiteTensor *in_t = interpreter.input_tensor(0);
    // Tensor int8: bytes == elementos; o host manda um float32 por elemento.
    serial_read_quantized(in_t->data.int8, static_cast<int>(in_t->bytes), in_t->params.scale, in_t->params.zero_point);
}

void MyModel::invoke()
{
#if defined(BALAS_STM32_MODEL_BOOT_MARKER)
    uint8_t quantize_marker = 'Q';
    serial_write(&quantize_marker, 1U);
    uint8_t invoke_marker = 'G';
    serial_write(&invoke_marker, 1U);
    balas_tflm_conv_diag_reset();
#endif
    if (interpreter.Invoke() != kTfLiteOk) {
        int32_t error_sentinel = -1;
        serial_write(reinterpret_cast<uint8_t *>(&error_sentinel), sizeof(error_sentinel));
        HAL_Delay(10);
        NVIC_SystemReset();
    }

#if defined(BALAS_STM32_MODEL_BOOT_MARKER)
    uint32_t conv_diag[19];
    balas_tflm_conv_diag_read(conv_diag, 19);
    uint8_t conv_marker = 'C';
    serial_write(&conv_marker, 1U);
    serial_write(reinterpret_cast<uint8_t *>(conv_diag), sizeof(conv_diag));

    uint8_t done_marker = 'D';
    serial_write(&done_marker, 1U);
#endif
}

void MyModel::get_output(ModelOutput &output)
{
    TfLiteTensor *out_t = interpreter.output_tensor(0);
    int8_to_float32(out_t->data.int8, output.data, output.size, out_t->params.scale, out_t->params.zero_point);
}

void MyModel::print_outputs(ModelOutput &output)
{
    (void)output;
}

int MyModel::get_input_size()
{
    return interpreter.input(0)->bytes * static_cast<int>(sizeof(float));
}

int MyModel::get_output_size()
{
    return interpreter.output(0)->bytes;
}

int MyModel::get_arena_used_bytes()
{
    return interpreter.arena_used_bytes();
}
