// Готовый кадр микрофона (20 мс, 16 кГц) — из задачи захвата (micTask) в loop(). Отдельный файл: Arduino
// вставляет объявления функций в начало скетча, и тип должен быть известен уже там.
#pragma once
#include <stdint.h>
#include "sdkconfig.h"

struct MicFrame {
  int16_t pcm[320];          // на сервер
#if defined(CONFIG_IDF_TARGET_ESP32S3)
  int16_t vad[320];          // после шумоподавления — для слова активации (детектору речи хватает уровня rms)
#endif
  float rms;
  int16_t clipped;
};
