// Клиент Русланы для комнаты.
//  - слушает I2S-микрофон, и когда в комнате говорят — отправляет звук на сервер (runva_rooms.py)
//  - проигрывает ответы сервера через I2S-усилитель
//  - настройка Wi-Fi, адреса сервера и имени комнаты — через портал WiFiManager
//
//  - 2.0: настройки микрофона с сервера (веб-интерфейс), живой индикатор уровня, автоусиление по речи
//  - 3.0: музыка по комнатам — клиент Snapcast (snap_proto.h): синхронно с другими комнатами, голос Русланы
//         поверх музыки, музыка притихает, пока Руслана слушает команду и отвечает
//  - 3.1: стерео 44100 Гц (S3), эхо- и шумоподавление микрофона на S3 (mic_aec.h, ESP-SR)
//  - 3.2: обновление прошивки через сервер Русланы (веб-интерфейс) с откатом, если новая не заработала
//  - 3.3: два микрофона (MIC_COUNT 2): эхоподавление, разделение источников и выбор канала ESP-SR AFE
//  - 3.5: помощник теперь называется Руслана: точка доступа настройки — Ruslana-XXXXXX
//  - 3.6: две прошивки из одного скетча (config.h, WAKE_WORD): обычная — вся речь идёт на сервер, имя ищет сервер;
//         «-wake» (только S3) — клиент сам слышит слово «Руслана» (модель microWakeWord, wake_word.h) и отправляет
//         на сервер только команду после него
//  - 3.7: скетч RuslanaClient, метка RUSLANA_FW, сетевое имя ruslana-<комната>; настройки из прежней прошивки
//         переносятся сами при первом запуске
//  - 3.9.0: подготовка звука: фильтр снизу 90 Гц; шумоподавление — только для детектора речи и слова активации
//           (на сервер — без него, настройка ns_asr); сила шумоподавления меняется на лету; клиент сам находит
//           задержку эха и сдвигает опорный сигнал; точный режим эхоподавления (aec_hq); нагрузка обработки в «Комнатах»
//  - 3.8.0: «стоп» — сервер присылает {"type":"stop"}, клиент сразу замолкает и выбрасывает недоигранный ответ;
//           микрофон может слушать и во время ответа (настройка barge), чтобы ответ можно было прервать голосом
//  - 3.7.4: усилитель снова выключается через 3 с после звука (включённый, он шумит в микрофоны: фразы не
//           заканчивались до предела 12 с)
//  - 3.7.3: обновление по Wi-Fi докачивает прошивку после обрыва связи;
//           захват микрофона в своей задаче с кольцом на 5 с — задержки Wi-Fi больше не съедают слова посреди
//           фразы; усилитель прогревается 300 мс перед ответом и держится 10 с после — не съедается начало ответа
//  - 3.7.2: начало команды, сказанной сразу после слова активации, больше не теряется
//  - 3.7.1: новый драйвер I2S (driver/i2s_std.h) — собирается и ядром Arduino ESP32 4.x, где старого нет
//
// Протокол описан в начале runva_rooms.py.
//
// Сборка в Arduino IDE (подробно — esp32_client/README.md):
//   ESP32-S3 N16R8: плата "ESP32S3 Dev Module", Flash 16MB, PSRAM "OPI PSRAM",
//                   Partition Scheme "16M Flash (3MB APP/9.9MB FATFS)", USB CDC On Boot "Disabled" (адаптер с CH9102);
//   ESP32:          плата "ESP32 Dev Module", Partition Scheme "Minimal SPIFFS (1.9MB APP with OTA/190KB SPIFFS)";
//   библиотеки: WiFiManager (tzapu), WebSockets (Markus Sattler), ArduinoJson (Benoit Blanchon).
//   прошивка со словом активации (WAKE_WORD 1 в config.h) — ещё Chirale_TensorFlowLite (Spazio Chirale).
//   Работает с ядром esp32 2.0.x и 3.x (в 3.x будет предупреждение о старом драйвере I2S — это нормально).

#include <Arduino.h>
#include <WiFi.h>
#include <ESPmDNS.h>
#include <ArduinoOTA.h>
#include <Preferences.h>
#include <WiFiManager.h>
#include <WebSocketsClient.h>
#include <ArduinoJson.h>
#include <WiFiClient.h>
#include <HTTPClient.h>
#include <Update.h>
#include "esp_ota_ops.h"
#include <new>
#include <freertos/stream_buffer.h>
#include "esp_timer.h"
#include "esp_idf_version.h"
#if ESP_IDF_VERSION_MAJOR >= 5
#include "driver/i2s_std.h"   // ядро Arduino 3.x/4.x (ESP-IDF 5/6): в 4.x старого драйвера driver/i2s.h больше нет
#else
#include "driver/i2s.h"       // ядро Arduino 2.x (ESP-IDF 4)
#endif
#include "driver/gpio.h"
#include "esp_system.h"
#include "esp_heap_caps.h"
#include "config.h"
#include "mic_frame.h"
#include "snap_proto.h"
#include "mic_aec.h"
#if WAKE_WORD
#include "wake_word.h"       // слово активации на клиенте: модель microWakeWord (нужна библиотека Chirale_TensorFlowLite)
#endif

#define MIC_PORT I2S_NUM_0
#define AMP_PORT I2S_NUM_1

static const int SAMPLE_RATE = 16000;
static const int FRAME = 320;                       // 20 мс при 16 кГц (и в mic_frame.h)
static const int FRAMES_PER_PACKET = 4;             // отправляем пакетами по 80 мс
static const int PREROLL_FRAMES = VAD_PREROLL_MS / 20;
// метка прошивки: по ней сервер узнаёт версию и чип в загруженном файле .bin
// версия прошивки со словом активации — с суффиксом "-wake": сервер не перепутает две прошивки при обновлении
#define FW_TARGET CONFIG_IDF_TARGET
#if WAKE_WORD
  #define FW_BUILD FW_VERSION "-wake"
#else
  #define FW_BUILD FW_VERSION
#endif
const char FW_TAG[] __attribute__((used)) = "RUSLANA_FW:" FW_BUILD ":" FW_TARGET ":";

static const int AMP_CH = AMP_STEREO ? 2 : 1;       // каналов в очереди музыки (на выход всегда L и R)
static const int BLOCK = AMP_RATE >= 44100 ? 512 : 256;   // блок воспроизведения = один буфер DMA (11,6 мс)
static const int AMP_DMA_BUFS = 4;                  // буферов DMA: задержка ~46 мс, её учитывает синхронизация

// ---------------- настройки ----------------
struct Settings {
  String server = DEFAULT_SERVER;
  uint16_t port = DEFAULT_PORT;
  String roomId;
  String roomName;
  String token;
  float micGainDb = DEFAULT_MIC_GAIN_DB;   // при автоусилении — подобранное значение
  int vadLevel = DEFAULT_VAD_LEVEL;
  int hangMs = DEFAULT_VAD_HANG_MS;
  bool agc = DEFAULT_AGC;
  int agcMaxDb = DEFAULT_AGC_MAX_DB;
  bool aec = DEFAULT_AEC;
  bool ns = DEFAULT_NS;
  bool wake = DEFAULT_WAKE;               // слушать слово активации на клиенте (прошивка с WAKE_WORD 1)
  int wakeCut = 0;                        // порог слова, % (0 — из модели)
  bool barge = DEFAULT_BARGE;             // слушать во время ответа (чтобы услышать «стоп»)
  bool hpf = DEFAULT_HPF;                 // фильтр снизу HPF_HZ
  bool nsAsr = DEFAULT_NS_ASR;            // на сервер — звук после шумоподавления
  int nsLevel = NS_MODE;                  // сила шумоподавления 0..2
  bool aecHq = DEFAULT_AEC_HQ;            // точное эхоподавление (после перезагрузки)
  int32_t echoDelayUs = 0;                // найденный сдвиг опорного сигнала (сохраняется)
} cfg;
float micGain = 4.0f;                    // линейное усиление из cfg.micGainDb
bool gainDirty = false;                  // автоусиление поменяло усиление — сохранить позже
uint32_t gainSavedAt = 0;

Preferences prefs;
WebSocketsClient ws;

// ---------------- состояние ----------------
volatile bool wsConnected = false;
volatile int volumePct = DEFAULT_VOLUME;
volatile uint32_t wakeUntil = 0;
volatile bool wakeAfterPlay = false;     // сервер ждёт продолжения разговора — слушать, как только договорим ответ
bool wakeHeard = false;                  // фраза начата после слова активации (сервер не ищет имя в тексте)

// Слово активации на клиенте: прошивка с WAKE_WORD 1, модель запустилась и не выключена в веб-интерфейсе.
// Тогда клиент молчит, пока не услышит «Руслана», а не отправляет на сервер всю речь в комнате.
#if WAKE_WORD
inline bool wakeMode() { return wakeword::ready && cfg.wake; }
#else
inline bool wakeMode() { return false; }
#endif

// воспроизведение
StreamBufferHandle_t audioBuf;
volatile bool playing = false;       // идёт ответ (от tts_start до конца звука)
volatile bool ttsEnded = false;      // сервер прислал весь ответ
volatile bool ttsStopped = false;    // сервер сказал «стоп»: недоигранное выбросить, новые куски не брать
volatile int pendingRate = 22050;
volatile uint32_t playEndMs = 0;

// обновление прошивки через сервер
volatile bool otaRequested = false, otaActive = false;
String otaUrl, otaMd5;
uint32_t otaSize = 0;
bool otaPendingVerify = false;           // загружена новая прошивка: подтвердить, когда она дозвонится до сервера

// музыка (Snapcast): сеть -> snapSched -> задача воспроизведения
WiFiClient snapSock;
String snapHost;                         // адрес сервера (тот же, что у Русланы)
snap::Parser* snapParser = nullptr;
snap::TimeSync snapTime;
snap::Schedule snapSched;
snap::SyncStats syncStats;
volatile bool snapConnected = false;
volatile bool snapFormatOk = false;
snap::Resampler snapRes;                 // поток snapserver -> частота и каналы усилителя
volatile int snapVolume = 100;           // громкость музыки в этой комнате (Руслана меняет через snapserver)
volatile bool snapMuted = false;
volatile int snapBufferMs = 1000, snapLatencyMs = 0;
volatile uint32_t musicHeardAt = 0;      // когда последний раз звучала музыка (детектор речи учитывает)
bool speechWithMusic = false;            // фраза записана поверх музыки — автоусиление по ней не подстраиваем

// микрофон и детектор речи
int32_t micRaw[FRAME * 2];           // оба слота I2S (L и R): микрофон говорит только в одном из них
int micSlot = MIC_SLOT < 0 ? 0 : MIC_SLOT;   // какой слот читаем (выбирается автоматически)
float slotActivity[2] = {0, 0};      // «живость» слотов: средний модуль разности соседних отсчётов
int slotFrames = 0, slotVotes = 0;
static const int32_t GLITCH_MIN = 1 << 16;     // сбой — не меньше этого (в 24-битных единицах)
static const int GLITCH_RATIO = 16;            // ...и в 16 раз больше среднего шага сигнала в кадре
int32_t glitchTail[2][4] = {{0}};              // последние отсчёты прошлого кадра каждого слота (фильтру нужны соседи)
bool slotAlive[2] = {false, false};           // в слоте есть микрофон (для двух микрофонов)
bool dualMic = false;                         // работаем с двумя микрофонами
int16_t frameB[FRAME];                        // кадр второго микрофона
uint32_t glitchCount = 0;
int16_t frame16[FRAME];
int16_t frameVad[FRAME];                 // кадр после шумоподавления — для слова активации
volatile int dspPct = -1;                // нагрузка обработки звука (задача микрофона), % от реального времени
int16_t preroll[PREROLL_FRAMES][FRAME];
float prerollLevel[PREROLL_FRAMES];      // уровень каждого кадра предзаписи (поиск паузы после слова активации)
int prerollHead = 0, prerollCount = 0;
int16_t packet[FRAME * FRAMES_PER_PACKET];
int packetFrames = 0;
float noiseFloor = 150.0f;
bool inSpeech = false;
int loudFrames = 0;
uint32_t silenceMs = 0, speechMs = 0;
uint64_t levelSum = 0;
uint32_t levelCount = 0;
uint32_t clipFrames = 0;             // кадры фразы с перегрузкой
uint64_t voicedSum = 0;              // уровень только по кадрам с голосом (без пауз и хвоста тишины)
uint32_t voicedCount = 0;
// живой индикатор для веб-интерфейса
volatile bool meterOn = false;
float meterPeak = 0;                 // максимум уровня за интервал
uint32_t meterSentAt = 0;
float hpPrevX[2] = {0, 0}, hpPrevY[2] = {0, 0};   // фильтр постоянной составляющей (по слоту)
float hpZ1[2] = {0, 0}, hpZ2[2] = {0, 0};           // фильтр снизу HPF_HZ (бикуад Баттерворта, по слоту)
float hpB0 = 1, hpB1 = 0, hpB2 = 0, hpA1 = 0, hpA2 = 0;

void hpfInit() {
  float w0 = 2.0f * (float)M_PI * HPF_HZ / SAMPLE_RATE, cw = cosf(w0), alpha = sinf(w0) / (2.0f * 0.7071f);
  float a0 = 1.0f + alpha;
  hpB0 = (1.0f + cw) / 2.0f / a0;
  hpB1 = -(1.0f + cw) / a0;
  hpB2 = hpB0;
  hpA1 = -2.0f * cw / a0;
  hpA2 = (1.0f - alpha) / a0;
}

// ---------------- светодиод и усилитель ----------------
void led(bool on) {
  if (LED_PIN >= 0) digitalWrite(LED_PIN, on ? HIGH : LOW);
}

void ampEnable(bool on) {
  if (AMP_SD >= 0) digitalWrite(AMP_SD, on ? HIGH : LOW);
}

// ---------------- настройки: хранение ----------------
void setGain(float db) {
  cfg.micGainDb = constrain(db, 0.0f, 30.0f);
  micGain = powf(10.0f, cfg.micGainDb / 20.0f);
}

String defaultRoomId() {
  char buf[16];
  snprintf(buf, sizeof(buf), "room-%06x", (unsigned)((ESP.getEfuseMac() >> 24) & 0xFFFFFF));
  return String(buf);
}

// Настройки во флеше (NVS). До версии 3.7 они лежали под старым именем проекта — переносим один раз.
#define PREFS_NS "ruslana"
#define PREFS_OLD_NS "irene"

void readSettings(const char* ns) {
  prefs.begin(ns, true);
  cfg.server = prefs.getString("server", DEFAULT_SERVER);
  cfg.port = prefs.getUShort("port", DEFAULT_PORT);
  cfg.roomId = prefs.getString("room", defaultRoomId());
  cfg.roomName = prefs.getString("name", cfg.roomId);
  cfg.token = prefs.getString("token", "");
  volumePct = prefs.getUChar("volume", DEFAULT_VOLUME);
  cfg.micGainDb = prefs.isKey("gainf") ? prefs.getFloat("gainf", DEFAULT_MIC_GAIN_DB)
                                       : (float)prefs.getInt("gain", DEFAULT_MIC_GAIN_DB);
  cfg.vadLevel = prefs.getInt("vadlvl", DEFAULT_VAD_LEVEL);
  cfg.hangMs = prefs.getInt("hang", DEFAULT_VAD_HANG_MS);
  cfg.agc = prefs.getBool("agc", DEFAULT_AGC);
  cfg.agcMaxDb = prefs.getInt("agcmax", DEFAULT_AGC_MAX_DB);
  cfg.aec = prefs.getBool("aec", DEFAULT_AEC);
  cfg.ns = prefs.getBool("ns", DEFAULT_NS);
  cfg.wake = prefs.getBool("wake", DEFAULT_WAKE);
  cfg.wakeCut = prefs.getInt("wakecut", 0);
  cfg.barge = prefs.getBool("barge", DEFAULT_BARGE);
  cfg.hpf = prefs.getBool("hpf", DEFAULT_HPF);
  cfg.nsAsr = prefs.getBool("nsasr", DEFAULT_NS_ASR);
  cfg.nsLevel = constrain(prefs.getInt("nslvl", NS_MODE), 0, 2);
  cfg.aecHq = prefs.getBool("aechq", DEFAULT_AEC_HQ);
  cfg.echoDelayUs = prefs.getInt("echodly", 0);
  prefs.end();
}

void saveSettings();
void saveVolume();

void loadSettings() {
  prefs.begin(PREFS_NS, true);
  bool have = prefs.isKey("room");
  prefs.end();
  bool migrate = false;
  if (!have) {
    prefs.begin(PREFS_OLD_NS, true);
    migrate = prefs.isKey("room");
    prefs.end();
  }
  readSettings(migrate ? PREFS_OLD_NS : PREFS_NS);
  setGain(cfg.micGainDb);
  if (migrate) {
    saveSettings();
    saveVolume();
    prefs.begin(PREFS_OLD_NS, false);
    prefs.clear();
    prefs.end();
    Serial.println("Настройки перенесены из прежней прошивки");
  }
}

void saveSettings() {
  prefs.begin(PREFS_NS, false);
  prefs.putString("server", cfg.server);
  prefs.putUShort("port", cfg.port);
  prefs.putString("room", cfg.roomId);
  prefs.putString("name", cfg.roomName);
  prefs.putString("token", cfg.token);
  prefs.putFloat("gainf", cfg.micGainDb);
  prefs.putInt("vadlvl", cfg.vadLevel);
  prefs.putInt("hang", cfg.hangMs);
  prefs.putBool("agc", cfg.agc);
  prefs.putInt("agcmax", cfg.agcMaxDb);
  prefs.putBool("aec", cfg.aec);
  prefs.putBool("ns", cfg.ns);
  prefs.putBool("wake", cfg.wake);
  prefs.putInt("wakecut", cfg.wakeCut);
  prefs.putBool("barge", cfg.barge);
  prefs.putBool("hpf", cfg.hpf);
  prefs.putBool("nsasr", cfg.nsAsr);
  prefs.putInt("nslvl", cfg.nsLevel);
  prefs.putBool("aechq", cfg.aecHq);
  prefs.putInt("echodly", cfg.echoDelayUs);
  prefs.end();
  gainDirty = false;
  gainSavedAt = millis();
}

void saveVolume() {
  prefs.begin(PREFS_NS, false);
  prefs.putUChar("volume", (uint8_t)volumePct);
  prefs.end();
}

// ---------------- диагностика Wi-Fi и питания ----------------
volatile uint32_t wifiDrops = 0;          // сколько раз терялся Wi-Fi с момента включения
volatile uint8_t lastDropReason = 0;      // код причины последнего обрыва (см. wifiReasonText)
String resetReasonText;

const char* wifiReasonText(uint8_t r) {
  switch (r) {
    case 2: case 15: case 204: return "истекло время авторизации (слабый сигнал или неверный пароль)";
    case 4: case 200: return "роутер перестал видеть клиента (слабый сигнал/помехи)";
    case 8: return "клиент сам отключился";
    case 201: return "сеть не найдена";
    case 202: case 203: return "ошибка авторизации";
    case 34: case 205: return "роутер разорвал соединение";
    default: return "другая причина";
  }
}

String describeResetReason() {
  switch (esp_reset_reason()) {
    case ESP_RST_POWERON: return "включение питания";
    case ESP_RST_BROWNOUT: return "ПРОСАДКА ПИТАНИЯ (brownout)";
    case ESP_RST_PANIC: return "сбой прошивки";
    case ESP_RST_INT_WDT: case ESP_RST_TASK_WDT: case ESP_RST_WDT: return "сторожевой таймер";
    case ESP_RST_SW: return "перезагрузка программой";
    default: return "другая";
  }
}

void onWifiEvent(arduino_event_id_t event, arduino_event_info_t info) {
  if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
    wifiDrops = wifiDrops + 1;
    lastDropReason = info.wifi_sta_disconnected.reason;
    Serial.printf("Wi-Fi потерян (%u-й раз): код %u — %s\n", (unsigned)wifiDrops, lastDropReason,
                  wifiReasonText(lastDropReason));
  } else if (event == ARDUINO_EVENT_WIFI_STA_GOT_IP) {
    Serial.printf("Wi-Fi есть: IP %s, сигнал %d дБм\n", WiFi.localIP().toString().c_str(), WiFi.RSSI());
  }
}

// ---------------- Wi-Fi и страница настройки ----------------
// Первый запуск: точка доступа "Ruslana-XXXXXX", страница настройки на 192.168.4.1.
// После подключения к домашней сети та же страница доступна по IP клиента (http://<IP>/ -> "Setup").
WiFiManager wm;
WiFiManagerParameter *pServer, *pPort, *pRoom, *pName, *pToken, *pGain, *pVad, *pHang, *pAgc, *pAgcMax;
char portStr[8], gainStr[8], vadStr[8], hangStr[8], agcStr[4], agcMaxStr[8];
volatile bool portalSaved = false;      // сохранили настройки при первой настройке (AP)
volatile bool liveSaved = false;        // сохранили настройки на странице в домашней сети

void applyParams() {
  cfg.server = pServer->getValue();
  cfg.port = (uint16_t)atoi(pPort->getValue());
  if (cfg.port == 0) cfg.port = DEFAULT_PORT;
  cfg.roomId = pRoom->getValue();
  cfg.roomName = pName->getValue();
  String token = pToken->getValue();
  cfg.server.trim(); cfg.roomId.trim(); cfg.roomName.trim(); token.trim();
  if (token.length()) cfg.token = token;     // пустое поле — ключ не меняем
  if (cfg.roomId.isEmpty()) cfg.roomId = defaultRoomId();
  if (cfg.roomName.isEmpty()) cfg.roomName = cfg.roomId;
  setGain(atof(pGain->getValue()));
  cfg.vadLevel = constrain(atoi(pVad->getValue()), 30, 5000);
  cfg.hangMs = constrain(atoi(pHang->getValue()), 300, 3000);
  cfg.agc = atoi(pAgc->getValue()) != 0;
  cfg.agcMaxDb = constrain(atoi(pAgcMax->getValue()), 0, 30);
  saveSettings();
}

void setupWifi() {
  snprintf(portStr, sizeof(portStr), "%u", cfg.port);
  pServer = new WiFiManagerParameter("server", "Адрес сервера Русланы (IP приставки)", cfg.server.c_str(), 64);
  pPort = new WiFiManagerParameter("port", "Порт", portStr, 6);
  pRoom = new WiFiManagerParameter("room", "ID комнаты латиницей (kitchen)", cfg.roomId.c_str(), 32);
  pName = new WiFiManagerParameter("name", "Название комнаты как в Home Assistant (Кухня)", cfg.roomName.c_str(), 64);
  // ключ не показываем на странице: пустое поле при сохранении оставляет прежний
  pToken = new WiFiManagerParameter("token", cfg.token.length() ? "Ключ (оставьте пустым, чтобы не менять)"
                                                                 : "Ключ (token из runva_rooms.json)", "", 64);
  wm.addParameter(pServer);
  wm.addParameter(pPort);
  wm.addParameter(pRoom);
  wm.addParameter(pName);
  wm.addParameter(pToken);
  snprintf(gainStr, sizeof(gainStr), "%d", (int)roundf(cfg.micGainDb));
  snprintf(vadStr, sizeof(vadStr), "%d", cfg.vadLevel);
  snprintf(hangStr, sizeof(hangStr), "%d", cfg.hangMs);
  snprintf(agcStr, sizeof(agcStr), "%d", cfg.agc ? 1 : 0);
  snprintf(agcMaxStr, sizeof(agcMaxStr), "%d", cfg.agcMaxDb);
  pGain = new WiFiManagerParameter("gain", "Усиление микрофона, дБ (0-30; при автоусилении — начальное)", gainStr, 4);
  pAgc = new WiFiManagerParameter("agc", "Автоусиление: 1 — включено, 0 — выключено", agcStr, 2);
  pAgcMax = new WiFiManagerParameter("agcmax", "Автоусиление не больше, дБ (0-30)", agcMaxStr, 3);
  pVad = new WiFiManagerParameter("vad", "Порог речи (30-5000; меньше — чувствительнее)", vadStr, 5);
  pHang = new WiFiManagerParameter("hang", "Пауза конца фразы, мс (300-3000)", hangStr, 5);
  wm.addParameter(pGain);
  wm.addParameter(pAgc);
  wm.addParameter(pAgcMax);
  wm.addParameter(pVad);
  wm.addParameter(pHang);
  wm.setSaveConfigCallback([]() { portalSaved = true; });
  wm.setSaveParamsCallback([]() { if (WiFi.status() == WL_CONNECTED && !wm.getConfigPortalActive()) liveSaved = true;
                                  else portalSaved = true; });
  wm.setTitle("Руслана");
  wm.setConfigPortalTimeout(300);
  wm.setConnectTimeout(20);

  String ap = "Ruslana-" + cfg.roomId.substring(cfg.roomId.length() > 6 ? cfg.roomId.length() - 6 : 0);
  led(true);
  if (!wm.autoConnect(ap.c_str())) {
    Serial.println("Wi-Fi не настроен, перезагрузка");
    delay(1000);
    ESP.restart();
  }
  led(false);
  if (portalSaved) applyParams();

  WiFi.setSleep(false);   // меньше задержка и пропуски звука
  WiFi.setAutoReconnect(true);
  WiFi.setTxPower(WIFI_TX_POWER);
  WiFi.onEvent(onWifiEvent);
  int rssi = WiFi.RSSI();
  Serial.printf("Сигнал Wi-Fi: %d дБм — %s\n", rssi, rssi > -60 ? "отличный" : rssi > -70 ? "нормальный" :
                rssi > -78 ? "слабый, возможны обрывы" : "очень слабый — переставьте клиент или роутер");
  Serial.printf("Wi-Fi: %s, IP %s\n", WiFi.SSID().c_str(), WiFi.localIP().toString().c_str());

  // страница настройки в домашней сети: отдельная страница "Setup" с параметрами
  static const char* menu[] = {"param", "wifi", "info", "restart"};
  wm.setParamsPage(true);
  wm.setMenu(menu, 4);
  wm.setConfigPortalBlocking(false);
  wm.startWebPortal();
  Serial.printf("Настройки клиента: http://%s/  (кнопка Setup)\n", WiFi.localIP().toString().c_str());
}

void handleWebPortal() {
  wm.process();
  if (liveSaved) {
    liveSaved = false;
    applyParams();
    Serial.println("Настройки сохранены, перезагрузка");
    delay(500);
    ESP.restart();
  }
}

void checkResetButton() {
  static uint32_t pressedAt = 0;
  if (digitalRead(RESET_BUTTON) == LOW) {
    if (pressedAt == 0) pressedAt = millis();
    if (millis() - pressedAt > 5000) {
      Serial.println("Сброс настроек");
      for (int i = 0; i < 6; i++) { led(i % 2); delay(150); }
      prefs.begin(PREFS_NS, false);
      prefs.clear();
      prefs.end();
      WiFiManager wm;
      wm.resetSettings();
      ESP.restart();
    }
  } else {
    pressedAt = 0;
  }
}

// ---------------- I2S ----------------
// Микрофон: шина 0, 32-битные слоты, оба (L и R). Усилитель: шина 1, 16 бит, стерео.
// ESP-IDF 5/6 — драйвер i2s_std (каналы), ESP-IDF 4 — прежний driver/i2s.h; снаружи одинаково: micRead/ampWrite.

// Помехоустойчивость шины микрофона:
//  - SD подтягиваем к земле (так требует даташит INMP441: в чужом слоте выход микрофона отключён, и
//    «висящая» линия ловит наводки);
//  - тактовые линии — с минимальной силой выхода: фронты мягче, меньше «звона» на проводах,
//    из-за которого микрофон видит лишние такты и отдаёт битые отсчёты (щелчки).
static void micPinsQuiet() {
  gpio_pulldown_en((gpio_num_t)MIC_SD);
  gpio_set_drive_capability((gpio_num_t)MIC_SCK, GPIO_DRIVE_CAP_0);
  gpio_set_drive_capability((gpio_num_t)MIC_WS, GPIO_DRIVE_CAP_0);
}

// мягкие фронты на линиях усилителя: меньше помех соседним проводам микрофона
static void ampPinsQuiet() {
  gpio_set_drive_capability((gpio_num_t)AMP_BCLK, GPIO_DRIVE_CAP_0);
  gpio_set_drive_capability((gpio_num_t)AMP_LRC, GPIO_DRIVE_CAP_0);
  gpio_set_drive_capability((gpio_num_t)AMP_DIN, GPIO_DRIVE_CAP_0);
}

#if ESP_IDF_VERSION_MAJOR >= 5
static i2s_chan_handle_t micRx = nullptr, ampTx = nullptr;

void setupMic() {
  i2s_chan_config_t cc = I2S_CHANNEL_DEFAULT_CONFIG(MIC_PORT, I2S_ROLE_MASTER);
  cc.dma_desc_num = 8;
  cc.dma_frame_num = FRAME;
  ESP_ERROR_CHECK(i2s_new_channel(&cc, NULL, &micRx));
  i2s_std_config_t sc = {};
  sc.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SAMPLE_RATE);
  // читаем оба слота: пустой слот даёт тишину с редкими щелчками — живой выбирается автоматически,
  // а с двумя микрофонами (L/R) берутся оба
  sc.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_STEREO);
  sc.gpio_cfg.mclk = I2S_GPIO_UNUSED;
  sc.gpio_cfg.bclk = (gpio_num_t)MIC_SCK;
  sc.gpio_cfg.ws = (gpio_num_t)MIC_WS;
  sc.gpio_cfg.dout = I2S_GPIO_UNUSED;
  sc.gpio_cfg.din = (gpio_num_t)MIC_SD;
  ESP_ERROR_CHECK(i2s_channel_init_std_mode(micRx, &sc));
  ESP_ERROR_CHECK(i2s_channel_enable(micRx));
  micPinsQuiet();
}

void setupAmp() {
  i2s_chan_config_t cc = I2S_CHANNEL_DEFAULT_CONFIG(AMP_PORT, I2S_ROLE_MASTER);
  // небольшие буферы: задержка вывода известна точно (синхронизация музыки между комнатами)
  cc.dma_desc_num = AMP_DMA_BUFS;
  cc.dma_frame_num = BLOCK;
  cc.auto_clear = true;                            // при нехватке данных — тишина, а не треск
  ESP_ERROR_CHECK(i2s_new_channel(&cc, &ampTx, NULL));
  i2s_std_config_t sc = {};
  sc.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AMP_RATE);
  sc.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO);  // моно — в оба канала
  sc.gpio_cfg.mclk = I2S_GPIO_UNUSED;
  sc.gpio_cfg.bclk = (gpio_num_t)AMP_BCLK;
  sc.gpio_cfg.ws = (gpio_num_t)AMP_LRC;
  sc.gpio_cfg.dout = (gpio_num_t)AMP_DIN;
  sc.gpio_cfg.din = I2S_GPIO_UNUSED;
  ESP_ERROR_CHECK(i2s_channel_init_std_mode(ampTx, &sc));
  ESP_ERROR_CHECK(i2s_channel_enable(ampTx));      // буферы DMA пустые и чистятся сами — сразу тишина
  ampPinsQuiet();
}

static inline esp_err_t micRead(void* buf, size_t len, size_t* got, uint32_t timeoutMs) {
  return i2s_channel_read(micRx, buf, len, got, timeoutMs);
}

static inline void ampWrite(const void* buf, size_t len) {
  size_t written;
  i2s_channel_write(ampTx, buf, len, &written, portMAX_DELAY);
}
#else
// в ESP-IDF 4 поля DMA называются dma_buf_count/dma_buf_len
void setupMic() {
  i2s_config_t c = {};
  c.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX);
  c.sample_rate = SAMPLE_RATE;
  c.bits_per_sample = I2S_BITS_PER_SAMPLE_32BIT;
  // читаем оба слота: на ESP32 и ESP32-S3 «левый» канал старого драйвера оказывается разным слотом,
  // а пустой слот даёт тишину с редкими щелчками — живой выбирается автоматически
  c.channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT;
  c.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  c.intr_alloc_flags = 0;
  c.dma_buf_count = 8;
  c.dma_buf_len = FRAME;
  c.use_apll = false;
  ESP_ERROR_CHECK(i2s_driver_install(MIC_PORT, &c, 0, NULL));
  i2s_pin_config_t p = {};
  p.mck_io_num = I2S_PIN_NO_CHANGE;
  p.bck_io_num = MIC_SCK;
  p.ws_io_num = MIC_WS;
  p.data_out_num = I2S_PIN_NO_CHANGE;
  p.data_in_num = MIC_SD;
  ESP_ERROR_CHECK(i2s_set_pin(MIC_PORT, &p));
  micPinsQuiet();
}

void setupAmp() {
  i2s_config_t c = {};
  c.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_TX);
  c.sample_rate = AMP_RATE;
  c.bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT;
  c.channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT;   // моно дублируем в оба канала
  c.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  c.intr_alloc_flags = 0;
  c.dma_buf_count = AMP_DMA_BUFS;
  c.dma_buf_len = BLOCK;
  c.use_apll = false;
  c.tx_desc_auto_clear = true;
  ESP_ERROR_CHECK(i2s_driver_install(AMP_PORT, &c, 0, NULL));
  i2s_pin_config_t p = {};
  p.mck_io_num = I2S_PIN_NO_CHANGE;
  p.bck_io_num = AMP_BCLK;
  p.ws_io_num = AMP_LRC;
  p.data_out_num = AMP_DIN;
  p.data_in_num = I2S_PIN_NO_CHANGE;
  ESP_ERROR_CHECK(i2s_set_pin(AMP_PORT, &p));
  ampPinsQuiet();
  i2s_zero_dma_buffer(AMP_PORT);
}

static inline esp_err_t micRead(void* buf, size_t len, size_t* got, uint32_t timeoutMs) {
  return i2s_read(MIC_PORT, buf, len, got, pdMS_TO_TICKS(timeoutMs));
}

static inline void ampWrite(const void* buf, size_t len) {
  size_t written;
  i2s_write(AMP_PORT, buf, len, &written, portMAX_DELAY);
}
#endif

// ---------------- воспроизведение (отдельная задача) ----------------
// Каждые 11,6 мс — блок: ответ Русланы (из audioBuf) + музыка (из snapSched по расписанию) -> усилитель.
// Блок, записанный сейчас, зазвучит через AMP_DMA_BUFS буферов DMA — по этому времени выбирается музыка
// и по нему же эхоподавление сопоставляет микрофон с тем, что играет динамик.
void playerTask(void*) {
  static int16_t tts[BLOCK], mus[BLOCK * 2], out[BLOCK * 2];
  static int16_t ttsFifo[BLOCK * 2], ttsIn[512];
  static snap::Resampler ttsRes;  // голос Русланы (16–22 кГц моно) -> частота усилителя
  int ttsHave = 0;
  bool ttsReady = false;          // ответ накопил запас и играет
  bool active = false;            // усилитель включён, блоки идут
  uint32_t quietSince = 0, statsAt = 0;
  int64_t lastWriteUs = 0;
  float musGain = 0;              // текущее усиление музыки (плавно идёт к цели: без щелчков)
  for (;;) {
    bool music = snapSched.used() > 0;
    if (!playing && !music) {
      ttsReady = false;
      if (active && millis() - quietSince > AMP_HOLD_MS) {   // долгая тишина — выключаем усилитель
        ampEnable(false);
        active = false;
      }
      if (!active) {
        snapSched.checkFlush();
        vTaskDelay(pdMS_TO_TICKS(5));
        continue;
      }
    }
    if (!active) {
      active = true;
      quietSince = millis();
      ampEnable(true);
      // PAM8403 выходит из выключения (плавный старт без щелчка), ЦАП снимает приглушение: звук в это время
      // не слышен — ждём, иначе пропадает начало ответа («да тебя видеть» вместо «Рада тебя видеть»)
      if (AMP_SD >= 0) vTaskDelay(pdMS_TO_TICKS(AMP_WARMUP_MS));
      lastWriteUs = esp_timer_get_time();
    }

    // ответ Русланы: пересчитываем в частоту усилителя
    memset(tts, 0, sizeof(tts));
    int nt = 0;
    if (playing && ttsStopped) {
      // «стоп» от сервера: выбрасываем всё, что накоплено, и заканчиваем ответ (музыка продолжается)
      while (xStreamBufferReceive(audioBuf, ttsIn, sizeof(ttsIn), 0) > 0) {
      }
      ttsHave = 0;
      ttsReady = false;
      playEndMs = millis();
      playing = false;
      led(false);
      continue;
    }
    if (playing) {
      size_t avail = xStreamBufferBytesAvailable(audioBuf);
      if (!ttsReady && (avail >= (size_t)pendingRate * 2 * 150 / 1000 || ttsEnded)) {   // запас 150 мс
        ttsReady = true;
        ttsRes.setup(pendingRate, 1, AMP_RATE, 1);
        ttsHave = 0;
      }
      if (ttsReady) {
        while (ttsHave < BLOCK) {
          size_t bytes = xStreamBufferBytesAvailable(audioBuf);
          if (bytes < 2) break;
          int space = BLOCK * 2 - ttsHave;
          int want = (int)((int64_t)(space - 2) * pendingRate / AMP_RATE);
          if (want < 1) break;
          if (want > (int)(sizeof(ttsIn) / 2)) want = sizeof(ttsIn) / 2;
          if ((size_t)want * 2 > bytes) want = bytes / 2;
          int got = xStreamBufferReceive(audioBuf, ttsIn, want * 2, 0) / 2;
          if (got <= 0) break;
          ttsHave += ttsRes.process(ttsIn, got, ttsFifo + ttsHave, space);
        }
        if (ttsHave >= BLOCK || (ttsEnded && ttsHave > 0)) {
          nt = ttsHave < BLOCK ? ttsHave : BLOCK;
          memcpy(tts, ttsFifo, nt * 2);
          memmove(ttsFifo, ttsFifo + nt, (ttsHave - nt) * 2);
          ttsHave -= nt;
        } else if (ttsEnded && ttsHave == 0 && xStreamBufferIsEmpty(audioBuf)) {
          playEndMs = millis();
          playing = false;
          ttsReady = false;
          led(false);
        } else if (!music) {
          vTaskDelay(pdMS_TO_TICKS(2));    // ждём звук ответа; без музыки блоки писать незачем
          continue;
        }
      } else if (!music) {
        vTaskDelay(pdMS_TO_TICKS(2));
        continue;
      }
    }

    // музыка
    int nm = 0;
    int64_t outAt = lastWriteUs + (int64_t)AMP_DMA_BUFS * BLOCK * 1000000 / AMP_RATE;
    if (snapFormatOk && snapTime.ready()) {
      nm = snap::fillBlock(snapSched, mus, BLOCK, outAt, syncStats);
    } else {
      memset(mus, 0, sizeof(mus));
      snapSched.checkFlush();
    }

    // громкость: голос — volumePct, музыка — громкость комнаты в snapserver; пока Руслана слушает и отвечает — тише
    int vol = volumePct * VOLUME_LIMIT_PCT / 100;
    int32_t kt = vol * vol;                       // квадратичная шкала, 0..10000
    float target = 0;
    if (!snapMuted) {
      float mv = snapVolume * VOLUME_LIMIT_PCT / 100.0f;
      target = mv * mv / 10000.0f;
    }
    if (playing || millis() < wakeUntil) target *= (MUSIC_DUCK_PCT / 100.0f) * (MUSIC_DUCK_PCT / 100.0f);
    float g0 = musGain, g1 = musGain + (target - musGain) * 0.25f;   // ~50 мс до новой громкости
    if (fabsf(g1 - target) < 0.0005f) g1 = target;
    musGain = g1;
    for (int i = 0; i < BLOCK; i++) {
      float g = g0 + (g1 - g0) * i / BLOCK;
      int32_t t = (int32_t)tts[i] * kt / 10000;
      int32_t l, r;
      if (AMP_CH == 2) {
        l = t + (int32_t)(mus[2 * i] * g);
        r = t + (int32_t)(mus[2 * i + 1] * g);
      } else {
        l = r = t + (int32_t)(mus[i] * g);
      }
      out[2 * i] = (int16_t)constrain(l, -32768, 32767);
      out[2 * i + 1] = (int16_t)constrain(r, -32768, 32767);
    }
#if MIC_AEC
    micproc::refWrite(out, BLOCK, AMP_RATE, outAt);   // опорный сигнал для эхоподавления
#endif
    ampWrite(out, sizeof(out));
    lastWriteUs = esp_timer_get_time();           // очередь DMA снова полна: следующий блок — через AMP_DMA_BUFS
    if (nt > 0 || (nm > 0 && target > 0)) quietSince = millis();
    if (nm > 0 && target > 0) musicHeardAt = millis();

    if (nm > 0 && millis() - statsAt > 60000) {
      statsAt = millis();
      Serial.printf("Музыка: расхождение %.1f мс, поправок %u, пропущено %u кадров, громкость %d%s\n",
                    syncStats.lastErrUs / 1000.0f, (unsigned)syncStats.adjusts, (unsigned)syncStats.skipped,
                    (int)snapVolume, snapMuted ? " (выкл)" : "");
    }
  }
}

// ---------------- Snapcast (отдельная задача на ядре 0) ----------------
int64_t snapRxUs = 0;

void onSnapMessage(const snap::Header& h, const uint8_t* p, uint32_t len) {
  switch (h.type) {
    case snap::kServerSettings: {
      snap::Settings st;
      st.bufferMs = snapBufferMs; st.latencyMs = snapLatencyMs; st.volume = snapVolume; st.muted = snapMuted;
      if (snap::parseServerSettings(p, len, st)) {
        if (st.volume != snapVolume || st.muted != snapMuted)
          Serial.printf("Музыка: громкость %d%s\n", st.volume, st.muted ? " (выкл)" : "");
        snapBufferMs = st.bufferMs; snapLatencyMs = st.latencyMs;
        snapVolume = constrain(st.volume, 0, 100); snapMuted = st.muted;
      }
      break;
    }
    case snap::kCodecHeader: {
      char codec[16];
      snap::Format f;
      bool ok = snap::parseCodecHeader(p, len, codec, sizeof(codec), f);
      snapSched.requestFlush();                   // новый поток (Руслана переключила линию)
      snapFormatOk = false;
      if (ok && f.channels <= 2 && f.rate >= 8000 && f.rate <= 48000) {
        snapRes.setup(f.rate, f.channels, AMP_RATE, AMP_CH);
        snapFormatOk = true;
        Serial.printf("Музыка: поток %s %u Гц, каналов %u -> %d Гц, %s\n", codec, (unsigned)f.rate, (unsigned)f.channels, AMP_RATE,
                      AMP_CH == 2 ? "стерео" : "моно");
      } else {
        Serial.printf("Музыка: формат %s %u Гц %u бит не поддерживается — нужен pcm 44100:16:2 (snapserver.conf)\n",
                      codec, (unsigned)f.rate, (unsigned)f.bits);
      }
      break;
    }
    case snap::kTime: {
      if (len < 8) break;
      int64_t latency = (int64_t)(int32_t)snap::rd32(p) * 1000000 + (int32_t)snap::rd32(p + 4);
      snapTime.onTimeReply(latency, (int64_t)h.sentSec * 1000000 + h.sentUsec, snapRxUs);
      break;
    }
    case snap::kWireChunk: {
      if (!snapFormatOk || !snapTime.ready()) break;
      int64_t ts;
      const uint8_t* d;
      uint32_t dl;
      if (!snap::parseWireChunk(p, len, ts, d, dl)) break;
      static int16_t conv[2400 * 2];             // 20 мс 48 кГц -> 44,1 кГц стерео с запасом
      uint32_t n = snapRes.process((const int16_t*)d, dl / 2 / snapRes.inCh, conv, 2400);
      int64_t playAt = snapTime.serverToLocal(ts) + (int64_t)(snapBufferMs - snapLatencyMs) * 1000;
      static uint32_t fullLogged = 0;
      if (!snapSched.push(conv, n, playAt) && millis() - fullLogged > 10000) {
        fullLogged = millis();
        Serial.println("Музыка: очередь полна — кусок пропущен");
      }
      break;
    }
    default:
      break;
  }
}

void snapSendHello() {
  JsonDocument doc;
  doc["Arch"] = "xtensa";
  doc["ClientName"] = "RuslanaClient";
  doc["HostName"] = cfg.roomName;
  doc["ID"] = cfg.roomId;                  // ID комнаты: по нему Руслана узнаёт, где играет музыка
  doc["Instance"] = 1;
  doc["MAC"] = WiFi.macAddress();
  doc["OS"] = ESP.getChipModel();
  doc["SnapStreamProtocolVersion"] = 2;
  doc["Version"] = "0.31.0";
  String js;
  serializeJson(doc, js);
  static uint8_t buf[600];
  if (js.length() > sizeof(buf) - 40) return;
  int n = snap::buildHello(buf, 0, esp_timer_get_time(), js.c_str());
  snapSock.write(buf, n);
}

void snapTask(void*) {
  static uint8_t rx[2048];
  uint8_t tx[64];
  uint16_t msgId = 1;
  uint32_t nextTry = 0, lastTimeReq = 0, failures = 0;
  for (;;) {
    if (otaActive) {                       // идёт обновление: сеть и память — ему
      if (snapSock.connected()) snapSock.stop();
      snapConnected = false;
      snapFormatOk = false;
      snapSched.requestFlush();
      vTaskDelay(pdMS_TO_TICKS(200));
      continue;
    }
    if (WiFi.status() != WL_CONNECTED || snapHost.isEmpty()) {
      vTaskDelay(pdMS_TO_TICKS(500));
      continue;
    }
    if (!snapSock.connected()) {
      if (snapConnected) {
        snapConnected = false;
        snapFormatOk = false;
        snapSched.requestFlush();
        Serial.println("Музыка: связь с snapserver потеряна");
      }
      if ((int32_t)(millis() - nextTry) < 0) {
        vTaskDelay(pdMS_TO_TICKS(200));
        continue;
      }
      if (!snapSock.connect(snapHost.c_str(), SNAP_PORT, 3000)) {
        failures++;
        if (failures == 1)
          Serial.printf("Музыка: нет snapserver на %s:%d — музыки в этой комнате не будет (пробую снова)\n",
                        snapHost.c_str(), SNAP_PORT);
        nextTry = millis() + min<uint32_t>(30000, 3000 * failures);
        continue;
      }
      failures = 0;
      snapSock.setNoDelay(true);
      snapParser->reset();
      snapTime.reset();
      snapSched.requestFlush();
      snapSendHello();
      snapConnected = true;
      lastTimeReq = 0;
      Serial.printf("Музыка: подключено к snapserver %s:%d\n", snapHost.c_str(), SNAP_PORT);
    }
    // синхронизация часов: сначала часто, потом раз в секунду
    if (millis() - lastTimeReq >= (uint32_t)(snapTime.count < 10 ? 100 : 1000)) {
      lastTimeReq = millis();
      int n = snap::buildTime(tx, msgId++, esp_timer_get_time());
      snapSock.write(tx, n);
    }
    int avail = snapSock.available();
    if (avail <= 0) {
      vTaskDelay(1);                       // 1 мс: время получения ответа на Time нужно точно
      continue;
    }
    int n = snapSock.read(rx, min(avail, (int)sizeof(rx)));
    snapRxUs = esp_timer_get_time();
    if (n > 0) snapParser->feed(rx, n, onSnapMessage);
  }
}

bool setupSnap() {
  // очередь музыки и сборщик сообщений — в PSRAM, если есть
  uint32_t frames = (uint32_t)AMP_RATE * SNAP_RING_MS / 1000;
  uint32_t caps = psramFound() ? MALLOC_CAP_SPIRAM : MALLOC_CAP_8BIT;
  int16_t* ring = (int16_t*)heap_caps_malloc(frames * 2 * AMP_CH, caps);
  void* pm = heap_caps_malloc(sizeof(snap::Parser), caps);
  if (!ring || !pm) {
    Serial.println("!! Не хватило памяти под музыку — клиент работает без неё");
    if (ring) heap_caps_free(ring);
    if (pm) heap_caps_free(pm);
    return false;
  }
  snapParser = new (pm) snap::Parser();
  snapSched.init(ring, frames, AMP_CH, AMP_RATE);
  xTaskCreatePinnedToCore(snapTask, "snap", 6144, NULL, 3, NULL, 0);
  return true;
}

// ---------------- WebSocket ----------------
void fillMicState(JsonDocument& doc) {
  doc["gain"] = roundf(cfg.micGainDb * 10) / 10;
  doc["vad"] = cfg.vadLevel;
  doc["hang"] = cfg.hangMs;
  doc["agc"] = cfg.agc;
  doc["agc_max"] = cfg.agcMaxDb;
  doc["barge"] = cfg.barge;
  doc["hpf"] = cfg.hpf;
#if MIC_AEC
  if (micproc::ready) {
    doc["aec"] = cfg.aec;
    doc["ns"] = cfg.ns;
    doc["ns_asr"] = cfg.nsAsr;
    doc["ns_level"] = cfg.nsLevel;
    doc["aec_hq"] = cfg.aecHq;
    doc["aec_hq_on"] = micproc::aecHq;     // точный режим запустился (или не хватило памяти)
    if (micproc::echoMs > -999) {
      doc["echo_ms"] = roundf(micproc::echoMs * 10) / 10;
      doc["echo_corr"] = roundf(micproc::echoCorr * 100) / 100;
    }
  }
#endif
#if WAKE_WORD
  if (wakeword::ready) {
    doc["wake"] = cfg.wake;
    doc["wake_cut"] = wakeword::cutoffPct;
    doc["wake_word"] = WAKE_MODEL_WORD;
  }
#endif
}

void sendHello() {
  JsonDocument doc;
  doc["type"] = "hello";
  doc["room"] = cfg.roomId;
  doc["name"] = cfg.roomName;
  doc["token"] = cfg.token;
  doc["rate"] = SAMPLE_RATE;
  doc["fw"] = FW_BUILD;
  doc["volume"] = (int)volumePct;
  doc["rssi"] = WiFi.RSSI();                 // для лога сервера: качество связи и причина перезагрузки
  doc["reset"] = resetReasonText;
  doc["drops"] = (uint32_t)wifiDrops;
  doc["chip"] = ESP.getChipModel();
  doc["psram"] = (uint32_t)(ESP.getPsramSize() / 1024);
  doc["mic_slot"] = micSlot;
  doc["mics"] = dualMic ? 2 : 1;
  JsonArray caps = doc["caps"].to<JsonArray>();   // что умеет прошивка: сервер покажет нужные настройки
  caps.add("config");
  caps.add("meter");
  caps.add("agc");
  caps.add("ota");                         // обновление прошивки через сервер
  caps.add("barge");                       // «стоп» во время ответа: {"type":"stop"} и настройка barge
  doc["target"] = FW_TARGET;
  if (snapParser) caps.add("snap");        // музыка через Snapcast: сервер шлёт голос на 22050 Гц
#if MIC_AEC
  if (micproc::ready) caps.add("aec");     // эхо- и шумоподавление: переключатели в веб-интерфейсе
  if (micproc::ready) caps.add("dsp");     // 3.9: шумоподавление только для детектора, сила NS, точный AEC, задержка эха
#endif
#if WAKE_WORD
  if (wakeword::ready) caps.add("wake");   // слово активации на клиенте: звук приходит только после него
#endif
  fillMicState(doc);
  String s;
  serializeJson(doc, s);
  ws.sendTXT(s);
}


void sendMicState() {
  JsonDocument doc;
  doc["type"] = "state";
  fillMicState(doc);
  String s;
  serializeJson(doc, s);
  ws.sendTXT(s);
}

// настройки микрофона с сервера (веб-интерфейс): применяются сразу, без перезагрузки
void applyServerConfig(JsonDocument& doc) {
  if (doc["gain"].is<float>()) setGain(doc["gain"].as<float>());
  if (doc["vad"].is<int>()) cfg.vadLevel = constrain(doc["vad"].as<int>(), 30, 5000);
  if (doc["hang"].is<int>()) cfg.hangMs = constrain(doc["hang"].as<int>(), 300, 3000);
  if (doc["agc"].is<bool>()) cfg.agc = doc["agc"].as<bool>();
  if (doc["agc_max"].is<int>()) cfg.agcMaxDb = constrain(doc["agc_max"].as<int>(), 0, 30);
  if (doc["aec"].is<bool>()) cfg.aec = doc["aec"].as<bool>();
  if (doc["ns"].is<bool>()) cfg.ns = doc["ns"].as<bool>();
  if (doc["barge"].is<bool>()) cfg.barge = doc["barge"].as<bool>();
  if (doc["hpf"].is<bool>()) cfg.hpf = doc["hpf"].as<bool>();
  if (doc["ns_asr"].is<bool>()) cfg.nsAsr = doc["ns_asr"].as<bool>();
  if (doc["ns_level"].is<int>()) {
    cfg.nsLevel = constrain(doc["ns_level"].as<int>(), 0, 2);
#if MIC_AEC
    micproc::nsWant = cfg.nsLevel;          // задача микрофона пересоздаст шумоподавление сама
#endif
  }
  bool reboot = false;
  if (doc["aec_hq"].is<bool>() && doc["aec_hq"].as<bool>() != cfg.aecHq) {
    cfg.aecHq = doc["aec_hq"].as<bool>();
    reboot = true;                          // фильтр эхоподавления создаётся при запуске
  }
#if WAKE_WORD
  if (doc["wake"].is<bool>()) cfg.wake = doc["wake"].as<bool>();
  if (doc["wake_cut"].is<int>()) {
    cfg.wakeCut = constrain(doc["wake_cut"].as<int>(), 30, 99);
    wakeword::cutoffPct = cfg.wakeCut;
  }
  if (wakeword::ready)
    Serial.printf("Настройки с сервера: слово активации %s, порог %d%%\n", cfg.wake ? "вкл" : "выкл (вся речь — на сервер)",
                  wakeword::cutoffPct);
#endif
  if (cfg.agc && cfg.micGainDb > cfg.agcMaxDb) setGain(cfg.agcMaxDb);
  saveSettings();
  Serial.printf("Настройки с сервера: эхоподавление %s, шумоподавление %s\n", cfg.aec ? "вкл" : "выкл",
                cfg.ns ? "вкл" : "выкл");
  Serial.printf("Настройки с сервера: усиление %.1f дБ%s, порог %d, пауза %d мс\n", cfg.micGainDb,
                cfg.agc ? " (авто)" : "", cfg.vadLevel, cfg.hangMs);
  Serial.printf("Настройки с сервера: фильтр снизу %s, шумоподавление %d%s, эхоподавление %s\n", cfg.hpf ? "вкл" : "выкл",
                cfg.nsLevel, cfg.nsAsr ? " (и для сервера)" : " (только для детектора)", cfg.aecHq ? "точное" : "лёгкое");
  sendMicState();
  if (reboot) {
    Serial.println("Режим эхоподавления изменён — перезагрузка");
    delay(300);
    ESP.restart();
  }
}

void sendMeter(float level) {
  char buf[192];
  float echo = -1000;
#if MIC_AEC
  echo = micproc::echoMs;
#endif
  snprintf(buf, sizeof(buf), "{\"type\":\"meter\",\"level\":%d,\"noise\":%d,\"gain\":%.1f,\"speech\":%s,\"dsp\":%d%s",
           (int)level, (int)noiseFloor, cfg.micGainDb, inSpeech ? "true" : "false", (int)dspPct, echo > -999 ? "" : "}");
  if (echo > -999) {
    size_t n = strlen(buf);
    snprintf(buf + n, sizeof(buf) - n, ",\"echo\":%.1f}", echo);
  }
  ws.sendTXT(buf);
}

void sendVad(bool start, uint32_t level) {
  char buf[64];
  if (start) snprintf(buf, sizeof(buf), "{\"type\":\"vad\",\"state\":\"start\"%s}", wakeHeard ? ",\"wake\":true" : "");
  else snprintf(buf, sizeof(buf), "{\"type\":\"vad\",\"state\":\"end\",\"level\":%u}", (unsigned)level);
  ws.sendTXT(buf);
}

void onText(uint8_t* payload, size_t length) {
  JsonDocument doc;
  if (deserializeJson(doc, payload, length)) return;
  const char* t = doc["type"] | "";
  if (!strcmp(t, "tts_start")) {
    if (!playing) xStreamBufferReset(audioBuf);
    pendingRate = doc["rate"] | 22050;
    ttsEnded = false;
    ttsStopped = false;
    playing = true;
    led(true);
  } else if (!strcmp(t, "tts_end")) {
    ttsEnded = true;
  } else if (!strcmp(t, "stop")) {
    // «стоп»: задача воспроизведения выбросит недоигранное и замолчит (буфер — её, здесь не трогаем)
    if (playing) {
      ttsStopped = true;
      ttsEnded = true;
      Serial.println("Сервер: стоп — прерываю ответ");
    }
    wakeUntil = 0;
    wakeAfterPlay = false;
  } else if (!strcmp(t, "wake")) {
    // сервер ждёт команду (сказали только «Руслана») или продолжение разговора (игра, вопрос)
    if (wakeMode() && playing) wakeAfterPlay = true;   // слушать начнём, когда договорим ответ
    wakeUntil = millis() + WAKE_LISTEN_MS;
    led(true);
  } else if (!strcmp(t, "idle")) {
    wakeUntil = 0;
    wakeAfterPlay = false;
    if (!playing) led(false);
  } else if (!strcmp(t, "volume") || !strcmp(t, "welcome")) {
    int v = doc[!strcmp(t, "volume") ? "value" : "volume"] | (int)volumePct;
    if (!strcmp(t, "volume")) {
      volumePct = constrain(v, 0, 100);
      saveVolume();
    }
    Serial.printf("Сервер: %s, громкость %d\n", t, (int)volumePct);
    if (!strcmp(t, "welcome")) confirmFirmware();
  } else if (!strcmp(t, "config")) {
    applyServerConfig(doc);
  } else if (!strcmp(t, "meter")) {
    meterOn = doc["enable"] | false;          // сервер включает индикатор, пока открыта страница
  } else if (!strcmp(t, "ota")) {
    otaUrl = (const char*)(doc["url"] | "");
    otaMd5 = (const char*)(doc["md5"] | "");
    otaSize = doc["size"] | 0;
    if (otaUrl.length() && !otaActive) otaRequested = true;   // само обновление — в loop(), не здесь
    Serial.printf("Сервер: обновить прошивку до %s\n", (const char*)(doc["version"] | "?"));
  } else if (!strcmp(t, "error")) {
    Serial.printf("Ошибка от сервера: %s\n", (const char*)(doc["message"] | ""));
  }
}

void onWsEvent(WStype_t type, uint8_t* payload, size_t length) {
  switch (type) {
    case WStype_CONNECTED:
      wsConnected = true;
      Serial.println("Подключено к серверу Русланы");
      sendHello();
      break;
    case WStype_DISCONNECTED:
      if (wsConnected) Serial.println("Отключено от сервера");
      wsConnected = false;
      inSpeech = false;
      meterOn = false;
      break;
    case WStype_TEXT:
      onText(payload, length);
      break;
    case WStype_BIN:
      if (playing && !ttsStopped) {
        // если буфер полон — ждём: TCP притормозит сервер, и звук не потеряется
        // сервер шлёт звук в темпе воспроизведения, поэтому буфер не переполняется;
        // долго не ждём, чтобы не перестать отвечать на пинги и не потерять соединение
        if (xStreamBufferSend(audioBuf, payload, length, pdMS_TO_TICKS(100)) < length)
          Serial.println("Буфер звука переполнен — кусок ответа пропущен");
      }
      break;
    default:
      break;
  }
}

String resolveServer() {
  String host = cfg.server;
  if (host.endsWith(".local")) {
    String name = host.substring(0, host.length() - 6);
    IPAddress ip = MDNS.queryHost((char*)name.c_str(), 3000);
    if (ip[0] != 0) return ip.toString();
    Serial.printf("Не удалось найти %s через mDNS\n", host.c_str());
  }
  return host;
}

void setupWebSocket() {
  String host = resolveServer();
  snapHost = host;                       // snapserver — на той же приставке
  Serial.printf("Сервер: ws://%s:%u/  комната: %s (%s)\n", host.c_str(), cfg.port,
                cfg.roomName.c_str(), cfg.roomId.c_str());
  ws.begin(host.c_str(), cfg.port, "/");
  ws.onEvent(onWsEvent);
  ws.setReconnectInterval(3000);
  ws.enableHeartbeat(15000, 3000, 2);
}

// ---------------- микрофон и детектор речи ----------------
void flushPacket() {
  if (packetFrames > 0 && wsConnected) {
    ws.sendBIN((uint8_t*)packet, packetFrames * FRAME * sizeof(int16_t));
  }
  packetFrames = 0;
}

void queueFrame(const int16_t* f) {
  memcpy(packet + packetFrames * FRAME, f, FRAME * sizeof(int16_t));
  if (++packetFrames >= FRAMES_PER_PACKET) flushPacket();
}

// Автоусиление: после фразы сдвигаем усиление к цели. Посреди фразы не трогаем (мешает распознаванию),
// короткие щелчки не учитываем, шум не поднимаем выше порога, при перегрузке снижаем сразу.
void agcUpdate(uint32_t level) {
  if (!cfg.agc || level == 0) return;
  if (speechMs < 400 || voicedCount < 10) return;             // щелчок, хлопок, стук — не повод менять
  float before = cfg.micGainDb;
  float step;
  if (level > AGC_CLIP_LEVEL || (clipFrames >= AGC_CLIP_FRAMES && level > AGC_TARGET)) {
    step = -AGC_STEP_MAX_DB;                                  // речь с искажениями — вниз без раздумий
  } else {
    float err = 20.0f * log10f((float)AGC_TARGET / (float)level);
    // вверх — быстрее (тихую речь важнее не пропустить), вниз — осторожнее
    step = constrain(err > 0 ? err / 2.0f : err / 3.0f, -AGC_STEP_MAX_DB, AGC_STEP_MAX_DB);
    if (fabsf(step) < 0.5f) return;                           // и так хорошо
  }
  float target = before + step;
  if (step > 0) {
    // потолок по шуму: порог речи = шум × VAD_START_RATIO должен остаться заметно ниже уровня речи,
    // иначе тихую речь перестанет быть слышно на фоне шума
    float noiseCeil = before + 20.0f * log10f((float)AGC_NOISE_MAX / max(noiseFloor, 1.0f));
    target = min(target, max(noiseCeil, before));
    target = min(target, (float)cfg.agcMaxDb);
  }
  target = constrain(target, (float)AGC_MIN_DB, 30.0f);
  if (fabsf(target - before) < 0.1f) return;
  setGain(target);
  noiseFloor *= powf(10.0f, (target - before) / 20.0f);       // шум в новом масштабе
  gainDirty = true;
  Serial.printf("Автоусиление: %.1f -> %.1f дБ (уровень фразы %u, цель %d)\n", before, target, (unsigned)level, AGC_TARGET);
}

void endSpeech() {
  flushPacket();
  // уровень фразы — по кадрам с голосом: паузы между словами и хвост тишины его не занижают
  uint32_t level = voicedCount ? (uint32_t)(voicedSum / voicedCount)
                               : (levelCount ? (uint32_t)(levelSum / levelCount) : 0);
  if (wsConnected) sendVad(false, level);
  // для настройки чувствительности: хорошая речь — уровень 1500–5000, шум — в разы меньше порога
  Serial.printf("Фраза %.1f с: уровень речи %u, шум %.0f, порог %d, усиление %.1f дБ%s, убрано щелчков %u\n",
                speechMs / 1000.0f, (unsigned)level, noiseFloor, cfg.vadLevel, cfg.micGainDb, cfg.agc ? " (авто)" : "",
                (unsigned)glitchCount);
  glitchCount = 0;
  if (!speechWithMusic) agcUpdate(level);   // поверх музыки уровень фразы ничего не говорит о голосе
  speechWithMusic = false;
  inSpeech = false;
  loudFrames = 0;
  if (wakeMode()) wakeUntil = 0;           // команда сказана: дальше снова ждём слово (или «wake» от сервера)
  wakeHeard = false;
  if (millis() > wakeUntil) led(false);
}

// Какой слот I2S живой. У микрофона даже в тишине есть собственный шум — соседние отсчёты почти всегда различаются;
// пустой слот стоит на месте (0 / -1) и изредка даёт выбросы на всю шкалу. Считаем долю «живых» отсчётов (0..1).
void trackMicSlot() {
  if (MIC_SLOT >= 0) return;                         // слот задан вручную в config.h
  for (int ch = 0; ch < 2; ch++) {
    float acc = 0;
    int32_t prev = micRaw[ch] >> 8;
    for (int i = 1; i < FRAME; i++) {
      int32_t cur = micRaw[2 * i + ch] >> 8;
      int32_t d = cur - prev;
      if (d < 0) d = -d;
      if (d > 0 && d < (1 << 20)) acc += 1;    // «живой» отсчёт; выбросы почти на всю шкалу не считаем
      prev = cur;
    }
    slotActivity[ch] += acc / FRAME;
  }
  if (++slotFrames < 50) return;                     // оцениваем по секунде звука
  for (int ch = 0; ch < 2; ch++) slotAlive[ch] = slotActivity[ch] / 50 > 0.3f;   // живой микрофон: >30% отсчётов
#if MIC_COUNT >= 2
  static int dualVotes = 0;
  bool both = slotAlive[0] && slotAlive[1] && micproc::dualReady;
  dualVotes = both == dualMic ? 0 : dualVotes + 1;
  if (dualVotes >= 2 || (slotFrames == 50 && !dualMic && both && dualVotes > 0)) {
    dualMic = both;
    dualVotes = 0;
    noiseFloor = 150;
    Serial.printf("Микрофоны: %s (живых отсчётов: %.0f%% / %.0f%%)\n",
                  dualMic ? "два — решётка ESP-SR" : "работает один",
                  slotActivity[0] * 2, slotActivity[1] * 2);
  }
#endif
  int other = 1 - micSlot;
  bool switchIt = slotActivity[other] > slotActivity[micSlot] * 3 + 1;   // в сумме за 50 кадров
  slotVotes = switchIt ? slotVotes + 1 : 0;
  static bool reported = false;
  if (!reported || slotVotes >= 2) {
    if (slotVotes >= 2 || (!reported && switchIt)) { micSlot = other; slotVotes = 0; noiseFloor = 150; }
    Serial.printf("Микрофон: слот %d (живых отсчётов: %.0f%% / %.0f%%)%s\n", micSlot, slotActivity[0] * 2,
                  slotActivity[1] * 2, max(slotActivity[0], slotActivity[1]) / 50 < 0.1f
                  ? " — оба слота молчат: проверьте провода SD/WS/SCK и питание микрофона" : "");
    reported = true;
  }
  slotActivity[0] = slotActivity[1] = 0;
  slotFrames = 0;
}

// Одиночные сбои шины I2S: изредка отсчёт (или два подряд) читается с ошибкой в старших битах — на записи это
// щелчок на всю шкалу. Отсчёт заменяется медианой пяти соседних, если отскочил от неё в 16 раз дальше среднего
// шага сигнала в этом кадре: речь (даже громкая и с шипящими) так не прыгает, сбой — один-два отсчёта на фоне
// плавного сигнала. Порог следует за громкостью, поэтому громкую речь фильтр не трогает. Задержка — 2 отсчёта.

static int32_t median5(int32_t a, int32_t b, int32_t c, int32_t d, int32_t e) {
  int32_t v[5] = {a, b, c, d, e};
  for (int i = 1; i < 5; i++) {                      // вставками: 5 чисел
    int32_t k = v[i];
    int j = i - 1;
    while (j >= 0 && v[j] > k) { v[j + 1] = v[j]; j--; }
    v[j + 1] = k;
  }
  return v[2];
}

int deglitch(int slot, int32_t* out) {
  int32_t ext[FRAME + 4];
  memcpy(ext, glitchTail[slot], sizeof(glitchTail[slot]));
  for (int i = 0; i < FRAME; i++) ext[i + 4] = micRaw[2 * i + slot] >> 8;
  int fixed = 0;
  int64_t steps = 0;
  for (int i = 1; i < FRAME + 4; i++) steps += abs(ext[i] - ext[i - 1]);
  int64_t thr = max((int64_t)GLITCH_MIN, steps * GLITCH_RATIO / (FRAME + 3));
  // меньше этого (≈300 на выходе при текущем усилении) отскок не считается сбоем — это обычный шум
  int32_t minDev = (int32_t)(300.0f * 256.0f / max(micGain, 0.1f));
  // выход i соответствует ext[i + 2]: у каждого отсчёта есть по два соседа с каждой стороны
  for (int i = 0; i < FRAME; i++) {
    int32_t x = ext[i + 2];
    int32_t m = median5(ext[i], ext[i + 1], x, ext[i + 3], ext[i + 4]);
    int32_t dev = abs(x - m);
    bool bad = (int64_t)dev > thr;                   // сбой на всю шкалу
    if (!bad && dev > minDev) {
      // битый отсчёт посреди речи: соседи меняются плавно, а он один отскочил в разы дальше их шага
      int32_t s1 = abs(ext[i + 1] - ext[i + 3]), s2 = abs(ext[i + 1] - ext[i]), s3 = abs(ext[i + 4] - ext[i + 3]);
      int32_t smooth = max(max(s1, s2), max(s3, (int32_t)1));
      bad = dev > 4 * smooth;
    }
    if (bad) { x = m; ext[i + 2] = m; fixed++; }
    out[i] = x;
  }
  memcpy(glitchTail[slot], ext + FRAME, sizeof(glitchTail[slot]));
  return fixed;
}

// 24 бита -> 16 бит с усилением, без постоянной составляющей. Возвращает число отсчётов с перегрузкой.
int toPcm16(const int32_t* clean, int slot, int16_t* out) {
  int clipped = 0;
  for (int i = 0; i < FRAME; i++) {
    float x = (float)clean[i] * (micGain / 256.0f);
    float y = x - hpPrevX[slot] + 0.995f * hpPrevY[slot];
    hpPrevX[slot] = x;
    hpPrevY[slot] = y;
    if (cfg.hpf) {                             // фильтр снизу HPF_HZ (транспонированная форма II)
      float z = hpB0 * y + hpZ1[slot];
      hpZ1[slot] = hpB1 * y - hpA1 * z + hpZ2[slot];
      hpZ2[slot] = hpB2 * y - hpA2 * z;
      y = z;
    }
    int32_t s = (int32_t)y;
    if (s > 32767) { s = 32767; clipped++; }
    if (s < -32768) { s = -32768; clipped++; }
    out[i] = (int16_t)s;
  }
  return clipped;
}

// ---------------- захват микрофона (отдельная задача) ----------------
// Чтение I2S и очистка звука (два микрофона, эхо, шум) идут в своей задаче и складывают готовые кадры в кольцо,
// а loop() забирает их: слово активации, начало и конец речи, отправка. Если отправка по Wi-Fi застряла
// (повторы пакетов, слабый сигнал), звук ждёт в кольце (до нескольких секунд), а не теряется в переполненном
// буфере DMA — раньше так пропадали слова посреди фразы.
static MicFrame* micRing = nullptr;
static uint32_t micRingSize = 0;
static volatile uint32_t micHead = 0, micTail = 0;    // пишет задача захвата / читает loop()
static volatile uint32_t micOverruns = 0;
static SemaphoreHandle_t micSem = nullptr;

// Один кадр 20 мс: чтение, очистка, уровень. false — кадра нет (таймаут чтения).
bool captureFrame(MicFrame& out) {
  static int16_t frameA[FRAME];
  size_t bytesRead = 0;
  if (micRead(micRaw, sizeof(micRaw), &bytesRead, 100) != ESP_OK) return false;
  if (bytesRead < sizeof(micRaw)) return false;
  int64_t busyFrom = esp_timer_get_time();
#if MIC_AEC
  micproc::noteFrame(FRAME, busyFrom);   // время кадра — для сопоставления с динамиком
#endif
  trackMicSlot();

  // 24-битные отсчёты живого слота (или обоих) + убираем одиночные сбои шины I2S (щелчки)
  int32_t clean[FRAME];
  int slotA = dualMic ? 0 : micSlot;
  int glitches = deglitch(slotA, clean);
  int clipped = toPcm16(clean, slotA, frameA);
  if (dualMic) {
    glitches += deglitch(1, clean);
    clipped += toPcm16(clean, 1, frameB);
  }
  if (glitches) glitchCount += glitches;

  const int16_t* vad = frameA;            // по нему — уровень (детектор речи, автоусиление) и слово активации
#if MIC_AEC
#if MIC_COUNT >= 2
  if (dualMic) {
    // два микрофона: эхоподавление на каждом, разделение источников, выбор лучшего канала
    if (!micproc::processDual(frameA, frameB, FRAME, cfg.aec, frameA)) memset(frameA, 0, sizeof(frameA));
  } else
#endif
  // эхоподавление: музыка и голос своего динамика
  micproc::process(frameA, FRAME, cfg.aec);
  // шумоподавление: детектору речи и слову активации — всегда (если включено), серверу — по настройке ns_asr
  if (cfg.ns && micproc::ready) {
    micproc::nsRun(frameA, out.vad, FRAME);
    if (cfg.nsAsr) memcpy(frameA, out.vad, sizeof(frameA));
  } else {
    memcpy(out.vad, frameA, sizeof(frameA));
  }
  vad = out.vad;
#elif defined(CONFIG_IDF_TARGET_ESP32S3)
  memcpy(out.vad, frameA, sizeof(frameA));  // S3 без эхоподавления: слово активации — по тому же звуку
#endif
  uint64_t sq = 0;
  for (int i = 0; i < FRAME; i++) sq += (int64_t)vad[i] * vad[i];
  memcpy(out.pcm, frameA, sizeof(frameA));
  out.rms = sqrtf((float)sq / FRAME);
  out.clipped = clipped > 32767 ? 32767 : clipped;
  // нагрузка: доля времени кадра, занятая обработкой (среднее за секунду)
  static int64_t busySum = 0;
  static int busyFrames = 0;
  busySum += esp_timer_get_time() - busyFrom;
  if (++busyFrames >= 50) {
    dspPct = (int)(busySum * 100 / (50 * 20000));
    busySum = 0;
    busyFrames = 0;
  }
  return true;
}

void micTask(void*) {
  static MicFrame f;
  for (;;) {
    if (!captureFrame(f)) continue;
    uint32_t h = micHead;
    if (h - micTail >= micRingSize) {      // loop() стоит дольше, чем вмещает кольцо: этот кадр теряем
      micOverruns++;
      continue;
    }
    micRing[h % micRingSize] = f;
    __atomic_store_n(&micHead, h + 1, __ATOMIC_RELEASE);
    xSemaphoreGive(micSem);
  }
}

void startMicTask() {
  // кольцо: в PSRAM — 5 с, без неё — 1 с
  micRingSize = psramFound() ? 250 : 50;
  if (psramFound()) micRing = (MicFrame*)heap_caps_malloc(sizeof(MicFrame) * micRingSize, MALLOC_CAP_SPIRAM);
  if (!micRing) {
    micRingSize = 50;
    micRing = (MicFrame*)heap_caps_malloc(sizeof(MicFrame) * micRingSize, MALLOC_CAP_8BIT);
  }
  micSem = xSemaphoreCreateCounting(micRingSize, 0);
  // ядро 1, приоритет выше loop() (1), ниже воспроизведения (5): очистка звука не ждёт Wi-Fi
  xTaskCreatePinnedToCore(micTask, "mic", 12288, NULL, 4, NULL, 1);
}

void handleFrame(float rms, int clipped);

// Забрать готовые кадры микрофона: ждём первый до 20 мс (это и есть ритм loop()), остальные — сколько накопилось
// (после задержки Wi-Fi), но не больше 25 за раз, чтобы ws.loop() не ждал.
void processMic() {
  if (!micSem || xSemaphoreTake(micSem, pdMS_TO_TICKS(20)) != pdTRUE) return;
  for (int n = 0; n < 25; n++) {
    if (n > 0 && xSemaphoreTake(micSem, 0) != pdTRUE) break;
    uint32_t t = micTail;
    if (t == __atomic_load_n(&micHead, __ATOMIC_ACQUIRE)) break;
    const MicFrame& f = micRing[t % micRingSize];
    memcpy(frame16, f.pcm, sizeof(frame16));
#if defined(CONFIG_IDF_TARGET_ESP32S3)
    memcpy(frameVad, f.vad, sizeof(frameVad));
#else
    memcpy(frameVad, f.pcm, sizeof(frameVad));
#endif
    float rms = f.rms;
    int clipped = f.clipped;
    micTail = t + 1;
    handleFrame(rms, clipped);
  }
  static uint32_t reported = 0;
  if (micOverruns != reported) {
    Serial.printf("Микрофон: пропущено кадров %u (отправка по Wi-Fi задерживалась больше %u мс)\n",
                  (unsigned)(micOverruns - reported), (unsigned)(micRingSize * 20));
    reported = micOverruns;
  }
}

// Кадр микрофона (в frame16): слово активации, начало и конец речи, отправка
void handleFrame(float rms, int clipped) {
  bool ttsNow = playing || millis() - playEndMs < MIC_MUTE_AFTER_TTS_MS;
  bool muted = ttsNow && !cfg.barge;
  if (!muted && rms > meterPeak) meterPeak = rms;

  // пока звучит ответ (и чуть после) — микрофон не слушаем, иначе Руслана услышит саму себя.
  // С настройкой barge слушаем: сервер ищет в этой речи только «стоп» (остальное отбрасывает)
  if (muted) {
    if (inSpeech) endSpeech();
    prerollCount = 0;
    return;
  }

  if (!wsConnected) return;

  if (wakeAfterPlay && !ttsNow) {
    // сервер ждёт продолжения разговора, а мы как раз договорили ответ: слушаем без слова активации
    wakeAfterPlay = false;
    wakeUntil = millis() + WAKE_LISTEN_MS;
    led(true);
  }
#if WAKE_WORD
  if (wakeMode() && !inSpeech && millis() >= wakeUntil) {
    if (wakeUntil) {                       // ждали команду, но её не сказали
      wakeUntil = 0;
      led(false);
    }
    if (wakeword::feed(frameVad, FRAME)) {     // слово — по звуку после шумоподавления, как до 3.9
      wakeword::peak = 0;
      wakeUntil = millis() + WAKE_LISTEN_MS;
      led(true);
      // само слово на сервер не уходит, но то, что сказано сразу после него (пока модель решала), — да:
      // оставляем в предзаписи звук после последней паузы (≥ 40 мс тише порога речи)
      memcpy(preroll[prerollHead], frame16, sizeof(frame16));
      prerollLevel[prerollHead] = rms;
      prerollHead = (prerollHead + 1) % PREROLL_FRAMES;
      if (prerollCount < PREROLL_FRAMES) prerollCount++;
      float thr = max(noiseFloor * VAD_START_RATIO, (float)cfg.vadLevel);
      int maxBack = min(prerollCount, WAKE_KEEP_MS / 20);
      int keep = min(prerollCount, WAKE_KEEP_NOGAP_MS / 20);
      int quiet = 0, loud = 0;
      bool trailing = true;
      for (int k = 0; k < maxBack; k++) {  // k = 0 — самый свежий кадр
        float lv = prerollLevel[(prerollHead - 1 - k + PREROLL_FRAMES) % PREROLL_FRAMES];
        if (trailing && lv > thr) loud++;
        else trailing = false;
        if (lv < thr * 0.6f) {
          if (++quiet >= 2) { keep = k; break; }  // пауза: всё, что после неё, — уже команда
        } else {
          quiet = 0;
        }
      }
      prerollCount = keep;
      loudFrames = min(loud, VAD_START_FRAMES - 1);  // говорят прямо сейчас — речь начнётся со следующего кадра
      Serial.printf("Слово «%s» — слушаю команду (сохранено %d мс после слова)\n", WAKE_MODEL_WORD, keep * 20);
      ws.sendTXT("{\"type\":\"wake_word\"}");
      return;
    }
  }
#endif

  if (!inSpeech) {
    static uint32_t lastNoiseLog = 0;
    if (millis() - lastNoiseLog > 30000) {
      lastNoiseLog = millis();
      Serial.printf("Тишина: шум %.0f, речь начнётся с уровня %.0f; Wi-Fi %d дБм, обрывов %u\n", noiseFloor,
                    max(noiseFloor * VAD_START_RATIO, (float)cfg.vadLevel), WiFi.RSSI(), (unsigned)wifiDrops);
#if WAKE_WORD
      if (wakeMode()) {
        // насколько близко модель подходила к слову за эти 30 с: помогает выбрать порог
        Serial.printf("Слово активации: максимум %.0f%% при пороге %d%%, модель %.1f мс\n", wakeword::peak * 100,
                      wakeword::cutoffPct, wakeword::invokes ? wakeword::invokeUs / 1000.0f / wakeword::invokes : 0.0f);
        wakeword::peak = 0;
        wakeword::invokeUs = wakeword::invokes = 0;
      }
#endif
    }
    // фоновый шум медленно подстраивается; пока играет музыка, она и есть фон — следуем за ней в обе стороны
    bool musicNow = millis() - musicHeardAt < 600;
    bool ttsEcho = ttsNow && !(MIC_AEC && cfg.aec);   // голос своего динамика без эхоподавления — тоже фон
    if (musicNow || ttsEcho) noiseFloor = 0.95f * noiseFloor + 0.05f * rms;
    else if (rms < noiseFloor * 2.0f || noiseFloor < 50) noiseFloor = 0.97f * noiseFloor + 0.03f * rms;
    if (noiseFloor < 30) noiseFloor = 30;

    memcpy(preroll[prerollHead], frame16, sizeof(frame16));
    prerollLevel[prerollHead] = rms;
    prerollHead = (prerollHead + 1) % PREROLL_FRAMES;
    if (prerollCount < PREROLL_FRAMES) prerollCount++;

    // с эхоподавлением музыка в микрофоне почти не слышна — порог обычный
    bool echoLeft = musicNow && !(MIC_AEC && cfg.aec);
    float ratio = ttsEcho ? BARGE_VAD_RATIO : (echoLeft ? MUSIC_VAD_RATIO : VAD_START_RATIO);
    float threshold = max(noiseFloor * ratio, (float)cfg.vadLevel);
    loudFrames = (rms > threshold) ? loudFrames + 1 : 0;
    // со словом активации речь отправляется, только пока ждём команду (после слова или «wake» от сервера)
    bool listening = !wakeMode() || millis() < wakeUntil || ttsNow;   // во время ответа — ради «стоп»
    if (loudFrames >= VAD_START_FRAMES && listening) {
      inSpeech = true;
      wakeHeard = wakeMode() && !ttsNow;   // «стоп» во время ответа — без слова: сервер поймёт и так
      speechWithMusic = musicNow || ttsNow;
      silenceMs = 0;
      speechMs = 0;
      levelSum = 0;
      levelCount = 0;
      clipFrames = 0;
      voicedSum = 0;
      voicedCount = 0;
      packetFrames = 0;
      sendVad(true, 0);
      // отправляем звук, записанный до начала речи (включая текущий кадр)
      int start = (prerollHead - prerollCount + PREROLL_FRAMES) % PREROLL_FRAMES;
      for (int i = 0; i < prerollCount; i++) queueFrame(preroll[(start + i) % PREROLL_FRAMES]);
      prerollCount = 0;
    }
    return;
  }

  // идёт речь
  if (millis() - musicHeardAt < 600 || playing) speechWithMusic = true;
  queueFrame(frame16);
  speechMs += 20;
  levelSum += (uint32_t)rms;
  levelCount++;
  if (clipped > 4) clipFrames++;
  if (rms < max(noiseFloor * 2.0f, (float)cfg.vadLevel * 0.6f)) {
    silenceMs += 20;
  } else {
    silenceMs = 0;
    voicedSum += (uint32_t)rms;
    voicedCount++;
  }
  // после одного «Руслана» (без слова активации на клиенте) ждём команду вдвое дольше
  uint32_t hang = (!wakeMode() && millis() < wakeUntil) ? cfg.hangMs * 2 : cfg.hangMs;
  if (silenceMs >= hang || speechMs >= VAD_MAX_MS) endSpeech();
}

// ---------------- обновление прошивки через сервер ----------------
void sendOtaState(const char* state, int pct, const char* msg) {
  if (!wsConnected) return;
  JsonDocument doc;
  doc["type"] = "ota";
  doc["state"] = state;
  doc["pct"] = pct;
  doc["msg"] = msg;
  String s;
  serializeJson(doc, s);
  ws.sendTXT(s);
  ws.loop();
}

void otaFail(const char* msg) {
  Serial.printf("Обновление не удалось: %s\n", msg);
  sendOtaState("error", 0, msg);
  otaActive = false;
}

// Скачать прошивку с сервера и записать во второй раздел. Старая остаётся — если новая не заработает, откат.
// Связь оборвалась посреди загрузки — докачиваем с того же места (HTTP Range), до 5 попыток.
void runOta() {
  otaRequested = false;
  otaActive = true;
  playing = false;                         // ответ и музыку — потом
  Serial.printf("Обновление прошивки: %s (%u КБ)\n", otaUrl.c_str(), (unsigned)(otaSize / 1024));
  sendOtaState("start", 0, "");
  delay(300);                              // задача Snapcast отпускает сеть
  static uint8_t buf[4096];
  int len = otaSize, got = 0, lastPct = -1;
  bool begun = false;
  char why[64] = "";
  for (int attempt = 0; attempt < 6 && (!begun || got < len); attempt++) {
    if (attempt) {
      Serial.printf("Обновление: связь прервалась на %d%% (%s) — докачиваю, попытка %d\n",
                    len > 0 ? (int)((int64_t)got * 100 / len) : 0, why, attempt + 1);
      delay(1000);
    }
    HTTPClient http;
    http.setTimeout(15000);
    if (!http.begin(otaUrl)) { snprintf(why, sizeof(why), "неверный адрес"); break; }
    if (got > 0) {
      char range[32];
      snprintf(range, sizeof(range), "bytes=%d-", got);
      http.addHeader("Range", range);
    }
    int code = http.GET();
    if (got > 0 && code != 206) {          // сервер не умеет докачку: заново нельзя — Update уже записан частично
      http.end();
      snprintf(why, sizeof(why), "сервер не умеет докачку (%d)", code);
      break;
    }
    if (got == 0 && code != 200) {
      http.end();
      snprintf(why, sizeof(why), "сервер ответил %d", code);
      if (code > 0) break;                 // ошибка сервера — повторять бесполезно; нет связи (код < 0) — повторим
      continue;
    }
    if (!begun) {
      int sz = http.getSize();
      if (sz > 0) len = sz;
      if (len <= 0) { http.end(); snprintf(why, sizeof(why), "неизвестен размер"); break; }
      if (!Update.begin(len)) { http.end(); snprintf(why, sizeof(why), "%s", Update.errorString()); break; }
      if (otaMd5.length() == 32) Update.setMD5(otaMd5.c_str());
      begun = true;
    }
    WiFiClient* st = http.getStreamPtr();
    uint32_t lastData = millis();
    while (got < len) {
      int avail = st->available();
      if (avail <= 0) {
        if (!http.connected()) { snprintf(why, sizeof(why), "сервер закрыл соединение"); break; }
        if (millis() - lastData > 15000) { snprintf(why, sizeof(why), "нет данных 15 с"); break; }
        ws.loop();
        delay(5);
        continue;
      }
      int n = st->readBytes(buf, min(avail, (int)sizeof(buf)));
      if (n <= 0) continue;
      if (Update.write(buf, n) != (size_t)n) {
        http.end();
        Update.abort();
        return otaFail(Update.errorString());
      }
      got += n;
      lastData = millis();
      int pct = (int)((int64_t)got * 100 / len);
      if (pct / 5 != lastPct / 5) {
        lastPct = pct;
        sendOtaState("download", pct, "");
        Serial.printf("Обновление: %d%%\n", pct);
      }
    }
    http.end();
  }
  if (!begun || got < len) {
    if (begun) Update.abort();
    char m[96];
    snprintf(m, sizeof(m), "обрыв связи на %d%%: %s", len > 0 ? (int)((int64_t)got * 100 / len) : 0, why);
    return otaFail(m);
  }
  if (!Update.end(true)) return otaFail(Update.errorString());   // в том числе неверная контрольная сумма
  Serial.println("Прошивка записана, перезагрузка");
  sendOtaState("done", 100, "");
  delay(500);
  ESP.restart();
}

// Новая прошивка проверяется «в деле»: загрузчик держит её на испытании, пока она не подтвердит себя.
// Подтверждение — первое приветствие сервера. Перезагрузка до этого (сбой) — загрузчик сам вернёт прежнюю.
extern "C" bool verifyRollbackLater() { return true; }

void checkPendingFirmware() {
  const esp_partition_t* running = esp_ota_get_running_partition();
  esp_ota_img_states_t state;
  if (running && esp_ota_get_state_partition(running, &state) == ESP_OK && state == ESP_OTA_IMG_PENDING_VERIFY) {
    otaPendingVerify = true;
    Serial.println("Новая прошивка: жду связи с сервером, иначе через 3 минуты откат на прежнюю");
  }
}

void confirmFirmware() {
  if (!otaPendingVerify) return;
  otaPendingVerify = false;
  esp_ota_mark_app_valid_cancel_rollback();
  Serial.println("Новая прошивка подтверждена");
}

// ---------------- setup / loop ----------------
void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.printf("\nКлиент Русланы %s\n", FW_BUILD);
  if (LED_PIN >= 0) pinMode(LED_PIN, OUTPUT);
  if (AMP_SD >= 0) pinMode(AMP_SD, OUTPUT);
  ampEnable(false);
  pinMode(RESET_BUTTON, INPUT_PULLUP);

  resetReasonText = describeResetReason();
  Serial.printf("Причина запуска: %s\n", resetReasonText.c_str());
  if (esp_reset_reason() == ESP_RST_BROWNOUT)
    Serial.println("!! Просела линия питания. Нужен блок питания 5 В от 1 А и конденсатор 470–1000 мкФ у усилителя");
  Serial.printf("Прошивка: %s\n", FW_TAG);
  checkPendingFirmware();
  loadSettings();
  setupWifi();

  String host = "ruslana-" + cfg.roomId;
  MDNS.begin(host.c_str());
  ArduinoOTA.setHostname(host.c_str());
  if (cfg.token.length()) ArduinoOTA.setPassword(cfg.token.c_str());
  ArduinoOTA.onStart([]() { ws.disconnect(); });
  ArduinoOTA.begin();

  Serial.printf("Чип %s, PSRAM %u КБ, свободно ОЗУ %u КБ\n", ESP.getChipModel(),
                (unsigned)(ESP.getPsramSize() / 1024), (unsigned)(ESP.getFreeHeap() / 1024));
  // буфер ответа: в PSRAM, если она есть (S3 N16R8), иначе во внутренней памяти
  static StaticStreamBuffer_t audioBufCtl;
  uint8_t* storage = nullptr;
  if (psramFound()) storage = (uint8_t*)heap_caps_malloc(AUDIO_BUF_BYTES + 1, MALLOC_CAP_SPIRAM);
  if (!storage) storage = (uint8_t*)heap_caps_malloc(AUDIO_BUF_BYTES + 1, MALLOC_CAP_8BIT);
  if (storage) audioBuf = xStreamBufferCreateStatic(AUDIO_BUF_BYTES, 1, storage, &audioBufCtl);
  if (!audioBuf) Serial.println("!! Не хватило памяти под буфер звука");
  hpfInit();
  setupMic();
  setupAmp();
#if MIC_AEC
  if (psramFound() && micproc::init(cfg.nsLevel, cfg.aecHq, cfg.echoDelayUs))
    Serial.printf("Эхо- и шумоподавление готово (кусок %d отсчётов, %s, сдвиг эха %d мкс): %s / %s\n", micproc::chunk,
                  micproc::aecHq ? "точное" : "лёгкое", (int)cfg.echoDelayUs, cfg.aec ? "вкл" : "выкл",
                  cfg.ns ? "вкл" : "выкл");
  else
    Serial.println("!! Эхоподавление не запустилось (нужна PSRAM) — микрофон без него");
#if MIC_COUNT >= 2
  {
    // защита: если запуск решётки однажды уронил клиента, больше не пробуем (пока не прошьют заново)
    prefs.begin(PREFS_NS, false);
    if (prefs.getString("afe_fw", "") != FW_BUILD) {     // новая прошивка — пробуем снова
      prefs.putString("afe_fw", FW_BUILD);
      prefs.putBool("afe_try", false);
    }
    bool crashed = prefs.getBool("afe_try", false);
    if (!crashed && micproc::ready) {
      prefs.putBool("afe_try", true);
      prefs.end();
      bool ok = micproc::initDual(cfg.aec);
      prefs.begin(PREFS_NS, false);
      prefs.putBool("afe_try", false);
      Serial.println(ok ? "Решётка из двух микрофонов готова (ESP-SR AFE)" : "!! Решётка не запустилась — один микрофон");
    } else if (crashed) {
      Serial.println("!! Решётка микрофонов в прошлый раз уронила клиента — работаю с одним (до новой прошивки)");
    }
    prefs.end();
  }
#endif
#endif
#if WAKE_WORD
  {
    const char* err = wakeword::init();
    if (cfg.wakeCut) wakeword::cutoffPct = cfg.wakeCut;
    if (err) Serial.printf("!! Слово активации не запустилось: %s — вся речь идёт на сервер, как в обычной прошивке\n", err);
    else Serial.printf("Слово активации «%s» готово: порог %d%%, %s\n", WAKE_MODEL_WORD, wakeword::cutoffPct,
                       cfg.wake ? "включено" : "выключено в веб-интерфейсе");
  }
#endif
  xTaskCreatePinnedToCore(playerTask, "player", 4096, NULL, 5, NULL, 1);
  startMicTask();

  setupWebSocket();
#if SNAP_ENABLED
  setupSnap();
#endif
}

void loop() {
  ws.loop();
  if (otaRequested) runOta();
  if (otaPendingVerify && millis() > OTA_CONFIRM_MS) {
    Serial.println("Новая прошивка не связалась с сервером — откат на прежнюю");
    esp_ota_mark_app_invalid_rollback_and_reboot();
  }
  ArduinoOTA.handle();
  handleWebPortal();
  checkResetButton();
  processMic();      // ждёт кадр микрофона до 20 мс — это и есть ритм цикла
  if (meterOn && wsConnected && millis() - meterSentAt >= METER_INTERVAL_MS) {
    meterSentAt = millis();
    sendMeter(meterPeak);
    meterPeak = 0;
  }
#if MIC_AEC
  if (micproc::echoChanged) {                // нашли задержку эха — запомнить и показать в веб-интерфейсе
    micproc::echoChanged = false;
    cfg.echoDelayUs = (int32_t)micproc::autoDelayUs;
    Serial.printf("Эхо приходит через %.1f мс — сдвиг опорного сигнала %d мкс\n", micproc::echoMs, (int)cfg.echoDelayUs);
    saveSettings();
    if (wsConnected) sendMicState();
  }
#endif
  // подобранное автоусиление сохраняем нечасто — флеш-память не любит частую запись
  if (gainDirty && !inSpeech && millis() - gainSavedAt > AGC_SAVE_MS) {
    saveSettings();
    if (wsConnected) sendMicState();
  }
  // Wi-Fi пропал: пробуем переподключиться каждые 5 с, через 2 минуты — перезагрузка
  static uint32_t wifiLostAt = 0, lastReconnect = 0;
  if (WiFi.status() != WL_CONNECTED) {
    if (!wifiLostAt) wifiLostAt = millis();
    if (millis() - lastReconnect > 5000) {
      lastReconnect = millis();
      WiFi.reconnect();
    }
    if (millis() - wifiLostAt > 120000) ESP.restart();
  } else {
    wifiLostAt = 0;
  }
}
