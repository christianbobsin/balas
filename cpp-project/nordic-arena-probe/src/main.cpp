// Sonda: para cada modelo de probe_models.h mede, no TFLM + CMSIS-NN da Nordic,
//  - used: arena_used_bytes() com uma arena grande;
//  - min: a menor arena em que AllocateTensors() passa (busca binária, 4 B);
//  - invoke: status do Invoke() com a arena mínima (0 = ok);
//  - stack_used: a maior pilha de uma tentativa desse modelo (a main do firmware
//    da Nordic tem 8192 B);
//  - aborts: tentativas em que o TFLM chamou abort() em vez de devolver erro;
//  - faults: tentativas em que o TFLM derrubou a CPU (bus fault etc.).
//
// Cada tentativa roda numa thread própria. Com a arena pequena demais, o TFLM do
// NCS v3.4.0 às vezes não devolve erro:
//  - aborta: CalculateOpDataDepthwiseConv não confere a alocação temporária do
//    bias e chama DeallocateTempTfLiteTensor(nullptr), que cai no
//    TFLITE_DCHECK;
//  - derruba a CPU: depois de uma alocação que falha no Prepare da LSTM, os
//    buffers temporários ficam alocados e o GreedyMemoryPlanner (ou o
//    TfLiteEvalTensorByteLength) lê ponteiros inválidos (bus fault).
// O k_sys_fatal_error_handler daqui devolve o controle ao kernel, que mata só a
// thread da tentativa; ela conta como falha de alocação (que é o que foi) e a
// busca continua.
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
tflite::MicroMutableOpResolver<28> resolver;

K_THREAD_STACK_DEFINE(worker_stack, PROBE_WORKER_STACK);
struct k_thread worker;
struct Attempt {
    const tflite::Model *model;
    size_t size;
    size_t *used;
    int *invoke_status;
    bool ok;
} attempt;
// reason (K_ERR_*) do erro fatal da tentativa em curso, ou -1.
volatile int worker_fatal = -1;
struct Deaths {
    int aborts = 0;
    int faults = 0;
};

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
    resolver.AddTranspose();
    // LSTM e BATCH_MATMUL linkam graças aos fontes extras do CMakeLists.txt.
    resolver.AddUnidirectionalSequenceLSTM();
    resolver.AddBatchMatMul();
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

void worker_entry(void *, void *, void *)
{
    attempt.ok = try_alloc(attempt.model, attempt.size, attempt.used, attempt.invoke_status);
}

// try_alloc numa thread nova; *deaths conta as tentativas mortas por erro fatal.
bool run_attempt(const tflite::Model *model, size_t size, size_t *used, int *invoke_status, size_t *stack_max,
                 Deaths *deaths)
{
    attempt = {model, size, used, invoke_status, false};
    worker_fatal = -1;
    k_thread_create(&worker, worker_stack, K_THREAD_STACK_SIZEOF(worker_stack), worker_entry, nullptr, nullptr,
                    nullptr, k_thread_priority_get(k_current_get()), 0, K_NO_WAIT);
    k_thread_join(&worker, K_FOREVER);
    size_t unused = 0;
    if (k_thread_stack_space_get(&worker, &unused) == 0 && PROBE_WORKER_STACK - unused > *stack_max) {
        *stack_max = PROBE_WORKER_STACK - unused;
    }
    if (worker_fatal >= 0) {
        // abort() do TFLM vira k_panic(); o resto é exceção da CPU.
        ++(worker_fatal == K_ERR_KERNEL_PANIC ? deaths->aborts : deaths->faults);
        return false;
    }
    return attempt.ok;
}
}  // namespace

extern "C" void k_sys_fatal_error_handler(unsigned int reason, const struct arch_esf *esf)
{
    ARG_UNUSED(esf);
    if (k_current_get() == &worker) {
        worker_fatal = static_cast<int>(reason);
        return;  // o kernel mata só a thread da tentativa
    }
    printk("PROBE_FATAL reason=%u\n", reason);
    k_fatal_halt(reason);
}

int main()
{
    add_ops();
    printk("PROBE_START models=%d max_arena=%d\n", kProbeModelCount, PROBE_MAX_ARENA);
    for (int i = 0; i < kProbeModelCount; ++i) {
        const tflite::Model *model = tflite::GetModel(kProbeModels[i].data);
        size_t used = 0;
        size_t stack = 0;
        Deaths deaths;
        if (!run_attempt(model, PROBE_MAX_ARENA, &used, nullptr, &stack, &deaths)) {
            printk("PROBE name=%s status=alloc_fail_at_max aborts=%d faults=%d\n", kProbeModels[i].name,
                   deaths.aborts, deaths.faults);
            continue;
        }
        size_t lo = 0;
        size_t hi = PROBE_MAX_ARENA;
        while (hi - lo > 4) {
            const size_t mid = ((lo + hi) / 2) & ~static_cast<size_t>(3);
            if (run_attempt(model, mid, nullptr, nullptr, &stack, &deaths)) {
                hi = mid;
            } else {
                lo = mid;
            }
        }
        int invoke_status = -99;
        run_attempt(model, hi, nullptr, &invoke_status, &stack, &deaths);
        // Também com a arena que o pipeline gravaria (se o .h trouxer).
        int pipeline_ok = -1;
        if (kProbeModels[i].pipeline_arena > 0) {
            pipeline_ok = run_attempt(model, kProbeModels[i].pipeline_arena, nullptr, nullptr, &stack, &deaths)
                              ? 1
                              : 0;
        }
        printk("PROBE name=%s status=ok used=%u min=%u invoke=%d pipeline_arena=%d pipeline_ok=%d "
               "stack_used=%u aborts=%d faults=%d\n",
               kProbeModels[i].name, static_cast<unsigned>(used), static_cast<unsigned>(hi), invoke_status,
               kProbeModels[i].pipeline_arena, pipeline_ok, static_cast<unsigned>(stack), deaths.aborts,
               deaths.faults);
    }
    printk("PROBE_DONE\n");
    return 0;
}
