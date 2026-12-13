// Готовый кадр микрофона (20 мс, 16 кГц) — из задачи захвата (micTask) в loop(). Отдельный файл: Arduino
// вставляет объявления функций в начало скетча, и тип должен быть известен уже там.
#pragma once
#include <stdint.h>

struct MicFrame {
  int16_t pcm[320];
  float rms;
  int16_t clipped;
};
