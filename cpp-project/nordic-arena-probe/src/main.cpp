// Sonda: para cada modelo de probe_models.h mede, no TFLM + CMSIS-NN da Nordic,
//  - used: arena_used_bytes() com uma arena grande;
//  - min: a menor arena em que AllocateTensors() passa (busca binária, 4 B);
//  - invoke: status do Invoke() com a arena mínima (0 = ok);
//  - stack: pilha máxima da main até ali (o firmware da Nordic tem 8192 B).
#include <cstring>
#include <new>

#include <zephyr/kernel.h>
#include <zephyr/sys/printk.h>

#include "probe_models.h"
#include "tensorflow/lite/micro/micro_interpreter.h"
#include "tensorflow/lite/micro/micro_log.h"
#include "tensorflow/lite/micro/micro_mutable_op_resolver.h"
#include "tensorflow/lite/schema/schema_generated.h"

namespace {
alignas(16) uint8_t arena[PROBE_MAX_ARENA];
alignas(tflite::MicroInterpreter) uint8_t interp_storage[sizeof(tflite::MicroInterpreter)];
tflite::MicroMutableOpResolver<26> resolver;

void add_ops()
{
    resolver.AddConv2D();
    resolver.AddDepthwiseConv2D();
    resolver.AddFullyConnected();
    resolver.AddAveragePool2D();
    resolver.AddMaxPool2D();
    resolver.AddSoftmax();
    resolver.AddReshape();
    resolver.AddAdd();
    resolver.AddMul();
    resolver.AddRelu();
    resolver.AddRelu6();
    resolver.AddLeakyRelu();
    resolver.AddLogistic();
    resolver.AddTanh();
    resolver.AddHardSwish();
    resolver.AddQuantize();
    resolver.AddDequantize();
    resolver.AddMean();
    resolver.AddPad();
    resolver.AddShape();
    resolver.AddStridedSlice();
    resolver.AddPack();
    resolver.AddConcatenation();
    // Sem LSTM: no NCS v3.4.0 o kernel CMSIS-NN da LSTM não linka
    // (arm_lstm_unidirectional_s8 ausente no CMSIS-NN do NCS).
    resolver.AddTranspose();
    // Sem BATCH_MATMUL: o CMake do módulo no Zephyr não compila o
    // batch_matmul_common.cc, e o kernel CMSIS-NN não linka.
}

bool try_alloc(const tflite::Model *model, size_t size, size_t *used, int *invoke_status)
{
    auto *interp = new (interp_storage) tflite::MicroInterpreter(model, resolver, arena, size);
    const bool ok = interp->AllocateTensors() == kTfLiteOk;
    if (ok && used != nullptr) {
        *used = interp->arena_used_bytes();
    }
    if (ok && invoke_status != nullptr) {
        TfLiteTensor *in = interp->input(0);
        std::memset(in->data.raw, in->params.zero_point, in->bytes);
        *invoke_status = static_cast<int>(interp->Invoke());
    }
    interp->~MicroInterpreter();
    return ok;
}
}  // namespace

int main()
{
    add_ops();
    printk("PROBE_START models=%d max_arena=%d\n", kProbeModelCount, PROBE_MAX_ARENA);
    for (int i = 0; i < kProbeModelCount; ++i) {
        const tflite::Model *model = tflite::GetModel(kProbeModels[i].data);
        size_t used = 0;
        if (!try_alloc(model, PROBE_MAX_ARENA, &used, nullptr)) {
            printk("PROBE name=%s status=alloc_fail_at_max\n", kProbeModels[i].name);
            continue;
        }
        size_t lo = 0;
        size_t hi = PROBE_MAX_ARENA;
        while (hi - lo > 4) {
            const size_t mid = ((lo + hi) / 2) & ~static_cast<size_t>(3);
            if (try_alloc(model, mid, nullptr, nullptr)) {
                hi = mid;
            } else {
                lo = mid;
            }
        }
        int invoke_status = -99;
        try_alloc(model, hi, nullptr, &invoke_status);
        // Também com a arena que o pipeline gravaria (se o .h trouxer).
        int pipeline_ok = -1;
        if (kProbeModels[i].pipeline_arena > 0) {
            pipeline_ok = try_alloc(model, kProbeModels[i].pipeline_arena, nullptr, nullptr) ? 1 : 0;
        }
        size_t unused = 0;
        k_thread_stack_space_get(k_current_get(), &unused);
        printk("PROBE name=%s status=ok used=%u min=%u invoke=%d pipeline_arena=%d pipeline_ok=%d "
               "stack_used=%u\n",
               kProbeModels[i].name, static_cast<unsigned>(used), static_cast<unsigned>(hi), invoke_status,
               kProbeModels[i].pipeline_arena, pipeline_ok,
               static_cast<unsigned>(CONFIG_MAIN_STACK_SIZE - unused));
    }
    printk("PROBE_DONE\n");
    return 0;
}
