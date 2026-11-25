/**
 * =========================================================
 * CFarm Lux-Dimmer Firmware ("não ánh sáng")
 * =========================================================
 * Two MOSFET power channels (D4184) driven by PWM, plus a BH1750 (GY-30)
 * lux sensor. One unit per barn. The server decides the brightness; this
 * board only writes a duty cycle and reports back what it wrote — the
 * same split the brooder uses ("server is sole authority, firmware is a
 * dumb actuator").
 *
 * ── ACTIVE-HIGH. Read this before touching the polarity. ──────────
 * GPIO HIGH = light ON. `duty = pct * 4095 / 100`, with NO inversion.
 * The reflex to carry over from the relay boards ("invert for the relay
 * board") applied here converts the failsafe from 90% into 0% — i.e. it
 * silently turns the insurance policy into the exact failure it was
 * bought to prevent: a barn in the dark because the server went away.
 *
 * ── FAILSAFE ──────────────────────────────────────────────────────
 * FAILSAFE_PCT is a PAIR with the constant of the same name in
 * src/iot/dimmer_service.py. Nothing enforces that they match across the
 * process boundary — only these comments do. If you change one, change
 * both, or the audit trail will claim the device is doing something the
 * server never asked for.
 *
 * Accepted consequences of a 90% failsafe:
 *   - Losing the server at 22:00 leaves the barn lit at 90% all night.
 *     That is deliberate. A circadian schedule exists to avoid exactly
 *     that, and the alternative — dark barns — is worse.
 *   - Booting at 02:00 lights the barn at 90% and holds it there until
 *     the server's first command arrives, because this board has no RTC
 *     and cannot know night from day. With RESEND_INTERVAL_S at 60s
 *     that is normally one dispatch cycle, but a server that is also
 *     down means the barn stays at 90% indefinitely. The alternative
 *     is booting to 0%, i.e. dark barns on every power cut.
 *   - For the first ~200ms after reset the GPIO is high-Z and the lamp
 *     state is undefined. The D4184 module carries its own 10k gate
 *     pull-down, so in practice the lamp is off for that window rather
 *     than latched. Software cannot control it; the hardware does.
 *
 * ── Server contract (scripts/108_dimmer_brain.sql) ─────────────────
 *   cfarm/{code}/cmd        <- {"action":"dim","pct":80,"mode":"open_loop","seq":412}
 *                              {"action":"ping"} | {"action":"ota",...}
 *   cfarm/{code}/sensor     QoS 0, 60s
 *       {device_code, lux, applied_pct, mode, seq, rssi, timestamp}
 *       ^ ALL on /sensor, deliberately. `applied_pct` must NOT go out on
 *         /status: that path returns early when `channel` is absent
 *         (dropping the ack with no log line at all) and writes
 *         device_states when `channel` is present, which grows two fake
 *         relay switches on the /devices page — a boolean column that
 *         has nowhere to put "90%" vs "10%".
 *   cfarm/{code}/heartbeat  30s — + applied_pct, mode, failsafe, lux_ok
 *   cfarm/{code}/lwt        QoS 1, retained
 *
 * `timestamp` is millis() (uptime), NOT epoch. The server uses its own
 * receive time.
 *
 * DO NOT publish on cfarm/+/telemetry — the brooder controller owns it.
 *
 * ── Change log ───────────────────────────────────────────────────
 * 1.0.1
 *   - PWM 20 kHz -> 4 kHz. The D4184 is gate-resistor driven, not pin
 *     driven; 20 kHz bought nothing and cost switching loss and EMI.
 *     4 kHz is still 4x above poultry flicker fusion.
 *   - FAILSAFE: the transition into FS_LOST no longer waits 30s before
 *     applying. The reapply clock is backdated one interval so the
 *     guard fires on the next pass. (The cause was this off-by-one,
 *     NOT a millis() overflow — unsigned subtraction is wrap-safe.)
 *   - connectMqtt() no longer resets lastCmdAtMs. Broker liveness is
 *     not evidence the server still has an opinion.
 *   - Removed the blocking 15s connectWiFi() and the manual retry.
 *     WiFi.begin() runs once; setAutoReconnect owns it.
 *   - setup(): applyPct(FAILSAFE_PCT) moved to immediately after
 *     ledcAttach. The old pinMode/digitalWrite(HIGH)-before-ledcAttach
 *     order was overwritten by ledcAttach itself, producing a dark
 *     window while the BH1750 was initialised.
 *   - MQTT_RETRY_MS 5s -> 20s, socket timeout 3s -> 2s.
 *
 *   The change that matters is on the SERVER side, not here: 1.0.0 had
 *   a dead-man's switch with a change-only command channel, so any
 *   schedule holding one value for more than two minutes walked the
 *   device into its 90% failsafe. dimmer_service.py now RESENDs every
 *   60s (RESEND_INTERVAL_S). Do not lower CMD_TIMEOUT_MS without
 *   lowering that.
 *
 * Version: 1.0.3
 *   - The device was reconnecting every ~20 minutes and never subscribing.
 *     Broker log, 2026-10-15 07:44:41 UTC: CONNACK sent, socket closed,
 *     no "Received SUBSCRIBE" in between. A session that never subscribes
 *     receives no commands, so the failsafe timer runs to 90% while the
 *     server keeps publishing on schedule.
 *   - subscribe() return value was discarded. Failure now drops the
 *     session instead of leaving a live-but-deaf socket that the reconnect
 *     guard reads as healthy.
 *   - Added a session-stale watchdog (MQTT_SESSION_STALE_MS). mqtt.connected()
 *     reports the TCP socket, not the MQTT session, and publish() ignores
 *     write() failures, so a half-open session could read as healthy
 *     forever. The board now tears the session down after 100s with zero
 *     inbound packets and rebuilds it. 100s sits above the 60s resend and
 *     below the broker's 135s give-up, so the LWT still cannot fire first.
 *   - A publish failure now drops the session ONLY when the packet fit the
 *     buffer. Too-large is a sketch bug; reconnecting over it would turn a
 *     one-line fix into a reconnect storm.
 *
 * Version: 1.0.2
 *   - CMD_TIMEOUT_MS 120s -> 300s. A 27-minute site-wide WiFi stall
 *     produced two broker gaps (4m43s, 2m01s) that each latched the barn
 *     into the 90% failsafe even though the server never stopped sending.
 *     See the note on CMD_TIMEOUT_MS for the trade this makes.
 * =========================================================
 */

#include <WiFi.h>

// Compile-time attempt at a bigger buffer. Do NOT rely on this alone —
// Arduino IDE caches compiled library objects per board, not per sketch,
// so a PubSubClient.o previously built for another sketch (where this
// macro was absent) gets reused and bufferSize stays 256. setup() also
// calls mqtt.setBufferSize() at runtime, which always wins.
#define MQTT_MAX_PACKET_SIZE 512

#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <Wire.h>
#include <BH1750.h>

#include <esp_task_wdt.h>

// ======================================================
// WIFI
// ======================================================

const char* WIFI_SSID = "Dat Lim";
const char* WIFI_PASSWORD = "hoilamgi";

// ======================================================
// DEVICE
// ======================================================

const char* DEVICE_CODE = "esp32-7999";
const char* DEVICE_TYPE = "dimmer_brain";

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

const char* FIRMWARE_VERSION = "1.0.3";
const char* FIRMWARE_NAME = "esp32_lux_dimmer";

// ======================================================
// PINS  —  see the ACTIVE-HIGH banner at the top of this file
// ======================================================

#define PWM_CH1   25   // MOSFET board A
#define PWM_CH2   26   // MOSFET board B
#define I2C_SDA   21
#define I2C_SCL   22
#define STATUS_LED 2

// 4 kHz, not 20 kHz.
//
// The D4184 is switched by a gate resistor (~1 kΩ on the module), not
// driven by the pin. Every edge is therefore an RC transition, not a
// CMOS edge, and pushing the frequency up buys no perceptible
// improvement in anything that matters here — the output is a lamp
// ballast's DC input being chopped, and the ballast smooths whatever
// arrives. It costs real switching loss in the MOSFET and real EMI
// radiated from the gate loop for nothing.
//
// Going the other way is not free either: poultry flicker fusion sits
// around 80-125 Hz for chickens and up to ~1 kHz for high-contrast
// sources, so anything above ~1 kHz is safely invisible to the birds
// and 4 kHz is four times past that with margin to spare.
//
// Both channels share one frequency; that is a physical limit of the
// LEDC PWM peripheral on core 3.x (one timer per speed).
const uint32_t PWM_FREQ_HZ = 4000;
const uint8_t  PWM_BITS     = 12;
const uint32_t PWM_MAX      = (1UL << PWM_BITS) - 1;   // 4095

// ======================================================
// FAILSAFE
// ======================================================

// PAIRS with FAILSAFE_PCT in src/iot/dimmer_service.py. See the banner.
const uint8_t FAILSAFE_PCT = 90;

// How long the board may go without a `dim` command before it stops
// trusting the last one and drives FAILSAFE_PCT itself.
//
// This board cannot tell "the server wants 45% and has nothing new to
// say" from "the server is gone" — both arrive as silence. So the
// server must never be silent for this long, and that is a contract,
// not a hope: RESEND_INTERVAL_S (60s) in src/iot/dimmer_service.py
// re-publishes the current percentage whether or not it moved. Keep
// the two in step; CMD_TIMEOUT_MS < RESEND_INTERVAL_S means a barn
// runs at 90% for a schedule nobody ordered, and CMD_TIMEOUT_MS too
// small means a single dropped packet triggers it.
//
// 120s -> 300s in v1.0.2. Measured on the live barn: during a 27-minute
// site-wide WiFi stall the board dropped off the broker for 4m43s and for
// 2m01s in two separate windows, and BOTH latched it into FS_LOST at 90%.
// The server never missed a beat (716 commands, max gap 75s), so neither
// latch was justified — they were a network blip being read as a dead
// server.
//
// The trade being made deliberately: FS_LOST is a ONE-SHOT latch, not a
// recurring action, so raising the timeout costs at most 5 minutes of
// stale lighting ONCE per outage. That is the cheap half of the bargain.
// The expensive half is real and worth stating: if the server truly dies
// while the barn is dark, the lamp now stays dark for 5 minutes instead of
// 2. That is the whole point of FAILSAFE_PCT existing, so this is a
// judgement call, not a free win — 300s is chosen because the observed
// blips are measured, while "5 minutes of darkness" is not.
//
// Note the LWT now fires first (keepAlive 90 -> broker gives up at 135s).
// That is the correct ordering and was not the intent before: the LWT
// means THIS BOARD stopped talking, which is a different failure from
// "the board is alive and the server has gone quiet".
const unsigned long CMD_TIMEOUT_MS = 300000;

// Re-apply FAILSAFE_PCT this often while in FS_LOST. A reboot inside the
// outage window must come back lit; a single apply at the transition
// would not survive a brownout loop.
const unsigned long FAILSAFE_REAPPLY_MS = 30000;

// ======================================================
// TIMING
// ======================================================

const unsigned long SENSOR_INTERVAL_MS = 60000;

// 30s, well under the 135s broker timeout, so one dropped packet can
// never fire the LWT on a live device.
const unsigned long HEARTBEAT_INTERVAL_MS = 30000;

// WiFi is never retried by hand. WiFi.begin() is called once in setup()
// and setAutoReconnect(true) owns it from there; see loop().
const unsigned long MQTT_RETRY_MS = 20000;

// How long the session may go with ZERO inbound packets before it is
// declared dead and torn down on purpose.
//
// This exists because publish() cannot do the job. PubSubClient reports
// connected() straight from the TCP socket, and a half-open socket —
// broker session gone, NAT silent, no FIN either way — still reads as
// connected on both ends. Worse, publish() ignores write() failures, so
// it returns true while the bytes sit in a send buffer that goes nowhere.
// The board then sits there believing it is healthy, subscribed, and in
// command: mqtt.connected() is true so loop() never reconnects, and the
// failsafe timer runs down to 90% with the server never having stopped
// sending. Receive-side traffic is the only honest liveness signal
// available, so measure that instead.
//
// Sizing: must exceed the server's resend interval (RESEND_INTERVAL_S =
// 60s, observed worst gap 75s) with margin, and must stay below the
// broker's own 135s give-up — otherwise the LWT fires first and the server
// records the board as offline before we get to reconnect cleanly.
const unsigned long MQTT_SESSION_STALE_MS = 100000;

const unsigned long WDT_TIMEOUT_S = 120;

// ======================================================
// FAILSAFE STATE MACHINE
// ======================================================
//
//   FS_BOOT ──first valid dim──> FS_COMMANDED
//      │                            │
//      └── timeout ────────────────┴──> FS_LOST
//                                       (holds FAILSAFE_PCT, re-applies
//                                        every 30s, publishes once)
//
// Any valid `dim` returns to FS_COMMANDED immediately.

enum FailsafeState { FS_BOOT, FS_COMMANDED, FS_LOST };

FailsafeState fsState      = FS_BOOT;
unsigned long lastCmdAtMs  = 0;
unsigned long lastFailsafePublishMs = 0;
bool          failsafePublishDone   = false;

// Last time ANY packet arrived from the broker, stamped in mqttCallback().
// Deliberately not "last command": a ping or an unrelated publish proves
// the session is alive just as well, and this is a link check, not a
// command check. Set on a successful subscribe too, otherwise the clock
// would start at boot and condemn the first session that simply never
// happened yet.
unsigned long lastRxMs     = 0;

// ======================================================
// OUTPUT STATE
// ======================================================

uint8_t appliedPct  = 0;     // what the hardware is actually driven to
int     lastCommandSeq = -1;
int     ackSeq         = -1;  // seq echoed back on /sensor
char    mode[16]       = "open_loop";

BH1750 lightSensor;

// ======================================================
// TOPICS / STATE
// ======================================================

char TOPIC_SENSOR[64];
char TOPIC_HEARTBEAT[64];
char TOPIC_CMD[64];
char TOPIC_LWT[64];

unsigned long lastSensorSendMs   = 0;
unsigned long lastHeartbeatMs    = 0;
unsigned long lastMqttRetryMs    = 0;

WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);

// ======================================================
// HELPERS
// ======================================================

void buildTopics() {
    snprintf(TOPIC_SENSOR,    sizeof(TOPIC_SENSOR),    "cfarm/%s/sensor",    DEVICE_CODE);
    snprintf(TOPIC_HEARTBEAT, sizeof(TOPIC_HEARTBEAT), "cfarm/%s/heartbeat", DEVICE_CODE);
    snprintf(TOPIC_CMD,       sizeof(TOPIC_CMD),       "cfarm/%s/cmd",       DEVICE_CODE);
    snprintf(TOPIC_LWT,       sizeof(TOPIC_LWT),       "cfarm/%s/lwt",       DEVICE_CODE);
}

/**
 * The ONLY place that writes to the MOSFETs.
 *
 * Command path, failsafe path and boot path all funnel through here so
 * the three cannot drift apart. Keeping each of them writing its own
 * ledcWrite() call is how a board ends up where the failsafe is 90% in
 * code and 0% on the wire.
 *
 * pct is clamped here, not only at the call sites — a clamp that only
 * guards the MQTT parser still lets a future caller skip it.
 */
void applyPct(uint8_t pct) {
    if (pct > 100) pct = 100;
    uint32_t duty = ((uint32_t)pct * PWM_MAX) / 100;   // ACTIVE-HIGH
    ledcWrite(PWM_CH1, duty);
    ledcWrite(PWM_CH2, duty);
    if (pct != appliedPct) {
        Serial.printf("PWM: %u%% -> duty %lu\n", pct, (unsigned long)duty);
    }
    appliedPct = pct;
}

/**
 * WiFi is started once, here, and then left alone.
 *
 * There is deliberately no retry helper. The obvious version of one —
 * `WiFi.disconnect()` then `WiFi.begin()` on a timer — is the worst
 * possible thing to do here: it tears down a healthy association to
 * find out whether it still works, so a board on a stable link
 * re-handshakes forever and never gets a settled IP. setAutoReconnect
 * already retries, and it retries the right way (react to a real
 * disconnect, not on a schedule).
 *
 * loop() therefore only READS WiFi.status(), to drive the status LED
 * and to gate the MQTT reconnect.
 */
void startWiFi() {
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.persistent(false);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    Serial.printf("WIFI: joining '%s' (auto-reconnect on)\n", WIFI_SSID);
}

void connectMqtt() {
    if (mqtt.connected() || WiFi.status() != WL_CONNECTED) return;
    Serial.printf("MQTT: connecting to %s:%d\n", LOCAL_MQTT_SERVER, LOCAL_MQTT_PORT);
    if (mqtt.connect(DEVICE_CODE, LOCAL_MQTT_USER, LOCAL_MQTT_PASS,
                     TOPIC_LWT, 1, true, "offline")) {
        // Subscribe is the one step that separates a working session from
        // a deaf one, and it is the one that fails silently: PubSubClient
        // tears the socket down on a write error, so the board can come
        // back holding a live TCP connection that is subscribed to
        // absolutely nothing — and nothing downstream would ever notice.
        // The reconnect guard sees "connected", so the board waits out the
        // rest of its life for commands that cannot arrive, and the
        // failsafe duly lights the barn to 90%.
        //
        // Broker evidence, 2026-10-15 07:44:41 UTC — CONNACK sent, then the
        // socket closed with no SUBSCRIBE ever seen in between:
        //   New client connected as esp32-7999 (p4, c1, k90)
        //   Sending CONNACK to esp32-7999 (0, 0)
        //   Client esp32-7999 [34238] disconnected: connection closed by
        //   client.
        // A healthy session two minutes later shows "Received SUBSCRIBE"
        // and the 60s command starts being delivered. This board was
        // reconnecting every ~20 minutes and never subscribing.
        if (!mqtt.subscribe(TOPIC_CMD)) {
            Serial.printf("MQTT: SUBSCRIBE FAILED (state=%d) — dropping session\n",
                          mqtt.state());
            mqtt.disconnect();
            return;
        }
        lastRxMs = millis();
        Serial.printf("MQTT: connected + subscribed, buffer=%u bytes\n",
                      mqtt.getBufferSize());
        // Back in FS_BOOT: the command we were running before the outage
        // is no longer trusted, and the timer below keeps running.
        //
        // lastCmdAtMs is deliberately NOT reset here. It used to be, and
        // that granted a fresh CMD_TIMEOUT_MS of trust purely because
        // the broker came back — i.e. the board would sit at whatever
        // it was last told for another two minutes while the server
        // said nothing, then drop to 90%. Broker liveness is not
        // evidence that the server has an opinion. Only a `dim`
        // command restores trust, and only in handleCommand().
        fsState = FS_BOOT;
    } else {
        Serial.printf("MQTT: connect failed, rc=%d\n", mqtt.state());
    }
}

// ======================================================
// PUBLISHERS
// ======================================================

void sendSensorData() {
    float lux = lightSensor.readLightLevel();

    // BH1750 signals its own failures as negative values: -1.0 on an I2C
    // read failure, -2.0 when unconfigured. Those are error sentinels,
    // not measurements. Forwarding them is how a broken sensor produces
    // a plausible-looking lux row; this is the same mistake that made
    // 58% of the esp32_ev_sensor v1.0.0 readings unusable.
    //
    // A reading of exactly 0.0 is legitimate — a genuinely dark barn —
    // and is published normally. Only negatives are rejected.
    if (lux < 0.0f) {
        Serial.printf("LUX: sensor error (%.1f) — not publishing\n", lux);
        lux = -1.0f;
    } else {
        Serial.printf("LUX: %.1f lx\n", lux);
    }

    StaticJsonDocument<256> doc;
    doc["device_code"]  = DEVICE_CODE;
    doc["lux"]          = lux;
    doc["applied_pct"]  = appliedPct;
    doc["mode"]         = mode;
    doc["seq"]          = ackSeq;
    doc["rssi"]         = WiFi.RSSI();
    doc["timestamp"]    = millis() / 1000;
    // Distinguishes "the server told me 90%" from "I went to 90% alone".
    // The server writes a different history source for each, so the audit
    // trail does not credit the server with a failsafe it never ordered.
    if (fsState == FS_LOST)       doc["failsafe"] = "lost";
    else if (fsState == FS_BOOT)  doc["failsafe"] = "boot";
    else                          doc["failsafe"] = "";

    char buffer[256];
    size_t n = serializeJson(doc, buffer);

    if (!mqtt.connected()) {
        Serial.println("SENSOR: not connected, skipped");
        return;
    }
    if (!mqtt.publish(TOPIC_SENSOR, (const uint8_t*)buffer, n)) {
        Serial.printf("SENSOR: PUBLISH FAILED (%u bytes, bufsize=%u)\n",
                      (unsigned)n, mqtt.getBufferSize());
        // A failed publish has two causes that need OPPOSITE reactions.
        // If the packet fitted the buffer, the size is not the problem and
        // the socket is: tear the session down and let loop() rebuild it.
        // If it did NOT fit, the session is healthy and the sketch is
        // wrong — reconnecting would punish a healthy link over an
        // oversized packet and turn a one-line fix into a reconnect storm.
        if (n <= mqtt.getBufferSize()) {
            Serial.println("SENSOR: socket refused — dropping session");
            mqtt.disconnect();
        } else {
            Serial.println("SENSOR: packet too large — raise setBufferSize, do NOT reconnect");
        }
    }
}

void sendHeartbeat() {
    StaticJsonDocument<384> doc;
    doc["device_code"]      = DEVICE_CODE;
    doc["firmware_version"] = FIRMWARE_VERSION;
    doc["firmware_name"]    = FIRMWARE_NAME;
    doc["device_type"]      = DEVICE_TYPE;
    doc["uptime_seconds"]   = millis() / 1000;
    doc["wifi_rssi"]        = WiFi.RSSI();
    doc["free_heap"]        = ESP.getFreeHeap();
    doc["ip_address"]       = WiFi.localIP().toString();
    doc["local_mqtt"]       = mqtt.connected();
    doc["applied_pct"]      = appliedPct;
    doc["mode"]             = mode;
    doc["failsafe"]         = (fsState == FS_LOST) ? "lost"
                               : (fsState == FS_BOOT) ? "boot" : "";
    doc["lux_ok"]           = lightSensor.readLightLevel() >= 0.0f;

    char buffer[384];
    size_t n = serializeJson(doc, buffer);

    if (!mqtt.connected()) {
        Serial.println("HEARTBEAT: not connected, skipped");
        return;
    }
    if (!mqtt.publish(TOPIC_HEARTBEAT, (const uint8_t*)buffer, n)) {
        Serial.printf("HEARTBEAT: PUBLISH FAILED (%u bytes, bufsize=%u)\n",
                      (unsigned)n, mqtt.getBufferSize());
        if (n <= mqtt.getBufferSize()) {
            Serial.println("HEARTBEAT: socket refused — dropping session");
            mqtt.disconnect();
        } else {
            Serial.println("HEARTBEAT: packet too large — raise setBufferSize, do NOT reconnect");
        }
    }
}

// ======================================================
// COMMAND
// ======================================================

void handleCommand(JsonDocument& doc) {
    const char* action = doc["action"] | "";

    if (strcmp(action, "ping") == 0) {
        Serial.println("CMD: ping");
        sendHeartbeat();
        return;
    }

    // `action:"relay"` arrives here from the generic /devices test panel,
    // which renders a toggle per channel for any device it believes has
    // channels. This board has none — it has duty cycles, and the relay
    // command carries no percentage, so there is nothing to apply. It
    // must be ignored EXPLICITLY: falling through would be the same
    // silent nonsense as answering it.
    if (strcmp(action, "relay") == 0) {
        Serial.println("CMD: 'relay' ignored — dimmer_brain has no relay channels");
        return;
    }

    if (strcmp(action, "ota") == 0) {
        Serial.println("CMD: OTA not implemented in v1.0.1");
        return;
    }

    if (strcmp(action, "dim") != 0) {
        Serial.printf("CMD: unknown action '%s'\n", action);
        return;
    }

    // Validate BEFORE touching the hardware. An out-of-range percentage
    // arriving as a float (or as a string) must not reach ledcWrite.
    float pctF = doc["pct"] | -1.0f;
    if (isnan(pctF) || pctF < 0.0f || pctF > 100.0f) {
        Serial.printf("CMD: rejected pct=%.2f (must be 0..100)\n", pctF);
        return;
    }

    uint8_t pct = (uint8_t)(pctF + 0.5f);

    // `mode` is stored but NOT acted on in v1.0.1. It is recorded so that
    // every dispatch row in dimmer_power_history carries the mode the
    // command was issued under, which is a precondition for ever
    // diagnosing a closed-loop run from history alone.
    const char* m = doc["mode"] | "";
    if (strcmp(m, "open_loop") == 0 || strcmp(m, "closed_loop_lux") == 0) {
        strncpy(mode, m, sizeof(mode) - 1);
        mode[sizeof(mode) - 1] = '\0';
    }

    applyPct(pct);

    int seq = doc["seq"] | -1;
    if (seq >= 0) {
        lastCommandSeq = seq;
        ackSeq = seq;
    }

    // Any valid command re-establishes trust immediately.
    fsState = FS_COMMANDED;
    lastCmdAtMs = millis();
    Serial.printf("CMD: dim %u%% mode=%s seq=%d\n", pct, mode, seq);
}

void mqttCallback(char* topic, byte* payload, unsigned int length) {
    // Stamp arrival BEFORE parsing. A packet too malformed to decode is
    // still proof the broker is talking to us, and the session-stale
    // watchdog in loop() must not punish one for that.
    lastRxMs = millis();

    StaticJsonDocument<256> doc;
    DeserializationError err = deserializeJson(doc, payload, length);
    if (err) {
        Serial.printf("CMD: parse error: %s\n", err.c_str());
        return;
    }
    handleCommand(doc);
}

// ======================================================
// FAILSAFE
// ======================================================

void serviceFailsafe() {
    // Read millis() HERE, not from the caller.
    //
    // This bug shipped in v1.0.0 and is worth writing down: loop() used
    // to capture `now` at the top and pass it in. But mqtt.loop() sits
    // BETWEEN the capture and this call, and handleCommand() sets
    // lastCmdAtMs = millis() — so lastCmdAtMs was always a few ms NEWER
    // than the `now` being tested.
    //
    // `now - lastCmdAtMs` on unsigned long then underflows to ~4.29e9,
    // which is trivially > CMD_TIMEOUT_MS, so EVERY valid command
    // immediately bounced the device straight back into FS_LOST. The
    // symptom looked like the device ignoring the server entirely:
    // it echoed the right seq, and sat at 90% forever. Unsigned
    // subtraction is wrap-safe for INTERVALS; it is not safe when one
    // operand is a stale timestamp that predates the other.
    unsigned long now = millis();

    if (fsState == FS_LOST) {
        if (appliedPct != FAILSAFE_PCT) {
            Serial.printf("FAILSAFE: broker/command lost — forcing %u%%\n", FAILSAFE_PCT);
            applyPct(FAILSAFE_PCT);
        }
        // Re-apply periodically: a reboot inside the outage window must
        // still come back lit.
        if (now - lastFailsafePublishMs >= FAILSAFE_REAPPLY_MS) {
            lastFailsafePublishMs = now;
            applyPct(FAILSAFE_PCT);
            if (!failsafePublishDone) {
                failsafePublishDone = true;
                sendSensorData();   // one report, flagged failsafe="lost"
            }
        }
        return;
    }

    if (now - lastCmdAtMs > CMD_TIMEOUT_MS) {
        fsState = FS_LOST;
        // Backdate the reapply clock by a full interval so the block
        // above fires on this very next pass instead of 30s later.
        //
        // With lastFailsafePublishMs = now, the transition into FS_LOST
        // did nothing at all: the guard `now - last < REAPPLY` was
        // false, so the failsafe duty was applied late (or not at all,
        // if the board had rebooted into a state where appliedPct
        // happened to already read 90%) and no failure report left the
        // device for half a minute. The delay was never the millis()
        // wrap everyone assumes — unsigned subtraction is safe for any
        // interval under 2^32 ms. It was this off-by-one-interval.
        lastFailsafePublishMs = now - FAILSAFE_REAPPLY_MS;
        failsafePublishDone = false;
        Serial.println("FAILSAFE: no command within timeout window");
    }
}

// ======================================================
// SETUP
// ======================================================

void setup() {
    Serial.begin(115200);
    delay(200);

    digitalWrite(STATUS_LED, LOW);

    // ── Attach, then light, with nothing in between ───────────────
    // applyPct() is called on the line AFTER ledcAttach for a reason:
    // ledcAttach takes the pin over and its duty starts at 0. Any
    // pinMode/digitalWrite(HIGH) written BEFORE it is thrown away the
    // moment the peripheral claims the pin, which is why the previous
    // revision had a guaranteed dark window here — and why "light first
    // to avoid a flash" was not a fix, it was the bug.
    //
    // The window that genuinely remains is the high-Z gap between reset
    // and this line, plus whatever time the calls between them take.
    // Keep this block adjacent: anything slow inserted between
    // ledcAttach and applyPct is time the barn spends dark.
    ledcAttach(PWM_CH1, PWM_FREQ_HZ, PWM_BITS);
    ledcAttach(PWM_CH2, PWM_FREQ_HZ, PWM_BITS);
    Serial.printf("PWM: %lu Hz, %u-bit, ACTIVE-HIGH (duty = pct*%lu/100)\n",
                  (unsigned long)PWM_FREQ_HZ, PWM_BITS, (unsigned long)PWM_MAX);
    applyPct(FAILSAFE_PCT);

    // lastCmdAtMs stays 0: from boot, this board trusts nothing until a
    // real `dim` command arrives. Reaching FS_LOST two minutes after a
    // cold start with no server reachable is the correct outcome, and
    // re-applying 90% then is a no-op rather than a surprise.

    // BH1750 does NOT configure the bus — Wire.begin() is the caller's.
    // Deliberately AFTER applyPct: begin() is an I2C transaction of
    // order 100ms, and open_loop never reads lux, so there is no reason
    // to spend the barn's light on it.
    Wire.begin(I2C_SDA, I2C_SCL);
    bool luxOk = lightSensor.begin(BH1750::CONTINUOUS_HIGH_RES_MODE);
    if (luxOk) {
        Serial.println("LUX: BH1750 ready (CONTINUOUS_HIGH_RES_MODE)");
    } else {
        // Not fatal. A brain with a dead lux sensor is still a dimmer —
        // open_loop never reads it. But say so loudly: the server will
        // silently receive no lux from here on.
        Serial.println("LUX: BH1750 NOT found — lux will report as unavailable");
    }

    buildTopics();

    startWiFi();

    mqtt.setServer(LOCAL_MQTT_SERVER, LOCAL_MQTT_PORT);
    mqtt.setCallback(mqttCallback);

    // The runtime call is the one that actually counts; the #define
    // above only helps if the whole library is rebuilt for this sketch.
    mqtt.setBufferSize(512);
    Serial.printf("MQTT: buffer size = %u bytes\n", mqtt.getBufferSize());

    // keepAlive 90 → broker gives up at 135s. CMD_TIMEOUT_MS is now 300s,
    // so the LWT fires BEFORE the failsafe — see the note there. Both still
    // describe the same board: the LWT only fires when this board itself
    // stops talking, in which case there is no running code left to apply
    // a failsafe anyway.
    mqtt.setKeepAlive(90);
    mqtt.setSocketTimeout(2);

    esp_task_wdt_config_t wdt_config = {
        .timeout_ms = WDT_TIMEOUT_S * 1000,
        .idle_core_mask = (1 << portNUM_PROCESSORS) - 1,
        .trigger_panic = true
    };
    // reconfigure, NOT _init: _init is a no-op once the WDT is already
    // configured, which on core 3.x silently leaves the default 5s.
    if (esp_task_wdt_reconfigure(&wdt_config) != ESP_OK) {
        Serial.println("WDT: reconfigure failed");
    } else {
        Serial.printf("WDT: timeout set to %ds\n", WDT_TIMEOUT_S);
    }
    esp_task_wdt_add(NULL);

    Serial.printf("Lux-Dimmer ready: %s (%s v%s)  %u ch @ ACTIVE-HIGH, failsafe %u%%\n",
                  DEVICE_CODE, FIRMWARE_NAME, FIRMWARE_VERSION,
                  2u, FAILSAFE_PCT);
}

// ======================================================
// LOOP
// ======================================================

void loop() {
    esp_task_wdt_reset();
    unsigned long now = millis();

    // Status LED only. WiFi reconnects itself (see startWiFi()); calling
    // begin()/disconnect() from here would churn the association on a
    // healthy link.
    if (WiFi.status() == WL_CONNECTED) {
        digitalWrite(STATUS_LED, HIGH);
    } else {
        digitalWrite(STATUS_LED, LOW);
    }

    // Session-stale watchdog. mqtt.connected() reflects the TCP socket,
    // not the MQTT session, so a board whose broker connection died
    // silently keeps reporting "connected" and is skipped by the reconnect
    // guard below — forever. It stops receiving commands, the failsafe
    // timer runs out, and the barn lights up to 90% while the server never
    // stopped sending a thing. Only inbound traffic can tell the
    // difference, so if nothing has arrived in MQTT_SESSION_STALE_MS, the
    // session is presumed gone regardless of what the socket claims.
    //
    // mqtt.disconnect() is the point: it clears the socket so
    // mqtt.connected() goes false and the guard below rebuilds on this
    // same pass. lastMqttRetryMs is zeroed so the rebuild does not then
    // wait out MQTT_RETRY_MS doing nothing.
    if (mqtt.connected() && now - lastRxMs > MQTT_SESSION_STALE_MS) {
        Serial.printf("MQTT: no inbound for %lus — killing stale session\n",
                      (unsigned long)((now - lastRxMs) / 1000));
        mqtt.disconnect();
        lastMqttRetryMs = 0;
    }

    if (!mqtt.connected() && WiFi.status() == WL_CONNECTED
        && now - lastMqttRetryMs >= MQTT_RETRY_MS) {
        lastMqttRetryMs = now;
        connectMqtt();
    }
    mqtt.loop();

    serviceFailsafe();

    if (now - lastSensorSendMs >= SENSOR_INTERVAL_MS) {
        lastSensorSendMs = now;
        sendSensorData();
    }

    if (now - lastHeartbeatMs >= HEARTBEAT_INTERVAL_MS) {
        lastHeartbeatMs = now;
        sendHeartbeat();
    }

    delay(10);
}