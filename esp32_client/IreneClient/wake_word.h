// Слово активации на самом клиенте (прошивка с WAKE_WORD 1, только ESP32-S3).
//
// Модель microWakeWord (wake_model.h, по умолчанию «Руслана») слушает очищенный звук микрофона — после эхо- и
// шумоподавления — и говорит, когда прозвучало слово. Только после этого клиент начинает отправлять звук
// на сервер. Признаки звука и запуск модели — как в ESPHome (micro_wake_word, модели версии 2):
//   - каждые 10 мс: окно 30 мс -> 40 мел-полос (TFLite Micro audio frontend, 125–7500 Гц, PCAN, логарифм),
//     перевод в int8: v * 256 / 666 - 128;
//   - модель потоковая: на вход по 3 среза (30 мс), внутри хранит своё состояние (resource variables);
//   - выход — вероятность 0..255; слово засчитано, если среднее за WAKE_MODEL_WINDOW последних выходов выше порога;
//   - после срабатывания и в начале работы 0,74 с модель «прогревается» — слово не засчитывается.
//
// Нужна библиотека Chirale_TensorFlowLite (Менеджер библиотек Arduino IDE). На компьютере этот же код
// собирается для проверки модели на записях (scripts/wakeword_test.cpp).
#pragma once

#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifdef ARDUINO_ARCH_ESP32
#include <Chirale_TensorFlowLite.h>
#include "esp_heap_caps.h"
#include "esp_timer.h"
#endif
#include "tensorflow/lite/micro/micro_interpreter.h"
#include "tensorflow/lite/micro/micro_mutable_op_resolver.h"
#include "tensorflow/lite/micro/micro_resource_variable.h"
#include "tensorflow/lite/micro/micro_allocator.h"
#include "tensorflow/lite/schema/schema_generated.h"
#include "tensorflow/lite/experimental/microfrontend/lib/frontend.h"
#include "tensorflow/lite/experimental/microfrontend/lib/frontend_util.h"
#include "wake_model.h"

namespace wakeword {

static const int FEATURES = 40;          // мел-полос на срез
static const int STEP = 160;             // 10 мс при 16 кГц — шаг срезов
static const int WARMUP_SLICES = 74;     // столько срезов (0,74 с) после старта и срабатывания слово не засчитывается
static const int VAR_ARENA = 1024;       // память под состояние потоковой модели
static const int MAX_WINDOW = 16;

bool ready = false;
int cutoffPct = WAKE_MODEL_CUTOFF;       // порог, %: меняется из веб-интерфейса
float peak = 0;                          // максимум среднего с прошлого опроса (для журнала и настройки порога)
uint32_t invokeUs = 0, invokes = 0;      // время работы модели (для журнала)

static FrontendState frontend;
static tflite::MicroMutableOpResolver<20> resolver;
static tflite::MicroInterpreter* interp = nullptr;
static uint8_t* arena = nullptr;
static uint8_t* varArena = nullptr;
static int16_t pending[STEP];            // звук, ещё не набравший 10 мс
static int pendingN = 0;
static int stride = 3, strideStep = 0;
static uint8_t probs[MAX_WINDOW];
static int probIdx = 0, window = WAKE_MODEL_WINDOW;
static int warmup = -WARMUP_SLICES;

static void* alloc(size_t n) {
#ifdef ARDUINO_ARCH_ESP32
  // внутренняя память быстрее; не хватит — PSRAM
  void* p = heap_caps_aligned_alloc(16, n, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
  if (!p) p = heap_caps_aligned_alloc(16, n, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  return p;
#else
  return aligned_alloc(16, (n + 15) / 16 * 16);
#endif
}

static uint32_t nowUs() {
#ifdef ARDUINO_ARCH_ESP32
  return (uint32_t)esp_timer_get_time();
#else
  return (uint32_t)(clock() * (1000000.0 / CLOCKS_PER_SEC));
#endif
}

void reset() {
  memset(probs, 0, sizeof(probs));
  warmup = -WARMUP_SLICES;
}

// Ошибка — текстом (для монитора порта), nullptr — готово.
const char* init() {
  FrontendConfig fc;
  FrontendFillConfigWithDefaults(&fc);
  fc.window.size_ms = 30;
  fc.window.step_size_ms = 10;
  fc.filterbank.num_channels = FEATURES;
  fc.filterbank.lower_band_limit = 125.0f;
  fc.filterbank.upper_band_limit = 7500.0f;
  fc.noise_reduction.smoothing_bits = 10;
  fc.noise_reduction.even_smoothing = 0.025f;
  fc.noise_reduction.odd_smoothing = 0.06f;
  fc.noise_reduction.min_signal_remaining = 0.05f;
  fc.pcan_gain_control.enable_pcan = 1;
  fc.pcan_gain_control.strength = 0.95f;
  fc.pcan_gain_control.offset = 80.0f;
  fc.pcan_gain_control.gain_bits = 21;
  fc.log_scale.enable_log = 1;
  fc.log_scale.scale_shift = 6;
  if (!FrontendPopulateState(&fc, &frontend, 16000)) return "не запустился расчёт признаков звука";

  const tflite::Model* model = tflite::GetModel(wake_model);
  if (model->version() != TFLITE_SCHEMA_VERSION) return "модель другой версии TensorFlow Lite";
  // операции потоковых моделей microWakeWord (тот же список, что в ESPHome)
  resolver.AddCallOnce();
  resolver.AddVarHandle();
  resolver.AddReshape();
  resolver.AddReadVariable();
  resolver.AddStridedSlice();
  resolver.AddConcatenation();
  resolver.AddAssignVariable();
  resolver.AddConv2D();
  resolver.AddMul();
  resolver.AddAdd();
  resolver.AddMean();
  resolver.AddFullyConnected();
  resolver.AddLogistic();
  resolver.AddQuantize();
  resolver.AddDepthwiseConv2D();
  resolver.AddAveragePool2D();
  resolver.AddMaxPool2D();
  resolver.AddPad();
  resolver.AddPack();
  resolver.AddSplitV();

  arena = (uint8_t*)alloc(WAKE_MODEL_ARENA);
  varArena = (uint8_t*)alloc(VAR_ARENA);
  if (!arena || !varArena) return "не хватило памяти под модель";
  tflite::MicroAllocator* va = tflite::MicroAllocator::Create(varArena, VAR_ARENA);
  tflite::MicroResourceVariables* vars = tflite::MicroResourceVariables::Create(va, 20);
  if (!vars) return "не хватило памяти под состояние модели";
  interp = new tflite::MicroInterpreter(model, resolver, arena, WAKE_MODEL_ARENA, vars);
  if (interp->AllocateTensors() != kTfLiteOk) return "модели не хватило памяти (tensor_arena_size)";
  TfLiteTensor* in = interp->input(0);
  TfLiteTensor* out = interp->output(0);
  if (in->dims->size != 3 || in->dims->data[0] != 1 || in->dims->data[2] != FEATURES || in->type != kTfLiteInt8)
    return "у модели не тот вход (нужен int8 [1, N, 40] — модель microWakeWord v2)";
  if (out->type != kTfLiteUInt8) return "у модели не тот выход (нужен uint8)";
  stride = in->dims->data[1];
  window = WAKE_MODEL_WINDOW < 1 ? 1 : (WAKE_MODEL_WINDOW > MAX_WINDOW ? MAX_WINDOW : WAKE_MODEL_WINDOW);
  reset();
  ready = true;
  return nullptr;
}

// Один срез 10 мс: признаки -> модель. true — слово прозвучало.
static bool slice(const int16_t* s) {
  size_t used = 0;
  FrontendOutput fo = FrontendProcessSamples(&frontend, s, STEP, &used);
  if (fo.size != FEATURES) return false;
  int8_t* in = tflite::GetTensorData<int8_t>(interp->input(0)) + FEATURES * strideStep;
  for (int i = 0; i < FEATURES; i++) {
    int32_t v = ((int32_t)fo.values[i] * 256 + 333) / 666 - 128;
    in[i] = (int8_t)(v < -128 ? -128 : (v > 127 ? 127 : v));
  }
  if (warmup < 0) warmup++;
  if (++strideStep < stride) return false;
  strideStep = 0;
  uint32_t t0 = nowUs();
  if (interp->Invoke() != kTfLiteOk) return false;
  invokeUs += nowUs() - t0;
  invokes++;
  probIdx = (probIdx + 1) % window;
  probs[probIdx] = interp->output(0)->data.uint8[0];
  int32_t sum = 0;
  for (int i = 0; i < window; i++) sum += probs[i];
  float avg = (float)sum / (255.0f * window);
  if (avg > peak) peak = avg;
  if (warmup < 0) return false;
  if (avg * 100.0f > cutoffPct) {
    reset();
    return true;
  }
  return false;
}

// Звук 16 кГц любыми кусками. true — в этом куске прозвучало слово.
bool feed(const int16_t* s, int n) {
  if (!ready) return false;
  bool hit = false;
  while (n > 0) {
    int take = STEP - pendingN < n ? STEP - pendingN : n;
    memcpy(pending + pendingN, s, take * sizeof(int16_t));
    pendingN += take;
    s += take;
    n -= take;
    if (pendingN == STEP) {
      pendingN = 0;
      if (slice(pending)) hit = true;
    }
  }
  return hit;
}

}  // namespace wakeword
