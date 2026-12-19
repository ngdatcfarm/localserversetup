/**
 * =========================================================
 * CFarm "Cảnh báo" — Dead-man server-health watchdog + siren relay
 * Firmware: esp32_alarm  |  device_type: alarm  |  Version: 1.0.0
 *
 * ── CHỨC NĂNG (theo yêu cầu operator 2026-12-18) ─────────
 *   Board ESP32 chạy NGUỒN DỰ PHÒNG (pin/UPS). Nó tự HTTP GET
 *   {SERVER_URL}/health mỗi 30s:
 *     - Server báo healthy → lưu mốc thời gian healthy gần nhất.
 *     - KHÔNG xác nhận được healthy LIÊN TỤC > ALARM_AFTER_MS (5 phút)
 *       (mất điện / app crash / box reboot / app treo / broker chết)
 *       → KÍCH chân relay → relay trung gian đóng → CÒI HÚ.
 *     - Server healthy trở lại → NGẮT relay → còi tắt.
 *   Cơ chế là dead-man (còi kêu vì server VẮNG MẶT, không vì nhận lệnh
 *   "bật"), nên mất điện làm chết cả box app+broker+cả guardian, board
 *   vẫn hú sau 5 phút. Đồng hồ đếm nằm trên millis() của board, KHÔNG
 *   cần WiFi/MQTT sống để hú.
 *
 * ── LỆNH MQTT (chống hú oan khi bảo trì + tự kiểm) ───────
 *   subscribe cfarm/{code}/cmd:
 *     {"action":"mute","seconds":1800}  → im lặng 30 phút (tự re-arm sau đó)
 *     {"action":"test","seconds":3}     → hú N giây để test dây/relay/còi
 *     {"action":"ping"}                 → ack
 *
 * ── MQTT PRESENCE (khuôn bat_relay_8ch) ──────────────────
 *   publish: cfarm/{code}/heartbeat (30s), /status (khi đổi trạng thái còi),
 *            /cmd_ack, /lwt (retained online; broker bắn offline will).
 *   → Khi board HẾT PIN backup hoặc chết hẳn, server (còn sống) thấy board
 *     offline → cảnh báo đẩy "bộ cứu hộ còi đang chết" (fail-silent của
 *     relay NO được bù bằng kênh này).
 *
 * ── NỐI PHẦN CỨNG ────────────────────────────────────────
 *   RELAY_PIN (mặc định GPIO 26) → chân IN của relay trung gian.
 *   relay trung gian cấp/ngắt điện cho còi hú.
 *   ⚠ RELAY_ACTIVE_LOW: module relay ESP32 phổ biến là ACTIVE-LOW
 *     (IN LOW → relay đóng). Board của bạn nếu là active-HIGH thì đổi
 *     thành false. Kiểm bằng {"action":"test"} sau khi flash.
 *   Nguồn nuôi còi + board: lấy từ pin/UPS dự phòng (đây là ĐIỀU KIỆN
 *     để hú được khi mất điện thật).
 *
 * ── TUÂN THỦ new_device_checklist.md ─────────────────────
 *   A1: MỌI publish dùng dạng 2-tham-số publish(topic, payload) hoặc
 *       retained tường minh publish(topic, payload, true) — KHÔNG dùng
 *       publish(topic, buf, len) (len size_t bị ép thành retained bool).
 *   A2/A3: setBufferSize(1024) trong setup() + in ra; mọi publish check
 *       return + log.
 *   A4: keepAlive 90s (broker timeout 135s), heartbeat 30s.
 *   A5: esp_task_wdt_reconfigure (Core 3.x init là no-op).
 *   Không OTA (giữ nhỏ gọn, đơn giản).
 *
 * Đặt tại firmware/esp32_alarm/esp32_alarm.ino.
 * =========================================================
 */

#include <Arduino.h>
#include <WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <esp_task_wdt.h>
#include <esp_system.h>

// ======================================================
// USER CONFIG — DEVICE_CODE được server's generate_child_firmware
// thay bằng regex trên `const char* DEVICE_CODE = "..."`.
// ======================================================

const char* WIFI_SSID     = "Dat Lim";
const char* WIFI_PASSWORD = "hoilamgi";

const char* DEVICE_CODE = "esp-XXXXX";
const char* DEVICE_TYPE = "alarm";

const char* MQTT_SERVER = "192.168.1.9";
const int   MQTT_PORT   = 1884;
const char* MQTT_USER   = "cfarm_device";
const char* MQTT_PASS   = "cfarm_device_2026";

// Server app (FastAPI) — /health là route mở (không cần auth).
const char* SERVER_URL  = "http://192.168.1.9:8002";
const char* HEALTH_PATH = "/health";

const char* FIRMWARE_VERSION = "1.0.0";
const char* FIRMWARE_NAME    = "esp32_alarm";

// ======================================================
// PINS
// ======================================================

#define RELAY_PIN   26    // -> IN relay trung gian (điều chỉnh theo board)
#define STATUS_LED  2

// true  = module relay ACTIVE-LOW (IN LOW => relay ĐÓNG => còi hú)  [phổ biến]
// false = module relay ACTIVE-HIGH (IN HIGH => còi hú)
const bool RELAY_ACTIVE_LOW = true;

// ======================================================
// TIMING / NGƯỠNG
// ======================================================

const unsigned long HEALTH_CHECK_INTERVAL_MS = 30000;    // check /health mỗi 30s
const unsigned long ALARM_AFTER_MS           = 300000;   // 5 phút không healthy => hú
const unsigned long HEARTBEAT_INTERVAL_MS    = 30000;    // 30s
const unsigned long HTTP_TIMEOUT_MS          = 4000;     // 1 lần GET /health
const unsigned long WIFI_RETRY_MS            = 10000;
const unsigned long MQTT_RETRY_MS            = 5000;
const unsigned long WDT_TIMEOUT_S            = 120;      // panic = reboot nếu loop treo

// ======================================================
// OBJECTS / STATE
// ======================================================

WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);

unsigned long bootMs          = 0;
unsigned long lastHealthyMs   = 0;
bool          everHealthy     = false;
bool          serverOk        = false;   // kết quả /health lần check gần nhất
bool          alarmActive     = false;   // còi đang hú?
unsigned long muteUntilMs     = 0;       // im lặng tới mốc này (bảo trì)
unsigned long testUntilMs     = 0;       // hú kiểm tra tới mốc này

unsigned long lastHeartbeatMs = 0;
unsigned long lastWifiRetryMs = 0;
unsigned long lastMqttRetryMs = 0;
unsigned long lastHealthCheckMs = 0;

// Deferred publishes — KHÔNG bao giờ publish từ trong MQTT callback
// (re-entrancy). Callback serialize vào buffer + raise flag; loop() publish.
bool  statusPending = false;
char  statusPayload[192];
bool  ackPending    = false;
char  ackPayload[192];

char TOPIC_CMD[64];
char TOPIC_HEARTBEAT[64];
char TOPIC_STATUS[64];
char TOPIC_ACK[64];
char TOPIC_LWT[64];

// ======================================================
// RELAY OUTPUT (active-LOW module: LOW = còi hú)
// ======================================================

void initRelay() {
    pinMode(RELAY_PIN, OUTPUT);
    // Boot default: còi TẮT (relay không được cấp).
    digitalWrite(RELAY_PIN, RELAY_ACTIVE_LOW ? HIGH : LOW);
    alarmActive = false;
    Serial.println("RELAY: OFF at boot (dead-man — sẽ hú nếu server im >5ph)");
}

void setSiren(bool sound) {
    if (sound == alarmActive) return;   // không đổi -> không spam
    alarmActive = sound;
    digitalWrite(RELAY_PIN,
                 sound ? (RELAY_ACTIVE_LOW ? LOW : HIGH)
                       : (RELAY_ACTIVE_LOW ? HIGH : LOW));
    Serial.printf("SIREN: %s\n", sound ? "HÚ (relay ON)" : "TẮT (relay OFF)");

    // Echo trạng thái lên /status -> device_states (lưới relay UI) + log audit.
    StaticJsonDocument<192> sdoc;
    sdoc["channel"] = 1;
    sdoc["state"]   = sound ? "on" : "off";
    sdoc["source"]  = "device";
    size_t n = serializeJson(sdoc, statusPayload, sizeof(statusPayload));
    statusPending = (n > 0 && n < sizeof(statusPayload));

    StaticJsonDocument<192> adoc;
    adoc["device_code"] = DEVICE_CODE;
    adoc["action"]      = "siren";
    adoc["state"]       = sound ? "on" : "off";
    adoc["ok"]          = true;
    size_t m = serializeJson(adoc, ackPayload, sizeof(ackPayload));
    ackPending = (m > 0 && m < sizeof(ackPayload));
}

// ======================================================
// SERVER HEALTH CHECK (dead-man nguồn)
// ======================================================

// Trả về true CHỈ khi server trả HTTP 200 VÀ JSON {"status":"healthy"}.
// Reachable nhưng không healthy cũng tính là "không healthy" (đúng ý operator).
bool checkServerHealth() {
    if (WiFi.status() != WL_CONNECTED) {
        serverOk = false;
        return false;
    }
    HTTPClient http;
    http.setConnectTimeout(HTTP_TIMEOUT_MS);
    http.setTimeout(HTTP_TIMEOUT_MS);
    String url = String(SERVER_URL) + HEALTH_PATH;
    if (!http.begin(url)) {
        serverOk = false;
        http.end();
        return false;
    }
    int code = http.GET();
    bool ok = false;
    if (code == HTTP_CODE_OK) {
        String body = http.getString();          // /health nhỏ — đọc hết body
        StaticJsonDocument<512> doc;
        if (deserializeJson(doc, body) == DeserializationError::Ok) {
            const char* st = doc["status"] | "";
            ok = (strcasecmp(st, "healthy") == 0);
        }
    }
    http.end();
    serverOk = ok;
    Serial.printf("HEALTH: HTTP %d -> %s\n", code, ok ? "healthy" : "NOT healthy");
    return ok;
}

// ======================================================
// DEAD-MAN EVALUATION
// ======================================================
// healthy gần nhất cách đây bao lâu (từ boot nếu chưa từng healthy).
void evaluateAlarm() {
    unsigned long now = millis();

    // Mốc tham chiếu: lần healthy gần nhất; chưa từng healthy thì tính từ boot.
    unsigned long reference = everHealthy ? lastHealthyMs : bootMs;
    unsigned long downMs    = now - reference;          // millis tự wrap-around đúng
    bool healthyRecent      = (downMs <= ALARM_AFTER_MS);
    bool muted              = (now < muteUntilMs);
    bool testing            = (now < testUntilMs);

    // Hú khi: server im quá ngưỡng VÀ không bị mute, HOẶC đang test thủ công.
    bool wantAlarm = (!healthyRecent && !muted) || testing;

    if (wantAlarm != alarmActive) setSiren(wantAlarm);
}

// ======================================================
// WIFI / MQTT
// ======================================================

void buildTopics() {
    snprintf(TOPIC_CMD,       sizeof(TOPIC_CMD),       "cfarm/%s/cmd",        DEVICE_CODE);
    snprintf(TOPIC_HEARTBEAT, sizeof(TOPIC_HEARTBEAT), "cfarm/%s/heartbeat",  DEVICE_CODE);
    snprintf(TOPIC_STATUS,    sizeof(TOPIC_STATUS),    "cfarm/%s/status",     DEVICE_CODE);
    snprintf(TOPIC_ACK,       sizeof(TOPIC_ACK),       "cfarm/%s/cmd_ack",    DEVICE_CODE);
    snprintf(TOPIC_LWT,       sizeof(TOPIC_LWT),       "cfarm/%s/lwt",        DEVICE_CODE);
}

void connectWiFi() {
    if (WiFi.status() == WL_CONNECTED) return;
    if (millis() - lastWifiRetryMs < WIFI_RETRY_MS) return;
    lastWifiRetryMs = millis();
    Serial.println("WIFI: reconnecting...");
    WiFi.disconnect(true);
    delay(100);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
}

void connectMqtt() {
    if (WiFi.status() != WL_CONNECTED) return;
    if (mqtt.connected()) return;
    if (millis() - lastMqttRetryMs < MQTT_RETRY_MS) return;
    lastMqttRetryMs = millis();
    wifiClient.stop();
    Serial.println("MQTT: connecting local...");
    char lwtPayload[160];
    snprintf(lwtPayload, sizeof(lwtPayload),
             "{\"status\":\"offline\",\"device_code\":\"%s\"}", DEVICE_CODE);
    if (mqtt.connect(DEVICE_CODE, MQTT_USER, MQTT_PASS, TOPIC_LWT, 1, true, lwtPayload)) {
        Serial.println("MQTT: local connected");
        mqtt.subscribe(TOPIC_CMD);
        // Xóa retained "offline" will cũ: publish online retained trên cùng topic.
        char onlinePayload[160];
        snprintf(onlinePayload, sizeof(onlinePayload),
                 "{\"status\":\"online\",\"device_code\":\"%s\"}", DEVICE_CODE);
        if (!mqtt.publish(TOPIC_LWT, onlinePayload, true)) {   // 3-arg: retained bool
            Serial.printf("PUB FAIL lwt-online rc=%d\n", mqtt.state());
        }
    } else {
        Serial.printf("MQTT: local FAIL rc=%d\n", mqtt.state());
    }
}

// ======================================================
// COMMAND HANDLING
// ======================================================

void handleCommand(JsonDocument& doc) {
    const char* action = doc["action"] | "";

    if (strcmp(action, "mute") == 0) {
        long seconds = doc["seconds"] | 0;
        if (seconds <= 0) { muteUntilMs = 0; }              // unmute ngay
        else { muteUntilMs = millis() + (unsigned long)seconds * 1000UL; }
        Serial.printf("CMD: mute %lds\n", seconds);
    } else if (strcmp(action, "test") == 0) {
        long seconds = doc["seconds"] | 3;
        if (seconds < 1) seconds = 1;
        if (seconds > 15) seconds = 15;                      // cap an toàn
        testUntilMs = millis() + (unsigned long)seconds * 1000UL;
        Serial.printf("CMD: test %lds\n", seconds);
    } else {
        Serial.printf("CMD: unknown action '%s'\n", action);
        return;
    }

    // Ack (deferred — publish ngoài callback).
    StaticJsonDocument<192> adoc;
    adoc["device_code"] = DEVICE_CODE;
    adoc["action"]      = action;
    adoc["ok"]          = true;
    size_t m = serializeJson(adoc, ackPayload, sizeof(ackPayload));
    ackPending = (m > 0 && m < sizeof(ackPayload));
}

void mqttCallback(char* topic, byte* payload, unsigned int length) {
    StaticJsonDocument<512> doc;
    if (deserializeJson(doc, payload, length) == DeserializationError::Ok) {
        handleCommand(doc);
    } else {
        Serial.println("CMD: JSON parse failed");
    }
}

// ======================================================
// PUBLISHERS (2-arg publish — tránh overload retained, checklist A1)
// ======================================================

void publishPending() {
    if (!statusPending && !ackPending) return;
    if (!mqtt.connected()) {
        Serial.println("PUB FAIL echo: MQTT offline — dropped");
        statusPending = false;
        ackPending = false;
        return;
    }
    if (statusPending) {
        statusPending = false;
        if (!mqtt.publish(TOPIC_STATUS, statusPayload)) {
            Serial.printf("PUB FAIL status rc=%d\n", mqtt.state());
        }
    }
    if (ackPending) {
        ackPending = false;
        if (!mqtt.publish(TOPIC_ACK, ackPayload)) {
            Serial.printf("PUB FAIL cmd_ack rc=%d\n", mqtt.state());
        }
    }
}

void publishHeartbeat() {
    StaticJsonDocument<1024> doc;
    doc["device_code"]      = DEVICE_CODE;
    doc["firmware_version"] = FIRMWARE_VERSION;
    doc["firmware_name"]    = FIRMWARE_NAME;
    doc["device_type"]      = DEVICE_TYPE;
    doc["uptime_seconds"]   = millis() / 1000;
    doc["wifi_rssi"]        = WiFi.RSSI();
    doc["free_heap"]        = ESP.getFreeHeap();
    doc["ip_address"]       = WiFi.localIP();
    doc["local_mqtt"]       = mqtt.connected();

    // Trạng thái nghiệp vụ để server/UI hiển thị.
    doc["server_ok"]        = serverOk;
    doc["alarm_active"]     = alarmActive;
    doc["muted"]            = (millis() < muteUntilMs);
    doc["down_seconds"]     = (everHealthy ? (millis() - lastHealthyMs)
                                            : (millis() - bootMs)) / 1000;
    JsonArray states = doc.createNestedArray("relay_states");
    states.add(alarmActive);

    char buf[1024];
    size_t n = serializeJson(doc, buf, sizeof(buf));
    if (n == 0 || n >= sizeof(buf)) {
        Serial.printf("HEARTBEAT SERIALIZE FAIL n=%u\n", (unsigned)n);
        return;
    }
    if (mqtt.connected()) {
        if (!mqtt.publish(TOPIC_HEARTBEAT, buf)) {
            Serial.printf("PUB FAIL heartbeat rc=%d\n", mqtt.state());
        } else {
            Serial.println("PUB heartbeat");
        }
    }
}

// ======================================================
// SETUP
// ======================================================

void setup() {
    Serial.begin(115200);
    pinMode(STATUS_LED, OUTPUT);
    digitalWrite(STATUS_LED, LOW);

    bootMs = millis();

    Serial.println();
    Serial.println("=== CFarm Alarm (Cảnh báo) v1.0.0 ===");
    Serial.printf("Device: %s (type=%s)\n", DEVICE_CODE, DEVICE_TYPE);

    buildTopics();
    initRelay();

    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.persistent(false);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

    mqtt.setServer(MQTT_SERVER, MQTT_PORT);
    mqtt.setCallback(mqttCallback);
    mqtt.setKeepAlive(90);            // broker timeout 135s
    mqtt.setSocketTimeout(3);
    mqtt.setBufferSize(1024);
    Serial.printf("MQTT: buffer size = %u bytes\n", mqtt.getBufferSize());

    // WDT — Core 3.x: reconfigure là cách đúng (init là no-op). (A5)
    esp_task_wdt_config_t wdt_config = {
        .timeout_ms = WDT_TIMEOUT_S * 1000,
        .idle_core_mask = (1 << portNUM_PROCESSORS) - 1,
        .trigger_panic = true
    };
    if (esp_task_wdt_reconfigure(&wdt_config) != ESP_OK) {
        Serial.println("WDT reconfigure FAIL");
    }
    esp_task_wdt_add(NULL);
    Serial.printf("WDT: timeout set to %lus\n", (unsigned long)WDT_TIMEOUT_S);

    connectMqtt();

    // Health check đầu tiên ngay lúc boot (không chờ 30s).
    if (checkServerHealth()) { everHealthy = true; lastHealthyMs = millis(); }

    Serial.println("Setup complete. Entering loop.\n");
}

// ======================================================
// LOOP
// ======================================================

void loop() {
    esp_task_wdt_reset();
    unsigned long now = millis();

    if (WiFi.status() != WL_CONNECTED) {
        digitalWrite(STATUS_LED, LOW);
        connectWiFi();
    } else {
        digitalWrite(STATUS_LED, HIGH);
    }

    connectMqtt();
    mqtt.loop();
    publishPending();

    // Check server health định kỳ.
    if (now - lastHealthCheckMs >= HEALTH_CHECK_INTERVAL_MS) {
        lastHealthCheckMs = now;
        if (checkServerHealth()) {
            everHealthy   = true;
            lastHealthyMs = millis();
        }
        esp_task_wdt_reset();   // HTTP GET có thể chiếm vài giây
    }

    // dead-man: bật/tắt còi theo "server im bao lâu".
    evaluateAlarm();

    if (now - lastHeartbeatMs >= HEARTBEAT_INTERVAL_MS) {
        lastHeartbeatMs = now;
        publishHeartbeat();
    }
}
