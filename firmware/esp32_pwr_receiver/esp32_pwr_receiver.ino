/**
 * =========================================================
 * CFarm Power Watchdog — Receiver (WiFi/UDP, standalone)
 * Version: 1.0.0
 *
 * Bộ NHẬN báo động mất điện 24V, ghép cặp với transmitter
 * esp32_pwr_watchdog v1.0.0 (LAN/UDP, .189 → .188:8123).
 * KHÔNG MQTT / KHÔNG local server — chuỗi báo động khép kín
 * trong LAN, sống cả khi server/Internet chết. Chỉ inventory.
 *
 * ── PHẦN CỨNG ──────────────────────────────────────────────
 *   ESP32 38P (WiFi, KHÔNG W5500):
 *     Còi 12VDC ACTIVE → MOSFET/NPN driver:
 *       GPIO 25 ─[R 220Ω]─ Gate/Base; Source/Emitter → GND;
 *       Drain/Collector → cực (−) còi; cực (+) còi → +12V;
 *       diode 1N4007 ngược song song còi; GND 12V CHUNG GND ESP32.
 *       (Còi passive cần PWM — bản này chỉ hỗ trợ còi ACTIVE.)
 *     Nút nhấn: GPIO 33 ─ nút ─ GND (INPUT_PULLUP nội).
 *     LED onboard: GPIO 2.
 *   Nguồn: ESP32 USB 5V + adapter 12V cho còi.
 *   ⚠ Receiver + router WiFi NÊN có UPS/power bank — đây là
 *     người canh cuối cùng; chết cùng đợt mất điện = không ai kêu.
 *
 * ── WIRE PROTOCOL (nhận UDP 8123) ──────────────────────────
 *   Sự kiện:  PWRWATCH2026;DEV=PWR01;CH=1;STATE=LOST;SEQ=12
 *   Heartbeat (10s): PWRWATCH2026;DEV=PWR01;HB;OK=15;SEQ=14
 *     OK = bitmask 4 kênh (bit i = kênh i+1 OK; 15 = cả 4).
 *
 * ── HỢP ĐỒNG VỚI TRANSMITTER (4 điều khoản, đủ cả) ─────────
 *   1. Im lặng > 30s (3 chu kỳ HB) → "monitor DEAD". Đây là
 *      lớp bảo vệ CHÍNH: TX chết hẳn/hết pin/đứt cáp/switch
 *      chết không tự báo được — SỰ IM LẶNG là tín hiệu.
 *   2. Còi LATCH đến khi người bấm nút — KHÔNG tự clear khi
 *      gói OK kế tiếp tới (mất điện chập chờn). Điều kiện đã
 *      hồi phục vẫn kêu tới khi người xác nhận; sự kiện xấu
 *      MỚI sau khi silence → re-latch.
 *   3. Phân biệt "kênh X LOST" (beep ngắt quãng 400/400ms)
 *      vs "monitor DEAD / mất WiFi" (kêu liên tục).
 *   4. SEQ reset = TX reboot → resync, KHÔNG báo lỗi.
 *      Dedup (DEV, SEQ): 3 bản sao LOST chung SEQ = 1 sự kiện.
 *      Gói seq cũ hơn (UDP reorder, seq > 5) → bỏ qua, không
 *      xử lý lại trạng thái cũ đè trạng thái mới.
 *
 * ── CƠ CẤU ─────────────────────────────────────────────────
 *   - Bảng đa monitor PWR01..PWR0n (MAX_DEVICES=8), thêm TX
 *     mới không phải sửa firmware.
 *   - HB là NGUỒN SỰ THẬT: mask HB ghi đè trạng thái kênh →
 *     tự lành trong ≤10s nếu rơi cả 3 bản sao event.
 *   - WiFi: IP tĩnh .188 (reserve DHCP trên router),
 *     setSleep(false) — modem sleep đánh rơi UDP, TX gửi mù
 *     không retry HB nên receiver phải luôn thức.
 *   - Mất WiFi > 30s → còi kêu TẠI CHỖ (receiver mù mạng =
 *     mù TX), reconnect non-blocking 5s/lần, không churn.
 *   - Boot 30s không nghe gói nào → báo động "NO MONITOR".
 *   - Nút: nhấn thả = SILENCE (tắt latch, giữ trạng thái);
 *     nhấn giữ 3s = TEST còi (còi chết im lặng cũng là điểm mù).
 *   - LED: nháy chậm 1s = OK · nháy nhanh 200ms = LOST ·
 *     sáng đứng = DEAD/mất WiFi/chưa nghe monitor.
 *   - WDT phần cứng 30s (core 3.x: esp_task_wdt_reconfigure).
 * =========================================================
 */

#include <WiFi.h>
#include <WiFiUdp.h>
#include <esp_task_wdt.h>

// ==================== CẤU HÌNH ====================

const char* TOKEN = "PWRWATCH2026";

// Danh tính — mother generator trên server thay DEVICE_CODE
const char* DEVICE_CODE      = "PWR-RX01";
const char* DEVICE_TYPE      = "pwr_receiver";
const char* FIRMWARE_VERSION = "1.0.0";

const char* WIFI_SSID     = "Dat Lim";
const char* WIFI_PASSWORD = "hoilamgi";

// IP tĩnh — PHẢI reserve DHCP trên router, không để trùng cấp
IPAddress DEVICE_IP(192, 168, 1, 188);
IPAddress GATEWAY(192, 168, 1, 1);
IPAddress SUBNET(255, 255, 255, 0);
IPAddress DNS_SERVER(192, 168, 1, 1);

const uint16_t UDP_PORT = 8123;

// Chân phần cứng
#define BUZZER_PIN 25   // qua R 220Ω vào Gate MOSFET / Base NPN
#define BUTTON_PIN 33   // nút → GND, INPUT_PULLUP
#define LED_PIN    2    // LED onboard

// Thời gian (ms)
const uint32_t DEAD_MAN_MS        = 30000;  // 3 chu kỳ HB 10s
const uint32_t WIFI_LOSS_ALARM_MS = 30000;
const uint32_t BOOT_GRACE_MS      = 30000;  // boot không nghe gì → báo
const uint32_t WIFI_RETRY_MS      = 5000;   // reconnect non-blocking
const uint32_t BUTTON_DEBOUNCE_MS = 50;
const uint32_t BUTTON_HOLD_MS     = 3000;   // giữ 3s = test còi
const uint32_t BEEP_ON_MS         = 400;    // pattern CH_LOST
const uint32_t BEEP_OFF_MS        = 400;
const uint32_t WDT_TIMEOUT_S      = 30;

const uint8_t MAX_DEVICES = 8;

// ==================== BIẾN HỆ THỐNG ====================

WiFiUDP udp;

struct Monitor {
  bool used = false;
  char dev[12] = {0};
  unsigned long lastSeen = 0;
  uint32_t lastSeq = 0;
  bool seqInit = false;
  uint8_t okMask = 15;      // bit i = kênh i+1 OK
  bool maskInit = false;
  bool dead = false;        // dead-man đã nổ
};
Monitor mons[MAX_DEVICES];

bool bootHeard = false;         // đã nghe gói hợp lệ nào chưa
bool bootNoMonitor = false;     // hết grace mà chưa nghe gì
unsigned long bootStart = 0;

bool alarmLatched = false;      // điều khoản 2: chỉ nút mới tắt
bool wifiAlarm = false;
unsigned long wifiDownSince = 0;
unsigned long lastWifiRetry = 0;

// Nút nhấn
bool btnStable = HIGH;          // INPUT_PULLUP: thả = HIGH
bool btnLastReading = HIGH;
unsigned long btnLastChange = 0;
unsigned long btnPressedAt = 0;
bool btnHoldFired = false;

char rxBuf[256];

// ==================== TIỆN ÍCH ====================

// Lấy giá trị số sau "KEY=" trong chuỗi; -1 nếu không có
long fieldInt(const char* s, const char* key) {
  const char* p = strstr(s, key);
  if (!p) return -1;
  p += strlen(key);
  if (*p != '=') return -1;
  return strtol(p + 1, nullptr, 10);
}

// Lấy chuỗi sau "DEV=" vào out (tối đa outLen-1)
bool fieldStr(const char* s, const char* key, char* out, size_t outLen) {
  const char* p = strstr(s, key);
  if (!p) return false;
  p += strlen(key);
  if (*p != '=') return false;
  size_t i = 0;
  while (p[i] && p[i] != ';' && i < outLen - 1) { out[i] = p[i]; i++; }
  out[i] = '\0';
  return i > 0;
}

Monitor* findOrAllocMonitor(const char* dev) {
  for (uint8_t i = 0; i < MAX_DEVICES; i++) {
    if (mons[i].used && strcmp(mons[i].dev, dev) == 0) return &mons[i];
  }
  for (uint8_t i = 0; i < MAX_DEVICES; i++) {
    if (!mons[i].used) {
      mons[i].used = true;
      strncpy(mons[i].dev, dev, sizeof(mons[i].dev) - 1);
      mons[i].dev[sizeof(mons[i].dev) - 1] = '\0';
      mons[i].lastSeen = millis();
      Serial.printf("MONITOR NEW: %s (slot %u)\n", dev, i);
      return &mons[i];
    }
  }
  Serial.printf("MONITOR TABLE FULL — bo qua %s\n", dev);
  return nullptr;
}

// Sự kiện xấu MỚI → latch (điều khoản 2). Gọi ở MỌI đường
// phát hiện xấu: event LOST, HB lộ kênh mất, dead-man, WiFi.
void latchAlarm(const char* reason) {
  if (!alarmLatched) {
    alarmLatched = true;
    Serial.printf("ALARM LATCH: %s\n", reason);
  }
}

// ==================== XỬ LÝ GÓI TIN ====================

void applyChannel(Monitor* m, uint8_t chIdx, bool ok, const char* src) {
  if (!m->maskInit) { m->okMask = 15; m->maskInit = true; }
  uint8_t bit = (1 << chIdx);
  bool wasOk = (m->okMask & bit) != 0;
  if (ok == wasOk) return;                 // không đổi → không báo
  if (ok) m->okMask |= bit; else m->okMask &= ~bit;
  if (!ok) {
    char reason[64];
    snprintf(reason, sizeof(reason), "%s CH%u LOST (%s)", m->dev, chIdx + 1, src);
    latchAlarm(reason);
    Serial.printf("EVENT: %s\n", reason);
  } else {
    Serial.printf("RECOVER: %s CH%u OK (%s) — latch GIỮ tới khi bấm nút\n",
                  m->dev, chIdx + 1, src);
  }
}

void handlePacket(const char* pkt, unsigned long now) {
  if (strncmp(pkt, TOKEN, strlen(TOKEN)) != 0) return;  // gói lạc

  char dev[12];
  if (!fieldStr(pkt, "DEV", dev, sizeof(dev))) return;
  long seqL = fieldInt(pkt, "SEQ");
  if (seqL < 0) return;
  uint32_t seq = (uint32_t)seqL;

  Monitor* m = findOrAllocMonitor(dev);
  if (!m) return;

  bootHeard = true;
  m->lastSeen = now;
  if (m->dead) {
    m->dead = false;
    Serial.printf("MONITOR BACK: %s (het dead-man)\n", dev);
  }

  // ── Điều khoản 4: SEQ ──
  if (m->seqInit) {
    if (seq == m->lastSeq) return;         // bản sao LOST → dedup
    if (seq < m->lastSeq) {
      if (seq <= 5) {
        // TX vừa reboot (SEQ reset về 0, full-state 4 event + HB đầu)
        Serial.printf("REBOOT RESYNC: %s seq %lu → %lu — không báo lỗi\n",
                      dev, (unsigned long)m->lastSeq, (unsigned long)seq);
        m->maskInit = false;               // dựng lại trạng thái từ gói mới
        m->okMask = 15;
      } else {
        // Gói cũ tới trễ (UDP reorder) — bỏ, không đè trạng thái mới
        Serial.printf("STALE PKT IGNORE: %s seq %lu < %lu\n",
                      dev, (unsigned long)seq, (unsigned long)m->lastSeq);
        return;
      }
    }
  }
  m->lastSeq = seq;
  m->seqInit = true;

  if (strstr(pkt, ";HB")) {
    long okL = fieldInt(pkt, "OK");
    if (okL < 0 || okL > 15) {
      Serial.printf("HB BAD MASK: %s OK=%ld\n", dev, okL);
      return;
    }
    uint8_t newMask = (uint8_t)okL;
    if (m->maskInit && newMask != m->okMask) {
      // HB là nguồn sự thật — lộ kênh mất mà event bị rơi
      for (uint8_t i = 0; i < 4; i++) {
        bool wasOk = (m->okMask & (1 << i)) != 0;
        bool nowOk = (newMask & (1 << i)) != 0;
        if (wasOk && !nowOk) {
          char reason[64];
          snprintf(reason, sizeof(reason), "%s CH%u LOST (HB mask — event rơi?)",
                   dev, i + 1);
          latchAlarm(reason);
          Serial.printf("EVENT: %s\n", reason);
        } else if (!wasOk && nowOk) {
          Serial.printf("RECOVER: %s CH%u OK (HB mask)\n", dev, i + 1);
        }
      }
    }
    m->okMask = newMask;
    m->maskInit = true;
    Serial.printf("HB: %s OK=%u seq=%lu%s\n", dev, newMask,
                  (unsigned long)seq, m->dead ? " (dead cleared)" : "");
  } else {
    long chL = fieldInt(pkt, "CH");
    if (chL < 1 || chL > 4) {
      Serial.printf("EVENT BAD CH: %s CH=%ld\n", dev, chL);
      return;
    }
    bool ok = (strstr(pkt, "STATE=OK") != nullptr);
    bool lost = (strstr(pkt, "STATE=LOST") != nullptr);
    if (!ok && !lost) {
      Serial.printf("EVENT BAD STATE: %s\n", pkt);
      return;
    }
    applyChannel(m, (uint8_t)(chL - 1), ok, "event");
  }
}

// ==================== SETUP ====================

void setup() {
  Serial.begin(115200);
  delay(200);

  Serial.printf("\n=================================\n");
  Serial.printf("CFarm Power Watchdog RX v%s: %s\n",
                FIRMWARE_VERSION, DEVICE_CODE);
  Serial.printf("WiFi %s, IP 192.168.1.188, UDP :%u\n", WIFI_SSID, UDP_PORT);
  Serial.printf("Coi GPIO%d (12V active qua MOSFET) · Nut GPIO%d · LED GPIO%d\n",
                BUZZER_PIN, BUTTON_PIN, LED_PIN);
  Serial.printf("Dead-man %lus · WiFi-loss %lus · LATCH toi khi bam nut\n",
                (unsigned long)(DEAD_MAN_MS / 1000),
                (unsigned long)(WIFI_LOSS_ALARM_MS / 1000));
  Serial.printf("=================================\n");

  pinMode(BUZZER_PIN, OUTPUT);
  digitalWrite(BUZZER_PIN, LOW);           // còi TẮT khi khởi động
  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LED_PIN, LOW);
  pinMode(BUTTON_PIN, INPUT_PULLUP);

  // WDT phần cứng 30s — core 3.x phải reconfigure (checklist A5)
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  esp_task_wdt_config_t wdt_config = {
    .timeout_ms     = WDT_TIMEOUT_S * 1000,
    .idle_core_mask = (1 << portNUM_PROCESSORS) - 1,
    .trigger_panic  = true
  };
  esp_task_wdt_reconfigure(&wdt_config);
#else
  esp_task_wdt_init(WDT_TIMEOUT_S, true);
#endif
  esp_task_wdt_add(NULL);
  Serial.printf("WDT: timeout set to %lus\n", (unsigned long)WDT_TIMEOUT_S);

  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.config(DEVICE_IP, GATEWAY, SUBNET, DNS_SERVER);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  WiFi.setSleep(false);                    // BẮT BUỘC: ngủ = rơi UDP
  Serial.println("WiFi: connecting (sleep disabled)...");

  udp.begin(UDP_PORT);
  bootStart = millis();
}

// ==================== LOOP ====================

void loop() {
  esp_task_wdt_reset();
  unsigned long now = millis();

  // ── Nhận UDP ──
  int pktLen = udp.parsePacket();
  if (pktLen > 0) {
    int n = udp.read(rxBuf, sizeof(rxBuf) - 1);
    if (n > 0) {
      rxBuf[n] = '\0';
      handlePacket(rxBuf, now);
    }
  }

  // ── Dead-man từng monitor (điều khoản 1) ──
  for (uint8_t i = 0; i < MAX_DEVICES; i++) {
    Monitor* m = &mons[i];
    if (m->used && !m->dead && (now - m->lastSeen > DEAD_MAN_MS)) {
      m->dead = true;
      char reason[64];
      snprintf(reason, sizeof(reason), "%s DEAD (im lang >%lus)",
               m->dev, (unsigned long)(DEAD_MAN_MS / 1000));
      latchAlarm(reason);
      Serial.printf("DEAD-MAN: %s\n", reason);
    }
  }

  // ── Boot grace: chưa nghe monitor nào ──
  if (!bootHeard && !bootNoMonitor && (now - bootStart > BOOT_GRACE_MS)) {
    bootNoMonitor = true;
    latchAlarm("NO MONITOR HEARD (boot grace 30s)");
    Serial.println("BOOT: khong nghe monitor nao — kiem tra TX/router");
  }

  // ── WiFi: mất mạng > 30s → báo TẠI CHỖ, reconnect không churn ──
  if (WiFi.status() == WL_CONNECTED) {
    if (wifiDownSince != 0) {
      Serial.println("WiFi: RECONNECTED");
      wifiDownSince = 0;
      wifiAlarm = false;                   // hết điều kiện, latch vẫn giữ
    }
  } else {
    if (wifiDownSince == 0) {
      wifiDownSince = now;
      Serial.println("WiFi: DOWN — bat dau dem 30s");
    }
    if (!wifiAlarm && (now - wifiDownSince > WIFI_LOSS_ALARM_MS)) {
      wifiAlarm = true;
      latchAlarm("WIFI LOSS >30s (receiver mu mang)");
      Serial.println("WiFi-ALARM: mat mang qua 30s");
    }
    if (now - lastWifiRetry >= WIFI_RETRY_MS) {
      lastWifiRetry = now;
      WiFi.reconnect();                    // non-blocking
      Serial.println("WiFi: retry reconnect...");
    }
  }

  // ── Nút nhấn: debounce · thả = silence · giữ 3s = test ──
  bool reading = digitalRead(BUTTON_PIN);
  if (reading != btnLastReading) {
    btnLastChange = now;
    btnLastReading = reading;
  }
  if ((now - btnLastChange) >= BUTTON_DEBOUNCE_MS && reading != btnStable) {
    btnStable = reading;
    if (btnStable == LOW) {                // vừa nhấn
      btnPressedAt = now;
      btnHoldFired = false;
    } else {                               // vừa thả
      if (btnHoldFired) {
        Serial.println("BUTTON: TEST còi ket thuc");
      } else {
        alarmLatched = false;              // SILENCE — giữ trạng thái
        Serial.println("BUTTON: SILENCED — su kien xau MOI se re-latch");
      }
      btnHoldFired = false;
    }
  }
  bool testMode = (btnStable == LOW && !btnHoldFired &&
                   (now - btnPressedAt >= BUTTON_HOLD_MS));
  if (testMode) {
    btnHoldFired = true;
    Serial.println("BUTTON: TEST còi (giu 3s) — coi phai keu");
  }

  // ── Tổng hợp trạng thái ──
  bool anyLost = false, anyDead = false;
  for (uint8_t i = 0; i < MAX_DEVICES; i++) {
    Monitor* m = &mons[i];
    if (!m->used) continue;
    if (m->dead) anyDead = true;
    else if (m->maskInit && m->okMask != 15) anyLost = true;
  }
  if (bootNoMonitor || wifiAlarm) anyDead = true;

  // ── Còi: test > latch(dead=liên tục, lost=ngắt quãng) > tắt ──
  bool buzzerOn = false;
  if (btnHoldFired && btnStable == LOW) {
    buzzerOn = true;                       // đang test
  } else if (alarmLatched) {
    if (anyDead) {
      buzzerOn = true;                     // DEAD: liên tục
    } else if (anyLost) {
      uint32_t phase = now % (BEEP_ON_MS + BEEP_OFF_MS);
      buzzerOn = (phase < BEEP_ON_MS);     // LOST: ngắt quãng
    }
    // latch mà không còn điều kiện xấu: vẫn kêu tới khi bấm nút
    // (điều khoản 2 — người phải xác nhận; mặc định kêu liên tục)
    else buzzerOn = true;
  }
  digitalWrite(BUZZER_PIN, buzzerOn ? HIGH : LOW);

  // ── LED: đứng=DEAD · nhanh=LOST · chậm=OK ──
  bool ledOn;
  if (anyDead) ledOn = true;
  else if (anyLost) ledOn = ((now % 200) < 100);
  else ledOn = ((now % 1000) < 500);
  digitalWrite(LED_PIN, ledOn ? HIGH : LOW);

  delay(5);
}
