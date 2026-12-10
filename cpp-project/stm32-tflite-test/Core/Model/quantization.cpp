#include "quantization.h"

#include <cmath>
#include <cstdint>

#include "serial_io.h"

namespace {
// Floats lidos da serial por vez. Quantizar um bloco leva bem menos que o tempo
// de 1 byte a 115200 baud (~87 us) mesmo no nRF52840 a 64 MHz, então a UART lida
// por polling (sem FIFO na STM32) não perde bytes entre um bloco e o próximo.
constexpr int kSerialChunkFloats = 16;
}

void float32_to_int8(const float *float_values, int8_t *int8_values, int size, float scale, int zero_point)
{
    for (int index = 0; index < size; ++index) {
        int value = static_cast<int>(std::round(float_values[index] / scale + static_cast<float>(zero_point)));
        // Satura antes de converter: (int8_t) de um valor fora da faixa daria a volta.
        if (value > 127) {
            value = 127;
        } else if (value < -128) {
            value = -128;
        }
        int8_values[index] = static_cast<int8_t>(value);
    }
}

void int8_to_float32(const int8_t *int8_values, float *float32_values, int length, float scale, int zero_point)
{
    for (int index = 0; index < length; ++index) {
        float32_values[index] = scale * static_cast<float>(int8_values[index] - zero_point);
    }
}

void serial_read_quantized(int8_t *dst, int count, float scale, int zero_point)
{
    float chunk[kSerialChunkFloats];
    for (int done = 0; done < count;) {
        const int n = (count - done < kSerialChunkFloats) ? (count - done) : kSerialChunkFloats;
        serial_read(reinterpret_cast<uint8_t *>(chunk), static_cast<unsigned long>(n) * sizeof(float));
        float32_to_int8(chunk, dst + done, n, scale, zero_point);
        done += n;
    }
}
