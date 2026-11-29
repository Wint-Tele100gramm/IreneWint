// Проверка модели слова активации на компьютере — тот же код, что в прошивке (esp32_client/RuslanaClient/wake_word.h).
// Читает WAV 16 кГц моно 16 бит (например, записи фраз из папки dump_audio сервера) и печатает, где сработало слово.
//
// Сборка (Linux / macOS; нужна библиотека Chirale_TensorFlowLite — та же, что для прошивки):
//   git clone --depth 1 https://github.com/spaziochirale/Chirale_TensorFlowLite.git /tmp/tflm
//   bash scripts/wakeword_test.sh /tmp/tflm            # соберёт ./wakeword_test
// Запуск:
//   ./wakeword_test [-c 85] запись1.wav запись2.wav ...
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>
#include <cstdarg>
#include "wake_word.h"

// сообщения TensorFlow Lite Micro (в прошивке их печатает библиотека в монитор порта)
extern "C" void DebugLog(const char* s) { fputs(s, stderr); }
namespace peripherals {
uint32_t MicrosecondsCounter() { return (uint32_t)(clock() * (1000000.0 / CLOCKS_PER_SEC)); }
}

static bool readWav(const char* path, std::vector<int16_t>& out) {
  FILE* f = fopen(path, "rb");
  if (!f) return false;
  std::vector<uint8_t> b;
  uint8_t buf[65536];
  size_t n;
  while ((n = fread(buf, 1, sizeof(buf), f)) > 0) b.insert(b.end(), buf, buf + n);
  fclose(f);
  if (b.size() < 44 || memcmp(b.data(), "RIFF", 4) || memcmp(b.data() + 8, "WAVE", 4)) return false;
  size_t p = 12;
  int ch = 0, rate = 0, bits = 0;
  while (p + 8 <= b.size()) {
    uint32_t len;
    memcpy(&len, b.data() + p + 4, 4);
    if (!memcmp(b.data() + p, "fmt ", 4)) {
      ch = b[p + 10] | b[p + 11] << 8;
      memcpy(&rate, b.data() + p + 12, 4);
      bits = b[p + 22] | b[p + 23] << 8;
    } else if (!memcmp(b.data() + p, "data", 4)) {
      if (ch != 1 || rate != 16000 || bits != 16) {
        fprintf(stderr, "%s: нужен WAV 16 кГц, моно, 16 бит (а тут %d Гц, каналов %d, бит %d)\n", path, rate, ch, bits);
        return false;
      }
      len = (uint32_t)std::min<size_t>(len, b.size() - p - 8);
      out.resize(len / 2);
      memcpy(out.data(), b.data() + p + 8, out.size() * 2);
      return true;
    }
    p += 8 + len + (len & 1);
  }
  return false;
}

int main(int argc, char** argv) {
  int first = 1;
  int cut = WAKE_MODEL_CUTOFF;
  if (argc > 2 && !strcmp(argv[1], "-c")) {
    cut = atoi(argv[2]);
    first = 3;
  }
  if (first >= argc) {
    fprintf(stderr, "запуск: %s [-c порог%%] файл.wav ...\n", argv[0]);
    return 2;
  }
  const char* err = wakeword::init();
  if (err) {
    fprintf(stderr, "Модель не запустилась: %s\n", err);
    return 1;
  }
  wakeword::cutoffPct = cut;
  printf("Модель «%s», порог %d%%, окно %d\n", WAKE_MODEL_WORD, cut, WAKE_MODEL_WINDOW);
  int hits = 0, files = 0;
  for (int a = first; a < argc; a++) {
    std::vector<int16_t> pcm;
    if (!readWav(argv[a], pcm)) {
      fprintf(stderr, "%s: не прочитан\n", argv[a]);
      continue;
    }
    files++;
    wakeword::reset();
    // секунда тишины впереди — модели нужно «прогреться», как после включения клиента
    std::vector<int16_t> silence(16000, 0);
    wakeword::feed(silence.data(), (int)silence.size());
    wakeword::peak = 0;
    std::vector<double> at;
    for (size_t i = 0; i < pcm.size(); i += 320) {
      int n = (int)std::min<size_t>(320, pcm.size() - i);
      if (wakeword::feed(pcm.data() + i, n)) at.push_back(i / 16000.0);
    }
    for (int i = 0; i < 100; i++) {          // и секунда тишины после: слово в самом конце записи
      if (wakeword::feed(silence.data(), 160)) at.push_back(pcm.size() / 16000.0);
    }
    printf("%s: максимум %.0f%%", argv[a], wakeword::peak * 100);
    if (at.empty()) printf(" — нет\n");
    else {
      hits++;
      printf(" — СЛОВО на");
      for (double t : at) printf(" %.2f с", t);
      printf("\n");
    }
  }
  printf("Файлов %d, слово найдено в %d; модель: %.2f мс на запуск\n", files, hits,
         wakeword::invokes ? wakeword::invokeUs / 1000.0 / wakeword::invokes : 0.0);
  return 0;
}
