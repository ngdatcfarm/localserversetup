/**
 * =========================================================
 * CFarm EV-Sensor Firmware (outdoor ambient T/RH)
 * =========================================================
 * One SHT40 mounted OUTSIDE the barn. Belongs to no barn —
 * every barn references it. It is the independent T_ambient
 * term in the MANIFEST anchor feedforward relationship:
 *
 *     P*_eff = P*_base + k * (T_ref - T_ambient)
 *
 * which was previously approximated by in-barn SHT40 readings.
 * Those sit inside the very wall whose heat loss defines the
 * balance point, so they are not air temperature.
 *
 * Do NOT reintroduce the old closed form `P* = 393.2 - 11.7 * T_ambient`.
 * Its 11.7 %/degC coefficient was fit on 44 hourly points that were the
 * same daily curve sampled three times, so hour-of-day and outdoor
 * temperature were collinear. Against this barn it predicts 59.7% at
 * 28.5 degC ambient where the zone actually holds 45-47%. See the
 * rationale in src/iot/ambient_feedforward.py:14-31.
 *
 * Server contract (scripts/104_ev_sensor.sql, src/iot/mqtt_listener.py):
 *   cfarm/{code}/sensor     QoS 0, 60s
 *       {device_code, temperature, humidity, rssi, timestamp}
 *   cfarm/{code}/heartbeat  30s
 *       {device_code, firmware_version, firmware_name, device_type,
 *        uptime_seconds, wifi_rssi, free_heap, ip_address, local_mqtt}
 *       ^ device_type MUST be "ev_sensor". The server falls back to
 *         device_type_id 4 ("mixed") on an unknown code, SILENTLY, and
 *         the reading then lands in `sensor_data` with barn_id=NULL —
 *         corrupting the sensor_hourly aggregate. Do not rename it.
 *   cfarm/{code}/lwt        QoS 1, retained — broker publishes on
 *       abrupt session end. keepAlive 90 -> broker timeout 135s.
 *
 * NOTE the sensor payload deliberately carries NO `device_type`: the
 * server routes EV readings from the DB, not the payload. See
 * _store_ev_reading / _get_device_id in mqtt_listener.py.
 *
 * `timestamp` is millis() (uptime), NOT epoch. The server uses its own
 * receive time and ignores this field.
 *
 * DO NOT publish on cfarm/+/telemetry — the brooder controller owns it.
 *
 * Version: 1.0.2
 * =========================================================
 */

#include <WiFi.h>

// Compile-time attempt at a bigger buffer. Do NOT rely on this alone —
// Arduino IDE caches compiled library objects per board, not per sketch, so
// a PubSubClient.o previously built for another sketch (where this macro
// was absent) gets reused and bufferSize stays 256. setup() therefore also
// calls mqtt.setBufferSize(512) at runtime, which always wins.
#define MQTT_MAX_PACKET_SIZE 512

#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <Update.h>

#include <Wire.h>
#include <Adafruit_SHT4x.h>

#include <esp_task_wdt.h>

// ======================================================
// WIFI
// ======================================================

const char* WIFI_SSID = "Dat Lim";
const char* WIFI_PASSWORD = "hoilamgi";

// ======================================================
// DEVICE
// ======================================================

const char* DEVICE_CODE = "esp32-6517";
const char* DEVICE_TYPE = "ev_sensor";

// ======================================================
// MQTT (local only — cloud DB sync archived 2026-09-07)
// ======================================================

const char* LOCAL_MQTT_SERVER = "192.168.1.9";
const int LOCAL_MQTT_PORT = 1884;

const char* LOCAL_MQTT_USER = "cfarm_device";
const char* LOCAL_MQTT_PASS = "cfarm_device_2026";

// ======================================================
// FIRMWARE
// ======================================================

const char* FIRMWARE_VERSION = "1.0.2";
const char* FIRMWARE_NAME = "esp32_ev_sensor";

// ======================================================
// PINS
// ======================================================

#define I2C_SDA 21
#define I2C_SCL 22
#define STATUS_LED 2

// ======================================================
// TIMING
// ======================================================

// 60s. Outdoor air changes slowly; a faster cadence only inflates
// ev_sensor_data (400-day retention) without adding information.
const unsigned long SENSOR_INTERVAL_MS = 60000;

// 30s. Must be well under the 135s broker timeout so a single dropped
// MQTT packet can never fire the LWT on a live device. That bug bit
// esp32_dual_sht40 v1.0.2 (keepAlive 60 + 60s heartbeat) — see its v1.0.3
// header. Do not raise this without raising keepAlive to match.
const unsigned long HEARTBEAT_INTERVAL_MS = 30000;

// 30min, then a high-heat pulse followed by a settle window. Outdoors
// this is not a nicety: the SHT40 sits in an open enclosure and dew will
// saturate it. A saturated SHT40 reads 100% RH and stops tracking
// temperature, which silently corrupts the ambient reference. The SHT4x
// internal heater drives off moisture.
//
// The pulse is SHT4X_HIGH_HEATER_1S, a command the sensor executes while
// it measures — so the reading it returns is a POST-pulse die temperature,
// not air temperature. Hence the settle window below.
//
// v1.0.0 got this wrong in a way that destroyed the data. See
// serviceHeater() and the guard block below.
const unsigned long SHT40_HEATER_MS = 1800000;
const unsigned long SHT40_HEATER_DURATION = 30000;

const unsigned long WIFI_RETRY_MS = 10000;
const unsigned long MQTT_RETRY_MS = 5000;
const unsigned long WDT_TIMEOUT_S = 120;

// ======================================================
// PLAUSIBILITY GUARD
// ======================================================
//
// These bounds are for an OUTDOOR sensor in south-east Asia, NOT a generic
// range. v1.0.0 used -30..80 to mirror the server's CHECK constraint, which
// is calibrated for barn probes. That let a physically impossible 55 degC
// through: on 2026-10-03, 345 of 594 stored rows (58%) read 54.7-56.6 degC,
// with none between 33.4 and 54.7. The server CHECK (-30..80) accepted all
// of them, so firmware was the only line of defence and it was too wide.
//
// Vietnam's record outdoor extremes are comfortably inside -10..50, so a
// reading outside this band is instrument error, not weather. Raising these
// numbers re-opens the same hole; do it only with a real reading to justify
// it. The genuine failure mode to guard is dew, not weather.
const float TEMP_MIN_PLAUSIBLE = -10.0;
const float TEMP_MAX_PLAUSIBLE = 50.0;
const float RH_MIN_PLAUSIBLE = 0.0;
const float RH_MAX_PLAUSIBLE = 100.0;

// ======================================================
// SENSOR / STATE
// ======================================================

Adafruit_SHT4x sht4;

float temperature = 0;
float humidity = 0;

bool sensorOk = false;
uint32_t sensorFailCount = 0;
uint32_t lastGoodReadMs = 0;
bool everRead = false;

bool heaterSettling = false;
unsigned long heaterSettleStartMs = 0;

unsigned long lastSensorSendMs = 0;
unsigned long lastHeartbeatMs = 0;
unsigned long lastHeaterMs = 0;
unsigned long lastWifiRetryMs = 0;
unsigned long lastMqttRetryMs = 0;

bool otaPending = false;
char otaUrl[256];

// ======================================================
// CLIENTS
// ======================================================

WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);

// ======================================================
// TOPICS
// ======================================================

char TOPIC_CMD[64];
char TOPIC_SENSOR[64];
char TOPIC_HEARTBEAT[64];
char TOPIC_LWT[64];

void buildTopics() {
    snprintf(TOPIC_CMD,        sizeof(TOPIC_CMD),        "cfarm/%s/cmd",       DEVICE_CODE);
    snprintf(TOPIC_SENSOR,     sizeof(TOPIC_SENSOR),     "cfarm/%s/sensor",    DEVICE_CODE);
    snprintf(TOPIC_HEARTBEAT,  sizeof(TOPIC_HEARTBEAT),  "cfarm/%s/heartbeat", DEVICE_CODE);
    snprintf(TOPIC_LWT,        sizeof(TOPIC_LWT),        "cfarm/%s/lwt",       DEVICE_CODE);
}

// ======================================================
// WIFI / MQTT
// ======================================================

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

    if (mqtt.connect(DEVICE_CODE, LOCAL_MQTT_USER, LOCAL_MQTT_PASS,
                     TOPIC_LWT, 1, true, lwtPayload)) {
        Serial.println("MQTT: local connected");
        mqtt.subscribe(TOPIC_CMD);
    } else {
        Serial.printf("MQTT: local FAIL rc=%d\n", mqtt.state());
    }
}

// ======================================================
// SENSOR
// ======================================================

void initSensors() {
    Wire.begin(I2C_SDA, I2C_SCL);
    if (sht4.begin()) {
        Serial.println("SHT40: OK");
    } else {
        Serial.println("SHT40: FAIL (continuing, will retry)");
    }
}

void readSensors() {
    sensors_event_t humidityEvent;
    sensors_event_t tempEvent;

    if (!sht4.getEvent(&humidityEvent, &tempEvent)) {
        sensorOk = false;
        sensorFailCount++;
        if (sensorFailCount % 10 == 0) {
            Serial.println("SHT40: read fail, re-initialising");
            sht4.begin();
        }
        return;
    }

    float t = tempEvent.temperature;
    float h = humidityEvent.relative_humidity;

    if (isnan(t) || isnan(h)
        || t < TEMP_MIN_PLAUSIBLE || t > TEMP_MAX_PLAUSIBLE
        || h < RH_MIN_PLAUSIBLE   || h > RH_MAX_PLAUSIBLE) {
        sensorOk = false;
        sensorFailCount++;
        Serial.printf("SHT40: implausible reading T=%.2f RH=%.2f — not publishing\n", t, h);
        return;
    }

    temperature = t;
    humidity = h;
    sensorOk = true;
    everRead = true;
    lastGoodReadMs = millis();
    if (sensorFailCount) sensorFailCount = 0;
}

// Condensation heater. Read the library before touching this.
//
// Adafruit_SHT4x::setHeater() is:
//     void setHeater(sht4x_heater_t heat) { _heater = heat; }
// It only stores a mode. The command is sent on the NEXT getEvent(), and
// readTemp() never clears _heater afterwards. This library version has no
// heaterDisable() — SHT4X_NO_HEATER via setHeater() is the only off switch.
//
// v1.0.0 called setHeater(SHT4X_HIGH_HEATER_1S) and then set heaterSettling
// and returned early for 30s without reading. Consequence:
//   - the pulse never ran during the settle window, so dew was never driven
//     off at the moment it was supposed to happen;
//   - the first ordinary read 30s later carried the heater mode, executed a
//     1.1s high-heat pulse, and returned the POST-pulse die temperature
//     (~55 degC) as if it were air temperature;
//   - _heater stayed set, so EVERY subsequent read did the same. Forever.
//
// The fix is all three parts. Dropping any one of them reinstates the bug:
//   1. arm the heater mode;
//   2. issue a throwaway read, because that is what actually executes the
//      command — arming alone does nothing;
//   3. disarm immediately, because nothing else ever will.
void serviceHeater(unsigned long now) {
    if (heaterSettling) {
        // Wrap-safe: a difference against a start stamp stays correct across
        // the ~49.7-day millis() rollover. The v1.0.0 form compared against an
        // absolute deadline (now >= end), which fails on rollover.
        if (now - heaterSettleStartMs >= SHT40_HEATER_DURATION) {
            heaterSettling = false;
            Serial.println("SHT40: settle window over, readings resumed");
        }
        return;
    }
    if (now - lastHeaterMs < SHT40_HEATER_MS) return;
    lastHeaterMs = now;

    if (!sensorOk) return;

    Serial.println("SHT40: condensation heater pulse (kicks dew)");

    // 1. arm
    sht4.setHeater(SHT4X_HIGH_HEATER_1S);

    // 2. execute — arming alone only stores the mode, it sends nothing
    sensors_event_t dummyHum, dummyTemp;
    sht4.getEvent(&dummyHum, &dummyTemp);

    // 3. disarm — readTemp() will not do this for us
    sht4.setHeater(SHT4X_NO_HEATER);

    heaterSettling = true;
    heaterSettleStartMs = now;
}

// ======================================================
// PUBLISH
// ======================================================

void sendSensorData() {
    if (!sensorOk) {
        Serial.println("SENSOR: skipped (no good reading)");
        return;
    }

    StaticJsonDocument<256> doc;
    doc["device_code"] = DEVICE_CODE;
    doc["temperature"] = temperature;
    doc["humidity"] = humidity;
    doc["rssi"] = (int)WiFi.RSSI();
    doc["timestamp"] = millis();

    char buffer[256];
    size_t n = serializeJson(doc, buffer);

    if (mqtt.connected()) {
        if (!mqtt.publish(TOPIC_SENSOR, (const uint8_t*)buffer, n)) {
            Serial.printf("SENSOR: PUBLISH FAILED (%u bytes, bufsize=%u)\n",
                          (unsigned)n, mqtt.getBufferSize());
            return;
        }
    }
    Serial.printf("SENSOR: %.2f degC %.1f%% RH\n", temperature, humidity);
}

void sendHeartbeat() {
    StaticJsonDocument<384> doc;

    doc["device_code"] = DEVICE_CODE;
    doc["firmware_version"] = FIRMWARE_VERSION;
    doc["firmware_name"] = FIRMWARE_NAME;
    doc["device_type"] = DEVICE_TYPE;
    doc["uptime_seconds"] = millis() / 1000;
    doc["wifi_rssi"] = WiFi.RSSI();
    doc["free_heap"] = ESP.getFreeHeap();
    doc["ip_address"] = WiFi.localIP().toString();
    doc["local_mqtt"] = mqtt.connected();
    doc["sensor_ok"] = sensorOk;
    doc["sensor_fail_count"] = sensorFailCount;

    char buffer[384];
    size_t n = serializeJson(doc, buffer);

    if (!mqtt.connected()) {
        Serial.println("HEARTBEAT: not connected, skipped");
        return;
    }
    if (!mqtt.publish(TOPIC_HEARTBEAT, (const uint8_t*)buffer, n)) {
        Serial.printf("HEARTBEAT: PUBLISH FAILED (%u bytes, bufsize=%u) — raise setBufferSize\n",
                      (unsigned)n, mqtt.getBufferSize());
    }
}

// ======================================================
// COMMAND / OTA
// ======================================================

void performOta(const char* url) {
    Serial.printf("OTA: starting download from %s\n", url);
    mqtt.disconnect();

    HTTPClient http;
    if (!http.begin(url)) {
        Serial.println("OTA: URL invalid");
        return;
    }
    int httpCode = http.GET();
    if (httpCode != HTTP_CODE_OK) {
        Serial.printf("OTA: HTTP %d\n", httpCode);
        http.end();
        return;
    }
    int contentLength = http.getSize();
    if (contentLength <= 0) {
        Serial.println("OTA: invalid size");
        http.end();
        return;
    }
    if (!Update.begin(contentLength)) {
        Serial.println("OTA: begin failed");
        http.end();
        return;
    }

    WiFiClient* stream = http.getStreamPtr();
    uint8_t buffer[1024];
    int writtenTotal = 0;
    unsigned long lastDataMs = millis();

    while (http.connected() && writtenTotal < contentLength) {
        esp_task_wdt_reset();
        size_t available = stream->available();
        if (available) {
            int n = stream->readBytes(buffer, min((int)available, (int)sizeof(buffer)));
            if (n > 0) {
                Update.write(buffer, n);
                writtenTotal += n;
                lastDataMs = millis();
            }
        }

        // Do not spin forever if the network stalls mid-download.
        if (millis() - lastDataMs > 10000) {
            Serial.println("OTA: timeout waiting for data - stopping loop");
            break;
        }

        delay(1);
    }

    if (!Update.end() || !Update.isFinished()) {
        Serial.println("OTA: write failed (or timeout)");
        http.end();
        return;
    }

    Serial.println("OTA: SUCCESS");
    http.end();
    delay(1000);
    ESP.restart();
}

void handleCommand(JsonDocument& doc) {
    const char* action = doc["action"] | "";

    if (strcmp(action, "ping") == 0) {
        Serial.println("PING");
    } else if (strcmp(action, "ota") == 0) {
        const char* url = doc["url"] | "";
        if (strlen(url) > 0) {
            strncpy(otaUrl, url, sizeof(otaUrl) - 1);
            otaUrl[sizeof(otaUrl) - 1] = '\0';
            otaPending = true;
            Serial.println("OTA: queued");
        }
    }
}

void mqttCallback(char* topic, byte* payload, unsigned int length) {
    StaticJsonDocument<256> doc;
    if (deserializeJson(doc, payload, length) == DeserializationError::Ok) {
        handleCommand(doc);
    }
}

// ======================================================
// SETUP
// ======================================================

void setup() {
    Serial.begin(115200);

    pinMode(STATUS_LED, OUTPUT);
    digitalWrite(STATUS_LED, LOW);

    buildTopics();
    initSensors();

    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.persistent(false);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

    mqtt.setServer(LOCAL_MQTT_SERVER, LOCAL_MQTT_PORT);
    mqtt.setCallback(mqttCallback);

    mqtt.setBufferSize(512);
    Serial.printf("MQTT: buffer size = %u bytes\n", mqtt.getBufferSize());

    mqtt.setKeepAlive(90);
    mqtt.setSocketTimeout(3);

    esp_task_wdt_config_t wdt_config = {
        .timeout_ms = WDT_TIMEOUT_S * 1000,
        .idle_core_mask = (1 << portNUM_PROCESSORS) - 1,
        .trigger_panic = true
    };
    if (esp_task_wdt_reconfigure(&wdt_config) != ESP_OK) {
        Serial.println("WDT: reconfigure failed");
    } else {
        Serial.printf("WDT: timeout set to %ds\n", WDT_TIMEOUT_S);
    }
    esp_task_wdt_add(NULL);

    Serial.printf("EV-Sensor ready: %s (%s v%s)  T guard %.0f..%.0f C\n",
                  DEVICE_CODE, FIRMWARE_NAME, FIRMWARE_VERSION,
                  TEMP_MIN_PLAUSIBLE, TEMP_MAX_PLAUSIBLE);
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

    if (otaPending) {
        otaPending = false;
        performOta(otaUrl);
    }

    serviceHeater(now);
    if (heaterSettling) {
        delay(1);
        return;   // die is still hot from the pulse — readings are garbage
    }

    if (now - lastSensorSendMs >= SENSOR_INTERVAL_MS) {
        lastSensorSendMs = now;
        readSensors();
        sendSensorData();
    }

    if (now - lastHeartbeatMs >= HEARTBEAT_INTERVAL_MS) {
        lastHeartbeatMs = now;
        sendHeartbeat();
    }

    delay(1);
}
