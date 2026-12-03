#include "peripherals.h"
#include "pin_mux.h"
#include "clock_config.h"
/* TODO: insert other include files here. */
#include "model.h"
#include "output.h"
#include "serial_io.h"
#include "timer.h"
#include <exception>


int main(void) {
	BOARD_InitBootPins();
	BOARD_InitBootClocks();
	BOARD_InitBootPeripherals();

	MyModel model;
	// Sem buffer de entrada: read_input() quantiza a entrada float32 em blocos
	// direto no tensor int8 (antes: new float[] de 4x o tensor no heap de 32 KB).
	ModelOutput output(model.get_output_size());


	while (1) {
	   // O host envia um float32 por elemento do tensor de entrada.
	   model.read_input();
	   // Cronometra só a inferência, sem a quantização de entrada/saída.
	   start_timing();
	   model.invoke();
	   int inference_time_us = stop_timing();
	   model.get_output(output);
	   serial_write((uint8_t*)&inference_time_us, sizeof(int));
//	   serial_write((uint8_t*)&arena_size, sizeof(int));
	}


	return 0 ;
}
