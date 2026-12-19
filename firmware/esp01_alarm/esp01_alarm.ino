/**
 * =========================================================
 * CFarm "Cảnh báo" bản ESP-01 — Dead-man server-health watchdog → relay còi
 * Firmware: esp01_alarm  |  Version: 1.0.0  |  Board: ESP8266 ESP-01 (1MB)
 *
 * Cùng chức năng esp32_alarm, bản tối giản cho board ESP-01 gắn sẵn relay:
 *   - WiFi + HTTP GET {SERVER_URL}/health mỗi 30s.
 *   - KHÔNG xác nhận healthy LIÊN TỤC > 5 phút → kích chân relay → còi hú.
 *   - Server healthy trở lại → ngắt relay.
 *   - Dead-man thuần millis(): KHÔNG cần MQTT, không ArduinoJson, không OTA.
 *
 * ── NỐI PHẦN CỨNG ────────────────────────────────────────
 *   Module ESP-01 relay 1 kênh phổ biến: RELAY_IN nối GPIO, ACTIVE-LOW
 *   (GPIO LOW => relay ĐÓNG). Mặc định RELAY_PIN = 0 (GPIO0).
 *   ⚠ Boot strapping ESP-01: GPIO0 và GPIO2 phải ở MỨC CAO lúc reset
 *     (LOW = vào chế độ flash). Relay active-LOW giữ chân IN ở HIGH khi
 *     nghỉ => đúng mức boot, an toàn. Nếu board của bạn nối GPIO2 thì
 *     đổi RELAY_PIN = 2. Nếu relay ACTIVE-HIGH thì RELAY_ACTIVE_LOW=false.
 *   Còi + board lấy từ pin/UPS dự phòng (điều kiện hú khi mất điện thật).
 *
 * ── FLASH ────────────────────────────────────────────────
 *   arduino-cli compile --fqbn esp8266:esp8266:esp01_1m
 *   Nạp qua USB-TTL giữ nguyên chân relay lúc reset nếu có thể; nếu relay
 *   kêu 1 nhịp lúc flash là bình thường (GPIO0 LOW = flash mode).
 * =========================================================
 */

#include <Arduino.h>
#include <ESP8266WiFi.h>
#include <ESP8266HTTPClient.h>

// ======================================================
// USER CONFIG — sửa trước khi flash
// ======================================================

const char* WIFI_SSID     = "Dat Lim";
const char* WIFI_PASSWORD = "hoilamgi";

// Server app (FastAPI) — /health là route mở (không cần auth).
const char* SERVER_URL  = "http://192.168.1.9:8002";
const char* HEALTH_PATH = "/health";

// ======================================================
// PINS
// ======================================================

#define RELAY_PIN   0     // GPIO0 — đổi thành 2 nếu module của bạn nối GPIO2
// KHÔNG dùng GPIO1 làm LED: trên ESP-01 nó là chân UART TX — pinMode(1) sẽ
// cắt luôn serial monitor. LED trên module (nếu nối GPIO1) sẽ theo mức UART,
// coi như Lamp báo log. Muốn LED nháy thì phải hy sinh serial.

// true  = relay ACTIVE-LOW (GPIO LOW => relay ĐÓNG => còi hú)  [phổ biến]
// false = relay ACTIVE-HIGH
const bool RELAY_ACTIVE_LOW = true;

// ======================================================
// TIMING / NGƯỠNG
// ======================================================

const unsigned long HEALTH_CHECK_INTERVAL_MS = 30000;    // check /health mỗi 30s
const unsigned long ALARM_AFTER_MS           = 300000;   // 5 phút không healthy => hú
const unsigned long HTTP_TIMEOUT_MS          = 4000;     // 1 lần GET /health
const unsigned long WIFI_RETRY_MS            = 10000;

// ======================================================
// STATE
// ======================================================

unsigned long bootMs            = 0;
unsigned long lastHealthyMs     = 0;
bool          everHealthy       = false;
bool          alarmActive       = false;   // còi đang hú?
bool          wifiWasConnected  = false;   // bắt sự kiện rớt→lên để nhấp 3 nhịp
unsigned long lastHealthCheckMs = 0;
unsigned long lastWifiRetryMs   = 0;

// ======================================================
// RELAY OUTPUT
// ======================================================

void sirenWrite(bool sound) {
    digitalWrite(RELAY_PIN,
                 sound ? (RELAY_ACTIVE_LOW ? LOW : HIGH)
                       : (RELAY_ACTIVE_LOW ? HIGH : LOW));
}

void setSiren(bool sound) {
    if (sound == alarmActive) return;      // không đổi -> không spam log
    alarmActive = sound;
    sirenWrite(sound);
    Serial.printf("SIREN: %s\n", sound ? "HU (relay ON)" : "TAT (relay OFF)");
}

// Nhấp relay N nhịp làm tín hiệu (nghe "tách tách" / còi chirp ngắn).
// Chỉ dùng cho báo sự kiện — không đổi biến alarmActive (đây không phải hú).
void signalPattern(int pulses) {
    for (int i = 0; i < pulses; i++) {
        sirenWrite(true);
        delay(80);
        sirenWrite(false);
        delay(140);
    }
    if (alarmActive) sirenWrite(true);   // đang hu do -> khucoi xung tiep, khong im oan
}

void initRelay() {
    pinMode(RELAY_PIN, OUTPUT);
    sirenWrite(false);                     // boot default: coi TAT
    alarmActive = false;
    Serial.println("RELAY: OFF at boot (dead-man — se hu neu server im >5ph)");
}

// ======================================================
// SERVER HEALTH CHECK (dead-man nguồn)
// ======================================================
// Healthy CHỈ khi HTTP 200 + body chứa "\"healthy\"" (kèm cả 2 dấu ngoặc
// kép). Tìm cả cặp ngoặc vì "unhealthy" có chứa substring "healthy" nhưng
// không chứa "\"healthy\"" (trước chữ healthy là 'n', không phải dấu ").

bool checkServerHealth() {
    if (WiFi.status() != WL_CONNECTED) return false;
    static WiFiClient client;          // core 3.1.2: begin(WiFiClient, url) là API hiện hành
    HTTPClient http;
    http.setTimeout(HTTP_TIMEOUT_MS);  // ESP8266 HTTPClient: chỉ có setTimeout (connect+read)
    if (!http.begin(client, String(SERVER_URL) + HEALTH_PATH)) { http.end(); return false; }
    int code = http.GET();
    bool ok = false;
    if (code == HTTP_CODE_OK) {
        String body = http.getString();            // /health nhỏ — đọc hết body
        ok = (body.indexOf("\"healthy\"") >= 0);   // khớp đúng giá trị JSON
    }
    http.end();
    Serial.printf("HEALTH: HTTP %d -> %s\n", code, ok ? "healthy" : "NOT healthy");
    return ok;
}

// ======================================================
// DEAD-MAN EVALUATION
// ======================================================

void evaluateAlarm() {
    unsigned long now = millis();
    // Chưa từng healthy thì tính từ boot (server tắt từ trước khi cấp pin).
    unsigned long reference = everHealthy ? lastHealthyMs : bootMs;
    unsigned long downMs    = now - reference;     // millis tự wrap-around đúng
    bool wantAlarm = (downMs > ALARM_AFTER_MS);
    if (wantAlarm != alarmActive) setSiren(wantAlarm);
}

// ======================================================
// SETUP / LOOP
// ======================================================

void setup() {
    Serial.begin(115200);
    bootMs = millis();

    Serial.println();
    Serial.println("=== CFarm Alarm ESP-01 v1.0.0 ===");

    initRelay();

    WiFi.mode(WIFI_STA);
    WiFi.persistent(false);
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    Serial.printf("WIFI: connecting '%s'...\n", WIFI_SSID);

    // Health check đầu tiên chờ WiFi tối đa 15s (không block chết máy).
    unsigned long wifiDeadline = millis() + 15000;
    while (WiFi.status() != WL_CONNECTED && millis() < wifiDeadline) {
        delay(200);
    }
    if (WiFi.status() == WL_CONNECTED) {
        wifiWasConnected = true;
        Serial.printf("WIFI: connected %s\n", WiFi.localIP().toString().c_str());
        signalPattern(3);   // 3 nhịp relay = "da vao duoc WiFi"
        if (checkServerHealth()) {
            everHealthy = true;
            lastHealthyMs = millis();
            signalPattern(2);   // 2 nhịp = "check healthy DAU TIEN OK"
        }
    } else {
        Serial.println("WIFI: khong connect duoc — van chay tiep, loop se thu lai");
    }
}

void loop() {
    unsigned long now = millis();
    bool wifiUp = (WiFi.status() == WL_CONNECTED);

    // Lên WiFi (lần đầu hoặc reconnect) => nhấp 3 nhịp báo hiệu.
    if (wifiUp && !wifiWasConnected) {
        wifiWasConnected = true;
        Serial.printf("WIFI: connected %s\n", WiFi.localIP().toString().c_str());
        signalPattern(3);
    }

    // WiFi tự giữ (setAutoReconnect); retry định kỳ nếu rớt.
    if (!wifiUp) {
        wifiWasConnected = false;
        if (now - lastWifiRetryMs >= WIFI_RETRY_MS) {
            lastWifiRetryMs = now;
            Serial.println("WIFI: reconnecting...");
            WiFi.disconnect();
            WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
        }
    }

    if (now - lastHealthCheckMs >= HEALTH_CHECK_INTERVAL_MS) {
        lastHealthCheckMs = now;
        if (checkServerHealth()) {
            bool firstEver = !everHealthy;
            everHealthy   = true;
            lastHealthyMs = millis();
            if (firstEver) signalPattern(2);   // healthy DAU TIEN sau boot
        }
    }

    // dead-man: bật/tắt còi theo "server im bao lâu".
    evaluateAlarm();
}
