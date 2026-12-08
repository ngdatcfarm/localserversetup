/**
 * =========================================================
 * CFarm Bat-8 Relay Firmware — v1.1.0
 * Date: 2026-12-08
 *
 * v1.1.0: per-channel ON-CAP WATCHDOG (self-protection without pairing
 * knowledge — tarp channel pairs live in the server's bats table).
 * Static relay state for tarp duty is OFF, so any channel stuck ON beyond
 * RELAY_MAX_ON_MS is abnormal → forced OFF + /status (source
 * "fw_watchdog") + /diagnostic (relay_watchdog_off). The constant is
 * substituted per device by generate_child_firmware from the bound bats'
 * timeout_seconds; 0 disables. "Two channels of one tarp ON together"
 * (loss of the server interlock) is NOT detectable here by design — the
 * server cross-checks heartbeat relay_states against the pairing.
 *
 * 8-channel relay controller, LOCAL-ONLY by design. Forked from
 * esp32_relay_8ch_hybrid v2.0.2, skeleton aligned with
 * esp32_dual_sht40 v1.0.4 (the repo's reference implementation).
 *
 * ── Why a fork, not a patch ──────────────────────────────
 *   relay_8ch hybrid v2.0.2 carries a bundle of live issues:
 *     - subscribes a parallel cloud broker that was ARCHIVED (a public
 *       IP hard-coded in the source) → reconnect retry every 5 s forever
 *     - OTA poll targets the wrong port (:8443) and polls every 5 min
 *     - no watchdog
 *     - publish failures are silent (return value ignored)
 *     - relay cmd parse can crash: strcmp() on a possibly-null pointer
 *       and bool-coercion of the string "on" → wrong OFF
 *     - no command ack, no way to learn the real relay state
 *   This firmware fixes all of them and talks ONLY to the local broker.
 *   Board esp-18909 (relay_8ch, bat 13-16 nested) stays on the old
 *   firmware — this type is for NEW boards.
 *
 * ── Behavior contract ────────────────────────────────────
 *   - Reboot → all relays OFF (no NVS persistence — deliberate,
 *     agreed with operator).
 *   - Every executed relay command echoes back on TWO topics:
 *       cfarm/{code}/status   {"channel":N,"state":"on|off","source":"device"(+"seq") }
 *                             → feeds device_states → relay grid UI
 *       cfarm/{code}/cmd_ack  {"device_code","action":"relay","channel","state","ok"}
 *                             → flips the matching device_commands row
 *     Echoed seq/cmd_id are copied from the command ONLY when present —
 *     never invented (cmd_id belongs to the brooder cmd_ack_tracker).
 *   - OTA is push-only: the server sends {"action":"ota","url":...} on
 *     the cmd topic; relative URLs are prefixed with SERVER_URL.
 *
 * ── GPIO (8-channel relay board) ─────────────────────────
 *   RELAY_PINS = {18, 19, 21, 22, 23, 25, 26, 27}, active-LOW
 *   (digitalWrite HIGH = relay OFF). STATUS_LED = GPIO 2.
 *
 * ── Topic layout ──────────────────────────────────────────
 *   publish: cfarm/{code}/heartbeat (30 s), /status, /cmd_ack,
 *            /lwt (retained online; broker fires retained offline will)
 *   subscribe: cfarm/{code}/cmd (relay / ping / ota)
 *
 * Place at firmware/esp32_bat_relay_8ch/esp32_bat_relay_8ch.ino.
 * =========================================================
 */

#include <Arduino.h>
#include <WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <Update.h>
#include <esp_task_wdt.h>
#include <esp_system.h>

// ======================================================
// USER CONFIG — DEVICE_CODE is substituted by the server's
// generate_child_firmware (regex on `const char* DEVICE_CODE = "..."`).
// ======================================================

const char* WIFI_SSID     = "Dat Lim TN";
const char* WIFI_PASSWORD = "hoilamgi";

const char* DEVICE_CODE = "esp-XXXXX";
const char* DEVICE_TYPE = "bat_relay_8ch";

// Local MQTT broker ONLY — this firmware must never reference a cloud
// broker (the archived remote caused the hybrid's reconnect churn).
const char* MQTT_SERVER   = "192.168.1.9";
const int   MQTT_PORT     = 1884;
const char* MQTT_USER     = "cfarm_device";
const char* MQTT_PASS     = "cfarm_device_2026";

// HTTP base — server's trigger_ota sends a RELATIVE download path
// ("/api/firmware/download/{id}") and HTTPClient rejects it; prefix here
// (pattern: esp32_dual_sht40 v1.0.4 / esp32_mother_sensor 1.0.4).
const char* SERVER_URL    = "http://192.168.1.9:8002";

const char* FIRMWARE_VERSION = "1.1.0";
const char* FIRMWARE_NAME    = "esp32_bat_relay_8ch";

// ======================================================
// PINS
// ======================================================

const int RELAY_PINS[8]  = {18, 19, 21, 22, 23, 25, 26, 27};
const char* RELAY_NAMES[8] = {
    "relay1", "relay2", "relay3", "relay4",
    "relay5", "relay6", "relay7", "relay8"
};
#define STATUS_LED 2

bool relayStates[8] = {false, false, false, false, false, false, false, false};
// v1.1.0: millis() at which each channel went ON (0 = not ON). Drives the
// ON-cap watchdog — the only firmware-side protection, deliberately
// pairing-agnostic (pair knowledge belongs to the server's bats table).
unsigned long onSinceMs[8] = {0, 0, 0, 0, 0, 0, 0, 0};

// ======================================================
// TIMING
// ======================================================

const unsigned long HEARTBEAT_INTERVAL_MS = 30000;   // 30 s
const unsigned long WIFI_RETRY_MS         = 10000;
const unsigned long MQTT_RETRY_MS         = 5000;
const unsigned long WDT_TIMEOUT_S         = 120;     // panic = reboot on hang
const unsigned long OTA_TIMEOUT_MS        = 300000;  // 5 min download cap

// v1.1.0 — per-channel ON-cap watchdog. A barn-tarp relay is only ever
// ON while the motor travels; a static state is OFF. So "channel ON for
// longer than the full stroke + margin" is ALWAYS abnormal, whatever the
// channel pairing is (pairing lives in the server's bats table, NOT in
// firmware — the watchdog needs no pairing knowledge). When a channel
// crosses the cap: force OFF, echo /status (source fw_watchdog) and
// /diagnostic relay_watchdog_off.
// The server's generate_child_firmware substitutes this constant per
// device: (max bats.timeout_seconds of bound bats + 60 s margin).
// 0 disables the watchdog (device not driving tarps).
const unsigned long RELAY_MAX_ON_MS = 300000;

// ======================================================
// OBJECTS
// ======================================================

WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);

unsigned long lastHeartbeatMs = 0;
unsigned long lastWifiRetryMs = 0;
unsigned long lastMqttRetryMs = 0;

// Deferred publishes — NEVER call mqtt.publish() from inside the MQTT
// callback (re-entrancy on the same client). The callback serializes the
// payload into these buffers, raises a flag, and loop() does the publish.
bool     statusPending = false;
char     statusPayload[256];
bool     ackPending = false;
char     ackPayload[256];
// v1.1.0: watchdog echoes get their OWN slots so a forced-OFF can never
// clobber a command echo in flight (and vice versa).
bool     wdStatusPending = false;
char     wdStatusPayload[256];
bool     diagPending = false;
char     diagPayload[256];

// OTA (push-only)
bool otaPending = false;
char otaUrl[256];

// Topics
char TOPIC_CMD[64];
char TOPIC_HEARTBEAT[64];
char TOPIC_STATUS[64];
char TOPIC_ACK[64];
char TOPIC_DIAG[64];
char TOPIC_LWT[64];

// ======================================================
// RELAY OUTPUT (active-LOW board: HIGH = OFF)
// ======================================================

void initRelays() {
    for (int i = 0; i < 8; i++) {
        pinMode(RELAY_PINS[i], OUTPUT);
        digitalWrite(RELAY_PINS[i], HIGH);   // OFF
        relayStates[i] = false;
    }
    Serial.println("RELAY: all 8 channels OFF (boot default, no NVS)");
}

void setRelay(int index, bool state) {
    if (index < 0 || index >= 8) return;
    relayStates[index] = state;
    onSinceMs[index] = state ? millis() : 0;   // v1.1.0 watchdog clock
    digitalWrite(RELAY_PINS[index], state ? LOW : HIGH);
}

// ======================================================
// WIFI / MQTT
// ======================================================

void buildTopics() {
    snprintf(TOPIC_CMD,       sizeof(TOPIC_CMD),       "cfarm/%s/cmd",       DEVICE_CODE);
    snprintf(TOPIC_HEARTBEAT, sizeof(TOPIC_HEARTBEAT), "cfarm/%s/heartbeat", DEVICE_CODE);
    snprintf(TOPIC_STATUS,    sizeof(TOPIC_STATUS),    "cfarm/%s/status",    DEVICE_CODE);
    snprintf(TOPIC_ACK,       sizeof(TOPIC_ACK),       "cfarm/%s/cmd_ack",   DEVICE_CODE);
    snprintf(TOPIC_DIAG,      sizeof(TOPIC_DIAG),      "cfarm/%s/diagnostic", DEVICE_CODE);
    snprintf(TOPIC_LWT,       sizeof(TOPIC_LWT),       "cfarm/%s/lwt",       DEVICE_CODE);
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
    // Retained offline will — broker publishes it if our session dies.
    char lwtPayload[160];
    snprintf(lwtPayload, sizeof(lwtPayload),
             "{\"status\":\"offline\",\"device_code\":\"%s\"}", DEVICE_CODE);
    if (mqtt.connect(DEVICE_CODE, MQTT_USER, MQTT_PASS,
                     TOPIC_LWT, 1, true, lwtPayload)) {
        Serial.println("MQTT: local connected");
        mqtt.subscribe(TOPIC_CMD);
        // Clear any stale retained "offline" will immediately: publish
        // our online state retained on the same LWT topic. The server's
        // _handle_lwt recognizes status=="online" and treats it as a
        // presence bump, never an offline flip.
        char onlinePayload[160];
        snprintf(onlinePayload, sizeof(onlinePayload),
                 "{\"status\":\"online\",\"device_code\":\"%s\"}", DEVICE_CODE);
        if (!mqtt.publish(TOPIC_LWT, onlinePayload, true)) {
            Serial.printf("PUB FAIL lwt-online rc=%d\n", mqtt.state());
        }
    } else {
        Serial.printf("MQTT: local FAIL rc=%d\n", mqtt.state());
    }
}

// ======================================================
// COMMAND HANDLING (relay / ping / ota)
// ======================================================

// Unified state coercion — the hybrid treated string "on" as false in
// the {"relay":...,"state":...} branch and toggled relays OFF by
// mistake. Accepts bool / int / "on"|"true"|"1" (and the negatives).
bool parseStateVariant(JsonVariantConst v, bool& out) {
    if (v.is<bool>()) { out = v.as<bool>(); return true; }
    if (v.is<int>())  { out = v.as<int>() != 0; return true; }
    if (v.is<const char*>()) {
        const char* s = v.as<const char*>();
        if (strcasecmp(s, "on") == 0 || strcasecmp(s, "true") == 0 ||
            strcmp(s, "1") == 0) { out = true; return true; }
        if (strcasecmp(s, "off") == 0 || strcasecmp(s, "false") == 0 ||
            strcmp(s, "0") == 0) { out = false; return true; }
    }
    return false;
}

// Serialize the /status + /cmd_ack echo for one applied relay command.
// seq/cmd_id are copied from the incoming command ONLY when present —
// inventing a cmd_id would poison the brooder cmd_ack_tracker namespace.
void queueStatusAndAck(int channel, bool state, JsonDocument& cmdDoc) {
    const char* stateStr = state ? "on" : "off";

    StaticJsonDocument<256> sdoc;
    sdoc["channel"] = channel;
    sdoc["state"]   = stateStr;
    sdoc["source"]  = "device";
    if (cmdDoc["seq"].is<int>()) sdoc["seq"] = cmdDoc["seq"].as<int>();
    size_t n = serializeJson(sdoc, statusPayload, sizeof(statusPayload));
    statusPending = (n > 0 && n < sizeof(statusPayload));
    if (!statusPending) Serial.println("SERIALIZE FAIL status payload");

    StaticJsonDocument<256> adoc;
    adoc["device_code"] = DEVICE_CODE;
    adoc["action"]      = "relay";
    adoc["channel"]     = channel;
    adoc["state"]       = stateStr;
    adoc["ok"]          = true;
    if (cmdDoc["seq"].is<int>())    adoc["seq"] = cmdDoc["seq"].as<int>();
    if (cmdDoc["cmd_id"].is<int>()) adoc["cmd_id"] = cmdDoc["cmd_id"].as<int>();
    size_t m = serializeJson(adoc, ackPayload, sizeof(ackPayload));
    ackPending = (m > 0 && m < sizeof(ackPayload));
    if (!ackPending) Serial.println("SERIALIZE FAIL ack payload");
}

void handleRelayCommand(JsonDocument& doc) {
    int index = -1;

    // Format 1: {"action":"relay","relay":"relayN","state":...}
    JsonVariantConst relayV = doc["relay"];
    if (relayV.is<const char*>()) {
        const char* relayName = relayV.as<const char*>();
        for (int i = 0; i < 8; i++) {
            if (strcmp(relayName, RELAY_NAMES[i]) == 0) { index = i; break; }
        }
    }
    // Format 2: {"action":"relay","channel":N,"state":"on|off"}
    else if (doc["channel"].is<int>()) {
        int channel = doc["channel"].as<int>();
        if (channel >= 1 && channel <= 8) index = channel - 1;
    }

    bool state;
    if (index < 0 || !parseStateVariant(doc["state"], state)) {
        Serial.println("CMD relay: INVALID channel or state — ignored");
        return;
    }

    setRelay(index, state);
    Serial.printf("CMD relay: ch%d => %s\n", index + 1, state ? "ON" : "OFF");
    queueStatusAndAck(index + 1, state, doc);
}

void handlePing(JsonDocument& doc) {
    Serial.println("CMD: ping");
    StaticJsonDocument<256> adoc;
    adoc["device_code"] = DEVICE_CODE;
    adoc["action"]      = "ping";
    adoc["ok"]          = true;
    adoc["uptime_seconds"] = millis() / 1000;
    if (doc["seq"].is<int>())    adoc["seq"] = doc["seq"].as<int>();
    if (doc["cmd_id"].is<int>()) adoc["cmd_id"] = doc["cmd_id"].as<int>();
    size_t n = serializeJson(adoc, ackPayload, sizeof(ackPayload));
    ackPending = (n > 0 && n < sizeof(ackPayload));
}

void handleCommand(JsonDocument& doc) {
    const char* action = doc["action"] | "";
    if (strcmp(action, "relay") == 0) {
        handleRelayCommand(doc);
    } else if (strcmp(action, "ping") == 0) {
        handlePing(doc);
    } else if (strcmp(action, "ota") == 0) {
        const char* url = doc["url"] | "";
        if (strlen(url) > 0) {
            // Relative download path from trigger_ota → absolute.
            if (url[0] == '/') {
                snprintf(otaUrl, sizeof(otaUrl), "%s%s", SERVER_URL, url);
            } else {
                strncpy(otaUrl, url, sizeof(otaUrl) - 1);
                otaUrl[sizeof(otaUrl) - 1] = '\0';
            }
            otaPending = true;   // deferred — flash runs in loop()
            Serial.printf("CMD: OTA queued: %s\n", otaUrl);
        }
    } else {
        Serial.printf("CMD: unknown action '%s'\n", action);
    }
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
// PUBLISHERS (all 2-arg publish — publish(topic, buf, len) would bind
// to the `retained` overload and truncate; new_device_checklist trap)
// ======================================================

void publishPendingEcho() {
    if (!statusPending && !ackPending && !wdStatusPending && !diagPending) return;
    if (!mqtt.connected()) {
        // Command was applied locally but the echo is lost — log loudly
        // so the operator can see why the UI row stays 'sent'.
        Serial.println("PUB FAIL echo: MQTT offline — status/ack dropped");
        statusPending = false;
        ackPending = false;
        wdStatusPending = false;
        diagPending = false;
        return;
    }
    // v1.1.0: watchdog echoes go out FIRST — a forced-OFF truth matters
    // more than an older command echo.
    if (wdStatusPending) {
        wdStatusPending = false;
        if (!mqtt.publish(TOPIC_STATUS, wdStatusPayload)) {
            Serial.printf("PUB FAIL wd-status rc=%d\n", mqtt.state());
        }
    }
    if (diagPending) {
        diagPending = false;
        if (!mqtt.publish(TOPIC_DIAG, diagPayload)) {
            Serial.printf("PUB FAIL diagnostic rc=%d\n", mqtt.state());
        }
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

    JsonArray states = doc.createNestedArray("relay_states");
    for (int i = 0; i < 8; i++) states.add(relayStates[i]);

    char buf[1024];
    size_t n = serializeJson(doc, buf, sizeof(buf));
    if (n == 0 || n >= sizeof(buf)) {
        // Overflow gate — serializeJson truncates silently otherwise.
        Serial.printf("HEARTBEAT SERIALIZATION FAIL n=%u\n", (unsigned)n);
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
// ON-CAP WATCHDOG (v1.1.0 — pairing-agnostic self-protection)
// ======================================================

// The watchdog echoes use single slots. Two channels of one stuck pair
// cross the cap on the SAME loop tick (they went ON within a few ms of
// each other), so the next trip must not overwrite an un-flushed echo —
// the skipped /status would leave the UI showing a channel ON that is
// physically OFF. Called from loop() context only (never the MQTT
// callback), so a direct publish here is safe.
void flushWatchdogEcho() {
    if (!wdStatusPending && !diagPending) return;
    if (mqtt.connected()) {
        if (wdStatusPending) {
            wdStatusPending = false;
            if (!mqtt.publish(TOPIC_STATUS, wdStatusPayload)) {
                Serial.printf("PUB FAIL wd-status rc=%d\n", mqtt.state());
            }
        }
        if (diagPending) {
            diagPending = false;
            if (!mqtt.publish(TOPIC_DIAG, diagPayload)) {
                Serial.printf("PUB FAIL diagnostic rc=%d\n", mqtt.state());
            }
        }
    } else {
        wdStatusPending = false;
        diagPending = false;
        Serial.println("PUB FAIL watchdog echo: MQTT offline — dropped");
    }
}

void checkRelayWatchdog() {
    if (RELAY_MAX_ON_MS == 0) return;   // disabled by device config
    unsigned long now = millis();
    for (int i = 0; i < 8; i++) {
        if (!relayStates[i] || onSinceMs[i] == 0) continue;
        unsigned long onMs = now - onSinceMs[i];
        if (onMs <= RELAY_MAX_ON_MS) continue;

        Serial.printf("WATCHDOG: ch%d ON %lums > cap %lums -> forced OFF\n",
                      i + 1, onMs, RELAY_MAX_ON_MS);
        setRelay(i, false);   // clears onSinceMs[i] — capture onMs first
        flushWatchdogEcho();  // emit the PREVIOUS trip before reusing slots

        StaticJsonDocument<256> sdoc;
        sdoc["channel"] = i + 1;
        sdoc["state"]   = "off";
        sdoc["source"]  = "fw_watchdog";
        size_t n = serializeJson(sdoc, wdStatusPayload, sizeof(wdStatusPayload));
        wdStatusPending = (n > 0 && n < sizeof(wdStatusPayload));

        // Server already persists this as last_diagnostic_event on the
        // device row (_store_diagnostic) — zero server change to surface
        // the trip to the operator.
        StaticJsonDocument<256> ddoc;
        ddoc["device_code"] = DEVICE_CODE;
        ddoc["device_type"] = DEVICE_TYPE;
        ddoc["event_type"]  = "relay_watchdog_off";
        ddoc["uptime_s"]    = now / 1000;
        JsonObject det = ddoc.createNestedObject("details");
        det["channel"]   = i + 1;
        det["on_ms"]     = onMs;
        det["cap_ms"]    = RELAY_MAX_ON_MS;
        size_t m = serializeJson(ddoc, diagPayload, sizeof(diagPayload));
        diagPending = (m > 0 && m < sizeof(diagPayload));
    }
}

// ======================================================
// OTA (push-only — no periodic poll)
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
    if (contentLength <= 0 || !Update.begin(contentLength)) {
        Serial.println("OTA: invalid size or begin() failed");
        http.end();
        return;
    }

    WiFiClient* stream = http.getStreamPtr();
    uint8_t buf[1024];
    int written = 0;
    unsigned long startMs = millis();
    while (http.connected() && written < contentLength) {
        esp_task_wdt_reset();
        if (millis() - startMs > OTA_TIMEOUT_MS) {
            Serial.println("OTA: timeout — abort");
            Update.abort();
            http.end();
            return;
        }
        int avail = stream->available();
        if (avail > 0) {
            int readBytes = stream->readBytes(buf, min(avail, (int)sizeof(buf)));
            if (readBytes > 0) {
                written += Update.write(buf, readBytes);
            }
        }
        delay(1);
    }
    if (!Update.end() || !Update.isFinished()) {
        Serial.printf("OTA: write incomplete (%s)\n", Update.errorString());
        http.end();
        return;
    }
    Serial.println("OTA: success, restarting in 1s");
    http.end();
    delay(1000);
    ESP.restart();
}

// ======================================================
// SETUP
// ======================================================

void setup() {
    Serial.begin(115200);
    pinMode(STATUS_LED, OUTPUT);
    digitalWrite(STATUS_LED, LOW);

    Serial.println();
    Serial.println("=== CFarm Bat-8 Relay v1.1.0 (local-only) ===");
    Serial.printf("Device: %s (type=%s)\n", DEVICE_CODE, DEVICE_TYPE);

    buildTopics();
    initRelays();

    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.persistent(false);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

    mqtt.setServer(MQTT_SERVER, MQTT_PORT);
    mqtt.setCallback(mqttCallback);
    // keepalive 90 s → broker timeout 135 s; heartbeat every 30 s keeps
    // the session visibly alive (dual_sht40 v1.0.3 / brooder v1.4.5 fix).
    mqtt.setKeepAlive(90);
    mqtt.setSocketTimeout(3);
    mqtt.setBufferSize(1024);

    // Watchdog — esp_task_wdt_init is a NO-OP on Core 3.x (already
    // configured at boot); reconfigure is the documented way (checklist A5).
    esp_task_wdt_config_t wdt_config = {
        .timeout_ms = WDT_TIMEOUT_S * 1000,
        .idle_core_mask = (1 << portNUM_PROCESSORS) - 1,
        .trigger_panic = true
    };
    if (esp_task_wdt_reconfigure(&wdt_config) != ESP_OK) {
        Serial.println("WDT reconfigure FAIL");
    }
    esp_task_wdt_add(NULL);

    connectMqtt();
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

    // Deferred command echoes (published OUTSIDE the MQTT callback).
    publishPendingEcho();

    // v1.1.0: ON-cap watchdog — runs every loop tick (~1ms), so the cap
    // overshoot is one loop iteration, not a timer-alignment window.
    checkRelayWatchdog();

    // OTA — flash runs here, never inside the callback.
    if (otaPending) {
        otaPending = false;
        performOta(otaUrl);
        // If OTA failed we are disconnected — reconnect promptly.
        connectMqtt();
    }

    if (now - lastHeartbeatMs >= HEARTBEAT_INTERVAL_MS) {
        lastHeartbeatMs = now;
        publishHeartbeat();
    }

    delay(1);
}
