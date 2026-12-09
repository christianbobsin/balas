#pragma once

#include <cstddef>
#include <cstdint>

bool serial_init();
void serial_read(uint8_t *dst, std::size_t n_bytes);
void serial_write(const uint8_t *src, std::size_t n_bytes);
// Lê e descarta n_bytes (mantém o protocolo andando quando o modelo não carregou).
void serial_discard(std::size_t n_bytes);
