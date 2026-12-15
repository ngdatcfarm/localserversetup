/**
 * =========================================================
 * CFarm ESP32 Brooder Actuator Firmware
 * Version: 2.1.0 - Pure Actuator
 *
 * Triết lý:
 *   - Pure actuator: KHÔNG SHT40, KHÔNG PID local, KHÔNG cache NVS, KHÔNG NTP.
 *   - Server là single source of truth cho zone_temp, setpoint, profile, lệnh.
 *   - Failsafe = safety net tối thiểu khi mất /power > 60s.
 *   - Lớp an toàn cơ khí DUY NHẤT: bimetal 38°C ngắt L (bắt buộc phải đấu).
 *
 * Failsafe (mùa đông MNBM, cập nhật 2026-12-15):
 *   - Chạy sưởi nền 24/7 khi mất server — KHÔNG còn gate khung giờ.
 *   - Lý do bỏ gate: trước đây chỉ 18:30-07:00, nhưng server chết giữa
 *     trưa rét sẽ bỏ đói nhiệt cho đàn gà ngày tuổi. NTP/clock seed
 *     cũng không còn cần thiết.
 *   - FAILSAFE_POWER_PCT nâng 75% → 80% (~2400W/zone, 2 chảo).
 *   - Rủi ro quá nhiệt ban ngày: bimetal 38°C là chốt chặn cuối.
 *
 * Wire protocol (matches CFarm brooder v2.x server contract):
 *   - Server -> /power     : {cmd_id?, ch1?, ch2?, power?, ts?}
 *   - Firmware -> /cmd_ack : {device_code, cmd_id, status, applied_pct, msg?}
 *   - Firmware -> /telemetry (2s) : {device_code, device_type, power, power_ch1, power_ch2, mode, failsafe, uptime_s}
 *   - Firmware -> /heartbeat (30s) : {device_code, device_type, firmware, status, wifi_rssi, free_heap, ip, uptime_s}
 *   - Firmware -> /status (retained) : {status, device_code}
 *   - Firmware -> /lwt (retained)    : {status: "offline", device_code}
 *   Lưu ý: field `ts` trong /power được firmware BỎ QUA (server vẫn gửi
 *   cho logging; ESP32 không dùng để seed clock nữa).
 *
 * Luồng hoạt động:
 *   1. Chấp hành lệnh: Nhận % từ server qua /power -> xuất DAC -> gửi /cmd_ack.
 *   2. Báo cáo telemetry (2s): đẩy % thực tế lên /telemetry (PID server + biểu đồ).
 *   3. Báo cáo heartbeat (30s): online, RSSI, heap, IP.
 *   4. Failsafe: mất mạng/server > 60s -> ghim 80% mỗi chảo, chạy 24/7.
 *      Server sống lại -> trả quyền điều khiển ngay, về 0%.
 * =========================================================
 */

#include <WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <esp_task_wdt.h>

// ==================== CẤU HÌNH NGƯỜI DÙNG ====================

const char* WIFI_SSID        = "Dat Lim";
const char* WIFI_PASSWORD    = "hoilamgi";

const char* MQTT_SERVER      = "192.168.1.9";
const int   MQTT_PORT        = 1884;
const char* MQTT_USER        = "cfarm_device";
const char* MQTT_PASS        = "cfarm_device_2026";

const char* DEVICE_TYPE = "brooder";
const char* FIRMWARE_VERSION = "2.1.0";

// Để trống "" để tự nhận diện theo MAC (dạng esp-XXXXXX).
// ⚠ PHẢI TRÙNG VỚI devices.device_code trong DB server — mọi topic derive từ
// chuỗi này (cfarm/brooder-<code>/...). Flash sang bo khác mà quên đổi →
// hai bo publish cùng topic, server không phân biệt được (collision danh tính).
const char* DEVICE_CODE = "esp32-2588";

// ==================== CHÂN PHẦN CỨNG ====================

#define DAC1_PIN             25    // Điều khiển chảo 1 (GPIO 25 - DAC1)
#define DAC2_PIN             26    // Điều khiển chảo 2 (GPIO 26 - DAC2)
#define POWER_ENABLE_PIN     27    // Ngắt nguồn V->I (chống rò 4mA tại mức 0). Đặt -1 nếu không dùng.
#define STATUS_LED           2     // LED báo trạng thái bo mạch

// ==================== CHU KỲ & THÔNG SỐ AN TOÀN ====================

const unsigned long SERVER_TIMEOUT_MS     = 60000;   // 60 giây không thấy /power -> Kích hoạt Failsafe

// Mức sưởi nền an toàn khi mất server.
// ĐƯỜNG TÍNH: hằng số này là TRÊN MỖI KÊNH DAC (0-100% = 1500W/kênh).
// Zone có 2 chảo → tổng = 2 × giá trị này.
//   80% → 1200W/kênh = 2400W tổng
// Lịch sử: 20% → 40% (2026-09-27) → 50% (2026-09-30) → 75% (2026-11-15)
//          → 80% (2026-12-15, rét đậm MNBM, gà ngày tuổi).
// CHẠY 24/7 khi mất server (không còn gate khung giờ — xem docstring).
// Bimetal 38°C là chốt chặn quá nhiệt DUY NHẤT — kiểm tra trước khi flash.
const int           FAILSAFE_POWER_PCT    = 80;

const unsigned long TELEMETRY_INTERVAL_MS = 2000;    // 2s để PID server phản ứng mượt
const unsigned long HEARTBEAT_INTERVAL_MS = 30000;   // Báo nhịp tim sống & phần cứng mỗi 30s
const unsigned long WDT_TIMEOUT_S         = 30;      // Watchdog phần cứng 30s

// ==================== BIẾN TOÀN CỤC ====================

String device_code;
char topic_power[64];
char topic_telemetry[64];
char topic_heartbeat[64];
char topic_status[64];
char topic_lwt[64];
char topic_ack[64];

WiFiClient wifiClient;
PubSubClient mqttClient(wifiClient);

// Công suất thực tế từng chảo (0 - 100%)
int powerCh1Pct = 0;
int powerCh2Pct = 0;

unsigned long lastServerCmdMs  = 0;
unsigned long lastTelemetryMs  = 0;
unsigned long lastHeartbeatMs  = 0;
unsigned long lastWifiRetryMs  = 0;
unsigned long lastMqttRetryMs  = 0;

bool isFailsafeActive = false;
bool failsafeHeatApplied = false;    // trạng thái sưởi nền đang BẬT

// ==================== XUẤT CÔNG SUẤT DAC ====================

void setChannelPower(int ch, int pct) {
    pct = constrain(pct, 0, 100);
    int dac = map(pct, 0, 100, 0, 255);

    // Chống rò 4mA tại mức 0V khi không đấu POWER_ENABLE_PIN
#if POWER_ENABLE_PIN < 0
    if (dac > 0 && dac < 3) dac = 0;
#endif

    if (ch == 1) {
        powerCh1Pct = pct;
        dacWrite(DAC1_PIN, dac);
    } else if (ch == 2) {
        powerCh2Pct = pct;
        dacWrite(DAC2_PIN, dac);
    }

    // Đóng/ngắt nguồn module V->I nếu có dùng chân 27
#if POWER_ENABLE_PIN >= 0
    bool anyActive = (powerCh1Pct > 0) || (powerCh2Pct > 0);
    digitalWrite(POWER_ENABLE_PIN, anyActive ? HIGH : LOW);
#endif
}

// ==================== GIAO TIẾP MQTT ====================

// Phản hồi tức thì khi nhận lệnh để server biết lệnh đã ăn vào phần cứng.
// cmd_id == 0 (server cũ / payload lỗi) -> im lặng, không ack.
void sendAck(uint32_t cmd_id, const char* status, int applied_pct, const char* msg) {
    if (cmd_id == 0 || !mqttClient.connected()) return;

    StaticJsonDocument<128> doc;
    doc["device_code"] = device_code;
    doc["cmd_id"]      = cmd_id;
    doc["status"]      = status;
    doc["applied_pct"] = applied_pct;
    if (msg && strlen(msg) > 0) doc["msg"] = msg;

    char buf[160];
    size_t n = serializeJson(doc, buf, sizeof(buf));
    mqttClient.publish(topic_ack, (const uint8_t*)buf, n, false);
}

// Gói tin 2s: Báo công suất hiện tại để vẽ biểu đồ và cấp feedback cho PID server.
void sendTelemetry() {
    if (!mqttClient.connected()) return;

    StaticJsonDocument<256> doc;
    doc["device_code"] = device_code;
    doc["device_type"] = DEVICE_TYPE;
    doc["power"]       = (powerCh1Pct + powerCh2Pct) / 2; // Công suất trung bình
    doc["power_ch1"]   = powerCh1Pct;                     // Công suất chảo 1
    doc["power_ch2"]   = powerCh2Pct;                     // Công suất chảo 2
    doc["mode"]        = isFailsafeActive ? "failsafe" : "normal";
    doc["failsafe"]    = isFailsafeActive;
    doc["uptime_s"]    = millis() / 1000;

    char buf[256];
    size_t n = serializeJson(doc, buf, sizeof(buf));
    mqttClient.publish(topic_telemetry, (const uint8_t*)buf, n, false);
}

// Gói tin 30s: Báo sức khỏe phần cứng, cường độ sóng Wi-Fi, trạng thái node.
void sendHeartbeat() {
    if (!mqttClient.connected()) return;

    StaticJsonDocument<256> doc;
    doc["device_code"] = device_code;
    doc["device_type"] = DEVICE_TYPE;
    doc["firmware"]    = FIRMWARE_VERSION;
    doc["status"]      = isFailsafeActive ? "failsafe" : "ok";
    doc["wifi_rssi"]   = WiFi.RSSI();
    doc["free_heap"]   = ESP.getFreeHeap();
    doc["ip"]          = WiFi.localIP().toString();
    doc["uptime_s"]    = millis() / 1000;

    char buf[256];
    size_t n = serializeJson(doc, buf, sizeof(buf));
    mqttClient.publish(topic_heartbeat, (const uint8_t*)buf, n, false);
}

// Nhận lệnh /power từ server. Hai shape được chấp nhận:
//   - Per-channel: {cmd_id?, ch1, ch2}
//   - Broadcast:   {cmd_id?, power}        (cả hai chảo cùng %)
// Mọi field khác (zone_temp, setpoint, profile, …) bị BỎ QUA — server là sole authority
// cho mọi quyết định control; firmware chỉ là dumb actuator ghi % ra DAC.
void mqttCallback(char* topic, byte* payload, unsigned int length) {
    StaticJsonDocument<256> doc;
    DeserializationError err = deserializeJson(doc, payload, length);
    if (err != DeserializationError::Ok) {
        Serial.printf("MQTT: Loi parse JSON: %s\n", err.c_str());
        return;
    }

    if (strcmp(topic, topic_power) == 0) {
        uint32_t cmd_id = doc["cmd_id"] | 0;
        int ch1 = -1;
        int ch2 = -1;

        if (doc.containsKey("ch1") && doc.containsKey("ch2")) {
            ch1 = doc["ch1"];
            ch2 = doc["ch2"];
        } else if (doc.containsKey("power")) {
            int p = doc["power"];
            ch1 = p;
            ch2 = p;
        }

        if (ch1 >= 0 && ch1 <= 100 && ch2 >= 0 && ch2 <= 100) {
            setChannelPower(1, ch1);
            setChannelPower(2, ch2);

            lastServerCmdMs  = millis();
            isFailsafeActive = false;
            failsafeHeatApplied = false;   // server đã điều khiển, không phải sưởi nền

            int avgApplied = (ch1 + ch2) / 2;
            sendAck(cmd_id, "applied", avgApplied, "");
            Serial.printf("Server cmd -> Ch1: %d%% | Ch2: %d%%\n", ch1, ch2);
        } else {
            sendAck(cmd_id, "ignored", -1, "Cong suat khong nam trong 0..100");
        }
    }
}

// ==================== KẾT NỐI WIFI & BROKER ====================

void connectWifi() {
    if (WiFi.status() == WL_CONNECTED) return;
    if (millis() - lastWifiRetryMs < 5000) return;
    lastWifiRetryMs = millis();

    Serial.println("WiFi: Dang ket noi...");
    WiFi.mode(WIFI_STA);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
}

void connectMqtt() {
    if (WiFi.status() != WL_CONNECTED || mqttClient.connected()) return;
    if (millis() - lastMqttRetryMs < 5000) return;
    lastMqttRetryMs = millis();

    char clientId[32];
    snprintf(clientId, sizeof(clientId), "brooder_%s", device_code.c_str());
    Serial.printf("MQTT: Dang ket noi (%s)...\n", clientId);

    // LWT: Broker tự động công bố tin này nếu ESP32 mất mạng đột ngột
    String lwtPayload = "{\"status\":\"offline\",\"device_code\":\"" + device_code + "\"}";

    if (mqttClient.connect(clientId, MQTT_USER, MQTT_PASS,
                           topic_lwt, 1, true, lwtPayload.c_str())) {
        Serial.println("MQTT: Da ket noi thanh cong");

        mqttClient.subscribe(topic_power, 1);

        // Báo online có giữ tin (retained)
        String onlinePayload = "{\"status\":\"online\",\"device_code\":\"" + device_code + "\"}";
        mqttClient.publish(topic_status, (const uint8_t*)onlinePayload.c_str(), onlinePayload.length(), true);

        // Đẩy ngay gói telemetry và heartbeat đầu tiên
        sendTelemetry();
        sendHeartbeat();
    } else {
        Serial.printf("MQTT: Ket noi that bai, rc=%d\n", mqttClient.state());
    }
}

// ==================== KHỞI TẠO (SETUP) ====================

void setup() {
    Serial.begin(115200);
    delay(200);

    pinMode(STATUS_LED, OUTPUT);
    digitalWrite(STATUS_LED, LOW);

#if POWER_ENABLE_PIN >= 0
    pinMode(POWER_ENABLE_PIN, OUTPUT);
    digitalWrite(POWER_ENABLE_PIN, LOW);
#endif

    // Lấy device_code từ MAC nếu để trống
    if (strlen(DEVICE_CODE) > 0) {
        device_code = String(DEVICE_CODE);
    } else {
        uint8_t mac[6];
        WiFi.macAddress(mac);
        char buf[32];
        snprintf(buf, sizeof(buf), "esp-%02X%02X%02X", mac[3], mac[4], mac[5]);
        device_code = String(buf);
    }

    // Khởi tạo các topic MQTT
    snprintf(topic_power,     sizeof(topic_power),     "cfarm/brooder-%s/power",     device_code.c_str());
    snprintf(topic_telemetry, sizeof(topic_telemetry), "cfarm/brooder-%s/telemetry", device_code.c_str());
    snprintf(topic_heartbeat, sizeof(topic_heartbeat), "cfarm/brooder-%s/heartbeat", device_code.c_str());
    snprintf(topic_status,    sizeof(topic_status),    "cfarm/brooder-%s/status",    device_code.c_str());
    snprintf(topic_lwt,       sizeof(topic_lwt),       "cfarm/brooder-%s/lwt",       device_code.c_str());
    snprintf(topic_ack,       sizeof(topic_ack),       "cfarm/brooder-%s/cmd_ack",   device_code.c_str());

    Serial.printf("\n=================================\n");
    Serial.printf("CFarm Brooder Actuator v%s: %s\n", FIRMWARE_VERSION, device_code.c_str());
    Serial.printf("=================================\n");

    mqttClient.setServer(MQTT_SERVER, MQTT_PORT);
    mqttClient.setCallback(mqttCallback);
    // 2.1.0: heartbeat ~180B hôm nay, nhưng mặc định PubSubClient 256B —
    // thêm trường nào đó là publish fail im lặng. Pattern cố định của đàn:
    // ev_sensor:516, dual_sht40:659, mother_sensor 1.0.4.
    mqttClient.setBufferSize(512);
    mqttClient.setKeepAlive(90);
    mqttClient.setSocketTimeout(3);

    // Watchdog phần cứng 30s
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

    // Khi khởi động: tắt sưởi 0% chờ server kết nối
    setChannelPower(1, 0);
    setChannelPower(2, 0);

    connectWifi();
}

// ==================== VÒNG LẶP CHÍNH (LOOP) ====================

void loop() {
    esp_task_wdt_reset();

    // 1. Quản lý kết nối mạng
    if (WiFi.status() != WL_CONNECTED) {
        connectWifi();
    } else if (!mqttClient.connected()) {
        connectMqtt();
    } else {
        mqttClient.loop();
    }

    unsigned long now = millis();

    // 2. SƯỞI NỀN KHI MẤT SERVER (FAILSAFE)
    // Mất Wi-Fi, rớt MQTT HOẶC quá 60s không có lệnh -> tự ghim
    // FAILSAFE_POWER_PCT (80%) mỗi kênh, chạy 24/7 (xem docstring).
    // Server sống lại -> trả quyền điều khiển ngay, về 0%.
    bool isServerAlive = (WiFi.status() == WL_CONNECTED)
                         && mqttClient.connected()
                         && (lastServerCmdMs > 0)
                         && (now - lastServerCmdMs < SERVER_TIMEOUT_MS);

    if (!isServerAlive && !isFailsafeActive) {
        isFailsafeActive = true;
        Serial.println(">>> MAT SERVER <<< Kich hoat Failsafe");
    }

    if (isServerAlive && isFailsafeActive) {
        isFailsafeActive = false;
        Serial.println("<<< SERVER ONLINE >>> Huy bo Failsafe");
    }

    if (isFailsafeActive) {
        // Mất server: bật sưởi nền liên tục mỗi kênh (24/7, không gate giờ).
        if (!failsafeHeatApplied || powerCh1Pct != FAILSAFE_POWER_PCT || powerCh2Pct != FAILSAFE_POWER_PCT) {
            Serial.printf("  --> Failsafe: Bat suoi nen %d%%/kenh (lien tuc, 24/7)\n", FAILSAFE_POWER_PCT);
            setChannelPower(1, FAILSAFE_POWER_PCT);
            setChannelPower(2, FAILSAFE_POWER_PCT);
            failsafeHeatApplied = true;
        }
    } else {
        // Server đã sống lại: trả quyền điều khiển.
        if (failsafeHeatApplied) {
            Serial.println("  --> Server online, tra quyen dieu khien");
            setChannelPower(1, 0);
            setChannelPower(2, 0);
            failsafeHeatApplied = false;
        }
    }

    // 3. Gửi Telemetry mỗi 2 giây (công suất thực tế, phục vụ vẽ biểu đồ & PID feedback)
    if (now - lastTelemetryMs >= TELEMETRY_INTERVAL_MS) {
        sendTelemetry();
        lastTelemetryMs = now;
    }

    // 4. Gửi Heartbeat mỗi 30 giây (báo sống, sóng Wi-Fi RSSI, bộ nhớ)
    if (now - lastHeartbeatMs >= HEARTBEAT_INTERVAL_MS) {
        sendHeartbeat();
        lastHeartbeatMs = now;
    }

    // 5. Đèn LED hiển thị trực quan
    if (isFailsafeActive) {
        // Mất server / Chạy sưởi nền: Nháy chậm 1 giây
        digitalWrite(STATUS_LED, (now / 1000) % 2);
    } else if (mqttClient.connected()) {
        // Bình thường nhận lệnh server: Sáng đứng
        digitalWrite(STATUS_LED, HIGH);
    } else {
        // Mất kết nối mạng / Đang kết nối lại: Nháy nhanh 200ms
        digitalWrite(STATUS_LED, (now / 200) % 2);
    }

    delay(10);
}