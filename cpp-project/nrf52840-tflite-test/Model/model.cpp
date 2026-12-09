#include "model.h"

#include <cstdint>

#include "model_data.h"
#include "quantization.h"
#include "serial_io.h"

namespace {
alignas(16) uint8_t tensor_arena[TENSOR_ARENA_SIZE];
}

MyModel::MyModel()
    : model(tflite::GetModel(model_data)),
      resolver(),
      interpreter(model, resolver, tensor_arena, TENSOR_ARENA_SIZE),
      ready(false)
{
    if (model == nullptr || model->version() != TFLITE_SCHEMA_VERSION) {
        return;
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

    ready = interpreter.AllocateTensors() == kTfLiteOk;
}

bool MyModel::read_input()
{
    if (!ready) {
        // A entrada é consumida mesmo assim. Antes, read_input() voltava sem ler
        // e o host, com controle de fluxo por hardware (hw-flow-control no
        // overlay, rtscts no pyserial), ficava preso para sempre no envio: a
        // barra do deploy parava em 100% e o DSE não andava (KWS, 12/2026).
        serial_discard(static_cast<std::size_t>(model_input_elements()) * sizeof(float));
        return false;
    }
    TfLiteTensor *input_tensor = interpreter.input_tensor(0);
    if (input_tensor == nullptr) {
        return false;
    }
    // Tensor int8: bytes == elementos; o host manda um float32 por elemento.
    serial_read_quantized(
        input_tensor->data.int8,
        static_cast<int>(input_tensor->bytes),
        input_tensor->params.scale,
        input_tensor->params.zero_point);
    return true;
}

bool MyModel::invoke()
{
    return ready && interpreter.Invoke() == kTfLiteOk;
}

void MyModel::get_output(ModelOutput &output)
{
    TfLiteTensor *output_tensor = ready ? interpreter.output_tensor(0) : nullptr;
    if (output_tensor == nullptr) {
        return;
    }
    int8_to_float32(
        output_tensor->data.int8,
        output.data,
        output.size,
        output_tensor->params.scale,
        output_tensor->params.zero_point);
}

int MyModel::get_output_size()
{
    if (!ready) {
        return 0;
    }
    TfLiteTensor *tensor = interpreter.output_tensor(0);
    return tensor == nullptr ? 0 : tensor->bytes;
}

int MyModel::get_arena_used_bytes()
{
    return interpreter.arena_used_bytes();
}

int MyModel::model_input_elements() const
{
    if (model == nullptr || model->subgraphs() == nullptr || model->subgraphs()->size() == 0) {
        return 0;
    }
    const tflite::SubGraph *subgraph = model->subgraphs()->Get(0);
    if (subgraph->inputs() == nullptr || subgraph->inputs()->size() == 0 || subgraph->tensors() == nullptr) {
        return 0;
    }
    const tflite::Tensor *tensor = subgraph->tensors()->Get(subgraph->inputs()->Get(0));
    if (tensor == nullptr || tensor->shape() == nullptr) {
        return 0;
    }
    int elements = 1;
    for (const int32_t dim : *tensor->shape()) {
        elements *= dim;
    }
    return elements;
}
