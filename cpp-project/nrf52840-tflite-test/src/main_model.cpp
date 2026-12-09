#include <cstdint>

#include <zephyr/devicetree.h>
#include <zephyr/drivers/gpio.h>

#include "model.h"
#include "output.h"
#include "serial_io.h"
#include "timer.h"

namespace {
const gpio_dt_spec status_led = GPIO_DT_SPEC_GET(DT_ALIAS(led0), gpios);
}

extern "C" {
volatile uint32_t balas_runtime_stage = 0;
}

int main()
{
    balas_runtime_stage = 1;
    if (!serial_init()) {
        balas_runtime_stage = 0xE001;
        return 1;
    }
    if (gpio_is_ready_dt(&status_led)) {
        gpio_pin_configure_dt(&status_led, GPIO_OUTPUT_INACTIVE);
    }

    balas_runtime_stage = 2;
    MyModel model;
    balas_runtime_stage = 3;
    // Sem buffer de entrada: read_input() quantiza a entrada float32 em blocos
    // direto no tensor int8 da arena (antes: new float[] de 4x o tensor no heap).
    balas_runtime_stage = 4;
    ModelOutput output(model.get_output_size());
    balas_runtime_stage = 5;

    while (true) {
        const bool input_ok = model.read_input();
        balas_runtime_stage = 6;
        gpio_pin_toggle_dt(&status_led);
        // Cronometra só a inferência (TG2 / MLPerf Tiny): sem quantização e
        // desquantização, como na NXP.
        bool inference_ok = false;
        // -2: o modelo não carregou (AllocateTensors falhou); -1: Invoke() falhou.
        // O host trata -2 como falha determinística, sem repetir a iteração.
        int32_t inference_time_us = model.is_ready() ? -1 : -2;
        if (input_ok) {
            start_timing();
            inference_ok = model.invoke();
            const int32_t elapsed_us = stop_timing();
            if (inference_ok) {
                inference_time_us = elapsed_us;
            }
        }
        model.get_output(output);
        balas_runtime_stage = inference_ok ? 7 : 0xE007;
        serial_write(reinterpret_cast<const uint8_t *>(&inference_time_us), sizeof(inference_time_us));
    }
    return 0;
}
