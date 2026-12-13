// Emulator-only diagnostic. NEVER flash a build that contains this file to a board.
//
// Copy it next to the tracker sketch (in a scratch copy of the tracker, never in the
// tracker repo) and build with the patched SD library from make_sketchbook.py. The SD
// driver then calls e39_trace() for every step of a write, and this prints one serial
// line each:
//
//   E39 <seq> <us since boot> <kind> <a> <b> <c>
//
//   W sector count status   FatFs asked the driver to write (ff_sd_write)
//   C cmd arg cardtype      CMD24/CMD25 about to go out on SPI (arg = sector on SDHC)
//   D token head4 allzero   data block about to go out (head4 = first 4 bytes, hex)
//   R resp                  the card's data-response byte for that block (5 = accepted)
//   I pdrv status           ff_sd_initialize entry
//
// <seq> counts up without gaps and restarts at each boot, so a dropped serial line
// shows as a missing number. sd_wire_crosscheck.py compares these lines with the
// image writes that ESP-EMU actually performed.
#include <Arduino.h>
#include "esp_timer.h"

extern "C" void e39_trace(char kind, uint32_t a, uint32_t b, uint32_t c) {
  static uint32_t seq = 0;
  const uint32_t n = __atomic_add_fetch(&seq, 1, __ATOMIC_RELAXED);
  const uint64_t us = (uint64_t)esp_timer_get_time();
  // Decimal everywhere except the data block's first four bytes (hex).
  Serial.printf(kind == 'D' ? "E39 %lu %llu %c %lu %lx %lu\n" : "E39 %lu %llu %c %lu %lu %lu\n", (unsigned long)n,
                (unsigned long long)us, kind, (unsigned long)a, (unsigned long)b, (unsigned long)c);
}
