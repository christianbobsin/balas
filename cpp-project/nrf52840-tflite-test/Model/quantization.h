#pragma once

#include <cstdint>

void float32_to_int8(const float *float_values, int8_t *int8_values, int size, float scale, int zero_point);
void int8_to_float32(const int8_t *int8_values, float *float32_values, int length, float scale, int zero_point);

// Lê `count` valores float32 da serial (o formato que o host envia) e grava em
// `dst` já quantizados para int8, em blocos pequenos. A entrada nunca fica
// inteira em float na RAM: antes ela ocupava 4x o tensor int8 no heap.
void serial_read_quantized(int8_t *dst, int count, float scale, int zero_point);
