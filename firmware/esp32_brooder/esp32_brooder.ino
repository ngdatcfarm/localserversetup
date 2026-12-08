/**
 * =========================================================
 * CFarm ESP32 Brooder Actuator Firmware
 * Version: 2.1.0 - Pure Actuator + NTP Time Awareness
 *
 * Thay đổi v2.1.0 (so với v2.0.1):
 *   - Tích hợp NTP (SNTP) để ESP32 luôn biết giờ chính xác,
 *     độc lập với Server. Đảm bảo Failsafe Window (18:30-07:00)
 *     được thực thi đúng ngay cả khi Server chết hoặc ESP32 reboot.
 *   - Nâng FAILSAFE_POWER_PCT từ 50% lên 75% dựa trên thực nghiệm
 *     chuồng 400m², gà day 1-3, khối tích nhiệt lớn.
 *   - Giữ nguyên triết lý Pure Actuator: KHÔNG SHT40, KHÔNG PID local.
 *
 * Wire protocol (matches CFarm brooder v2.x server contract):
 *   - Server -> /power     : {cmd_id?, ch1?, ch2?, power?, ts?}
 *   - Firmware -> /cmd_ack : {device_code, cmd_id, status, applied_pct, msg?}
 *   - Firmware -> /telemetry (2s) : {device_code, device_type, power, power_ch1, power_ch2, mode, failsafe, uptime_s}
 *   - Firmware -> /heartbeat (30s) : {device_code, device_type, firmware, status, wifi_rssi, free_heap, ip, uptime_s}
 *   - Firmware -> /status (retained) : {status, device_code}
 *   - Firmware -> /lwt (retained)    : {status: "offline", device_code}
 *
 * Luồng hoạt động:
 *   1. Chấp hành lệnh: Nhận % từ server qua /power -> xuất DAC -> gửi /cmd_ack.
 *   2. Báo cáo chuỗi thời gian (2s): Đẩy % thực tế đang chạy lên /telemetry.
 *   3. Báo cáo sức khỏe (30s): Báo trạng thái online, RSSI, heap lên /heartbeat.
 *   4. Cơ chế Failsafe: Mất mạng/server > 60s -> tự ghim 75% mỗi chảo chống rét.
 *      CHỈ chạy trong khung 18:30-07:00 giờ Việt Nam.
 *      Ngoài khung giờ: tắt hẳn 0% để tránh quá nhiệt ban ngày.
 *   5. Lớp an toàn cơ khí: Rơ-le nhiệt bimetal 38°C ngắt L line bảo vệ quá nhiệt (phần cứng).
 *
 * v2.1.0 design contract:
 *   - Pure actuator: KHÔNG đọc SHT40, KHÔNG tính PID local, KHÔNG cache NVS.
 *   - Server là single source of truth cho zone_temp, setpoint, profile, lệnh.
 *   - Failsafe chỉ là safety net tối thiểu (mất /power > 60s -> 75% mỗi chảo).
 *   - NTP đảm bảo ESP32 biết giờ để đóng/mở Failsafe Window chính xác.
 *   - cmd_id là optional correlation hint; firmware acks khi cmd_id != 0
 *     nhưng KHÔNG dùng để gate control.
 *   - Trade-off: nếu server die hàng giờ, gà vẫn được giữ ấm ở mức 75%
 *     trong khung giờ đêm. Bimetal 38°C bảo vệ quá nhiệt.
 * =========================================================
 */

#include <WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <esp_task_wdt.h>
#include <time.h>  // NTP / SNTP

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

// ==================== CẤU HÌNH NTP (ĐỒNG HỒ MẠNG) ====================
// Đảm bảo ESP32 luôn biết giờ chính xác, độc lập với Server.
// Nếu Server chết hoặc ESP32 reboot, NTP vẫn cung cấp giờ đúng
// để Failsafe Window (18:30-07:00) được thực thi chính xác.

const char* NTP_SERVER       = "pool.ntp.org";
const long  GMT_OFFSET_SEC   = 7 * 3600;  // UTC+7 (Việt Nam)
const int   DAYLIGHT_OFFSET  = 0;          // Việt Nam không dùng DST

// ==================== CHU KỲ & THÔNG SỐ AN TOÀN ====================

const unsigned long SERVER_TIMEOUT_MS     = 60000;   // 60 giây không thấy /power -> Kích hoạt Failsafe

// Mức sưởi nền an toàn khi mất server.
// ĐƯỜNG TÍNH: hằng số này là TRÊN MỖI KÊNH DAC (0-100% = 1500W/kênh).
// Zone có 2 chảo → tổng = 2 × giá trị này.
//   75% → 1125W/kênh = 2250W tổng
// Lịch sử: 20% → 40% (2026-09-27) → 50% (2026-09-30) → 75% (2026-11-15)
// 75% được chọn dựa trên thực nghiệm chuồng 400m², gà day 1-3,
// khối tích nhiệt lớn, cần bù nhiệt mạnh vào ban đêm.
const int           FAILSAFE_POWER_PCT    = 75;

// Khung giờ được phép chạy sưởi nền khi mất server — GIỜ VIỆT NAM (UTC+7, không DST).
// Trong khung: bật FAILSAFE_POWER_PCT liên tục. Ngoài khung: tắt hẳn 0%.
const uint16_t      FAILSAFE_WIN_START_MIN = 18 * 60 + 30;   // 18:30
const uint16_t      FAILSAFE_WIN_END_MIN   = 7 * 60;         // 07:00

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

// Clock seed từ Server (fallback khi NTP không khả dụng)
bool         haveClockSeed = false;
uint16_t     clockSeedMin  = 0;      // phút trong ngày giờ VN tại thời điểm hạt giống
unsigned long clockSeedMs  = 0;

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

// ==================== ĐỒNG HỒ & KHUNG GIỜ SƯỞI NỀN ====================

// Cập nhật hạt giống đồng hồ từ trường `ts` của payload /power.
// `ts` là ISO-8601 UTC, ví dụ "2026-09-30T10:15:30.123456+00:00".
// Chỉ lấy giờ (ký tự 11-12) rồi cộng 7 — độ chính xác phút không quan trọng.
void seedClockFromIso(const char* ts) {
    if (!ts || strlen(ts) < 13) return;
    if (ts[10] != 'T' && ts[10] != ' ') return;      // bảo đảm đúng vị trí giờ
    int utcH = (ts[11] - '0') * 10 + (ts[12] - '0');
    if (utcH < 0 || utcH > 23) return;
    clockSeedMin = (uint16_t)(((utcH + 7) % 24) * 60);   // UTC+7, VN không có DST
    clockSeedMs  = millis();
    haveClockSeed = true;
}

// Lấy phút trong ngày theo giờ Việt Nam.
// Ưu tiên 1: NTP (chính xác, độc lập Server).
// Ưu tiên 2: Clock seed từ Server (fallback khi mất Internet).
// Ưu tiên 3: Trả về -1 (không biết giờ) -> coi như ban đêm (an toàn cho gà).
int currentVnMinuteOfDay() {
    // Ưu tiên 1: NTP
    struct tm timeinfo;
    if (getLocalTime(&timeinfo)) {
        return (timeinfo.tm_hour * 60) + timeinfo.tm_min;
    }

    // Ưu tiên 2: Clock seed từ Server
    if (haveClockSeed) {
        unsigned long elapsedMin = (millis() - clockSeedMs) / 60000UL;
        return (int)((clockSeedMin + elapsedMin) % 1440);
    }

    // Ưu tiên 3: Không biết giờ -> mặc định là ban đêm (an toàn)
    return -1;
}

// Có được phép chạy sưởi nền lúc này không.
// Không lấy được giờ -> coi như ban đêm (bật sưởi nền). Chọn hướng an toàn cho gà.
bool inFailsafeWindow() {
    int m = currentVnMinuteOfDay();
    if (m < 0) return true;  // Không biết giờ -> mặc định ban đêm (an toàn)
    // Khung giờ vượt qua nửa đêm: 18:30 -> 07:00
    return (m >= (int)FAILSAFE_WIN_START_MIN) || (m < (int)FAILSAFE_WIN_END_MIN);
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

            // Hạt giống đồng hồ từ `ts` — fallback khi NTP không khả dụng.
            if (doc["ts"].is<const char*>()) {
                seedClockFromIso(doc["ts"].as<const char*>());
            }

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

    // Khởi tạo NTP để ESP32 luôn biết giờ chính xác
    configTime(GMT_OFFSET_SEC, DAYLIGHT_OFFSET, NTP_SERVER);
    Serial.println("NTP: Da cau hinh dong bo thoi gian (UTC+7)");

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
    // Mất Wi-Fi, rớt MQTT HOẶC quá 60s không có lệnh -> tự quyết định.
    // CHỈ chạy trong khung 18:30-07:00 giờ VN; ngoài khung thì tắt hẳn.
    // Chạy liên tục 75% mỗi kênh (không cycling) dựa trên thực nghiệm.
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

    // Đánh giá LIÊN TỤC: NTP/clock seed vẫn chạy sau khi server chết,
    // nên server chết lúc 17:00 thì heater vẫn tự bật đúng 18:30
    // và tự tắt đúng 07:00.
    bool wantFailsafeHeat = isFailsafeActive && inFailsafeWindow();

    if (wantFailsafeHeat) {
        // Trong khung giờ đêm: Bật 75% liên tục mỗi kênh
        if (!failsafeHeatApplied || powerCh1Pct != FAILSAFE_POWER_PCT || powerCh2Pct != FAILSAFE_POWER_PCT) {
            Serial.printf("  --> Failsafe: Bat suoi nen %d%%/kenh (lien tuc)\n", FAILSAFE_POWER_PCT);
            setChannelPower(1, FAILSAFE_POWER_PCT);
            setChannelPower(2, FAILSAFE_POWER_PCT);
            failsafeHeatApplied = true;
        }
    } else {
        // Ngoài khung giờ (ban ngày) hoặc Server đã sống lại: Tắt sưởi
        if (failsafeHeatApplied) {
            if (!isServerAlive) {
                Serial.println("  --> Ngoai khung 18:30-07:00, TAT heater (ban ngay)");
            } else {
                Serial.println("  --> Server online, tra quyen dieu khien");
            }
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