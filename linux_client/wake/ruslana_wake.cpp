// Слово активации для консольного клиента (linux_client/ruslana_client.py) — тот же код и та же модель
// microWakeWord, что в прошивке ESP32-S3 (esp32_client/RuslanaClient/wake_word.h, wake_model.h).
//
// Читает из stdin звук PCM s16le моно 16 кГц и пишет в stdout строки:
//   READY <слово> <порог>        — модель загружена
//   WAKE <проценты>              — прозвучало слово
//   PEAK <проценты> <мс>         — раз в 30 с: максимум модели (для подбора порога) и время одного запуска
//   ERROR <текст>                — модель не запустилась (код выхода 1)
//
// Запуск: ruslana_wake [-c порог%]       Сборка: bash linux_client/build_wake.sh
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include "wake_word.h"

extern "C" void DebugLog(const char* s) { fputs(s, stderr); }
namespace peripherals {
uint32_t MicrosecondsCounter() { return (uint32_t)(clock() * (1000000.0 / CLOCKS_PER_SEC)); }
}

int main(int argc, char** argv) {
  int cut = WAKE_MODEL_CUTOFF;
  for (int i = 1; i + 1 < argc; i++)
    if (!strcmp(argv[i], "-c")) cut = atoi(argv[i + 1]);
  if (cut < 30) cut = 30;
  if (cut > 99) cut = 99;
  const char* err = wakeword::init();
  if (err) {
    printf("ERROR %s\n", err);
    return 1;
  }
  wakeword::cutoffPct = cut;
  printf("READY %s %d\n", WAKE_MODEL_WORD, cut);
  fflush(stdout);

  int16_t buf[320];
  long samples = 0, lastPeak = 0;
  for (;;) {
    size_t n = fread(buf, sizeof(int16_t), 320, stdin);
    if (n == 0) break;
    if (wakeword::feed(buf, (int)n)) {
      printf("WAKE %.0f\n", wakeword::peak * 100);
      fflush(stdout);
      wakeword::peak = 0;
    }
    samples += (long)n;
    if (samples - lastPeak >= 30L * 16000) {
      lastPeak = samples;
      printf("PEAK %.0f %.2f\n", wakeword::peak * 100,
             wakeword::invokes ? wakeword::invokeUs / 1000.0 / wakeword::invokes : 0.0);
      fflush(stdout);
      wakeword::peak = 0;
      wakeword::invokeUs = wakeword::invokes = 0;
    }
  }
  return 0;
}
