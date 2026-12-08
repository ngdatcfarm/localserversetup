"""MQTT Listener - Processes incoming ESP32 messages and stores to database."""

import asyncio
import json
import logging
import time
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any

from src.iot.device_state import EXPECTED_RESET_REASONS, DeviceStateCounters, extract_device_state
from src.iot.mqtt_client import mqtt_client
from src.iot.mq_tare_service import mq_tare_service, MQ_SENSOR_TYPES
from src.services.database.db import db

logger = logging.getLogger(__name__)


class MqttListener:
    """Listens to MQTT topics and processes ESP32 device messages."""

    def __init__(self):
        self._device_cache: dict[str, int] = {}  # mqtt_topic -> device_id
        self._queue: asyncio.Queue[tuple[str, dict, dict]] = asyncio.Queue()
        self._started = False
        self._loop: asyncio.AbstractEventLoop | None = None
        # Per-device throttle for the sensor-driven heartbeat fallback.
        # Updated whenever _store_sensor_data bumps last_heartbeat_at, so
        # we don't write on every single sensor packet (dual-SHT40 sends
        # ~6/min). 30s window keeps the UPDATE out of the hypertable hot
        # path while still refreshing the freshness timestamp frequently
        # enough to stay ahead of the 180s staleness sweep.
        self._last_heartbeat_bump: dict[str, float] = {}
        # Debounce clock for the relay-pair both-ON correction (monotonic s).
        self._last_pair_fix: dict[str, float] = {}

        # Outdoor EV-Sensor topics (cfarm/{code}). These must NOT reach
        # the `sensor_data` write path: EV devices have barn_id = NULL and
        # live in their own tables (ev_sensor_data / ev_sensor_latest).
        # Populated at startup and refreshed after any device create/edit
        # so no restart is needed.
        self._ev_topics: set[str] = set()

        # Lighting-brain topics (cfarm/{code}). Same shape as _ev_topics and
        # for the same reason: the ingest branch below needs a fast set
        # membership test, and the authoritative source is device_types.
        # Loaded at startup, refreshed on device create/edit, and seeded
        # when a device is first auto-discovered by heartbeat.
        self._dimmer_topics: set[str] = set()

    def start(self):
        """Register all MQTT topic handlers."""
        mqtt_client.subscribe("cfarm/+/heartbeat", self._handle_heartbeat)
        mqtt_client.subscribe("cfarm/+/status", self._handle_status)
        mqtt_client.subscribe("cfarm/+/data", self._handle_sensor_data)
        mqtt_client.subscribe("cfarm/+/sensor", self._handle_sensor_data)
        mqtt_client.subscribe("cfarm/+/sensor/+", self._handle_sensor_data)  # sub-sensor variants (a/b)
        # dual_sht40 derives T_A−T_B every 20s on cfarm/{code}/delta — the
        # topic had NO subscriber until 2026-12-08, so the whole stream was
        # silently dropped (verified: 0 rows ever stored).
        mqtt_client.subscribe("cfarm/+/delta", self._handle_delta)
        # LWT — broker auto-publishes on cfarm/{code}/lwt when the device's
        # MQTT session ends (WiFi drop, power loss, watchdog reset). Gives
        # a sub-second offline signal so the UI doesn't have to wait for
        # the 180s heartbeat-staleness sweep in device_service.check_offline.
        mqtt_client.subscribe("cfarm/+/lwt", self._handle_lwt)
        # v1.4.6: event-driven diagnostic notifications from firmware.
        # Topic: cfarm/{code}/diagnostic (QoS 1, not retained). Payload
        # schema: {device_code, device_type, event_type, uptime_s,
        # reset_reason, boot_count, sensor_state, details}. Common
        # event_types: "boot", "sensor_state_change", "i2c_recovery",
        # "mode_transition", "heap_low". Stored as last_diagnostic_event
        # (JSONB) on the device row + a warning log on abnormal boots.
        mqtt_client.subscribe("cfarm/+/diagnostic", self._handle_diagnostic)
        # Bat-8 Relay (2026-12-08): simple per-channel command ack on
        # cfarm/{code}/cmd_ack. The brooder cmd_ack_tracker ALSO listens on
        # this topic but skips payloads without `cmd_id` (its namespace), so
        # the two handlers coexist — see _handle_cmd_ack.
        mqtt_client.subscribe("cfarm/+/cmd_ack", self._handle_cmd_ack)
        logger.info("MqttListener: Registered handlers for heartbeat, status, sensor data, lwt, diagnostic, cmd_ack")

    def _queue_work(self, handler_name: str, device_topic: str, payload: dict):
        """Queue work to be processed by the asyncio event loop."""
        if self._loop is None:
            logger.warning(f"MqttListener: No event loop stored for {handler_name}")
            return
        # Put work in queue - this is thread-safe
        self._loop.call_soon_threadsafe(
            lambda: self._queue.put_nowait((handler_name, device_topic, payload))
        )

    async def _process_queue(self):
        """Process queued work from the MQTT callback thread."""
        while True:
            try:
                handler_name, device_topic, payload = await self._queue.get()
                if handler_name == "_store_heartbeat":
                    await self._store_heartbeat(device_topic, payload)
                elif handler_name == "_store_status":
                    await self._store_status(device_topic, payload)
                elif handler_name == "_store_sensor_data":
                    await self._store_sensor_data(device_topic, payload)
                elif handler_name == "_store_lwt":
                    await self._store_lwt(device_topic, payload)
                elif handler_name == "_store_diagnostic":
                    await self._store_diagnostic(device_topic, payload)
                elif handler_name == "_store_heartbeat_minimal":
                    await self._store_heartbeat_minimal(device_topic)
                elif handler_name == "_store_delta":
                    await self._store_delta(device_topic, payload)
                elif handler_name == "_store_relay_ack":
                    await self._store_relay_ack(device_topic, payload)
            except Exception as e:
                logger.error(f"MqttListener: Error processing queue: {e}")

    def start_queue_processor(self):
        """Start the queue processor task (must be called from asyncio context)."""
        if not self._started:
            self._loop = asyncio.get_running_loop()
            asyncio.create_task(self._process_queue())
            self._started = True

    def _extract_device_topic(self, topic: str) -> str:
        """Extract device topic from full MQTT topic.
        e.g. 'cfarm/barn1/heartbeat' -> 'cfarm/barn1'
             'cfarm/barn1/sensor/a'  -> 'cfarm/barn1'   (sub-sensor dropped here)
        """
        parts = topic.split("/")
        if len(parts) >= 3:
            return "/".join(parts[:2])
        return topic

    def _extract_sub_sensor(self, topic: str) -> str | None:
        """Return sub-sensor code ('a'/'b') for `cfarm/{code}/sensor/{sub}`,
        or None for legacy `cfarm/{code}/sensor` (defaults to 'a' downstream)."""
        parts = topic.split("/")
        if len(parts) == 4 and parts[0] == "cfarm" and parts[2] == "sensor":
            return parts[3]
        return None

    def _device_code_from_payload(self, device_topic: str, payload: dict) -> str:
        """Resolve device_code from payload (firmware-authored, authoritative)
        with topic-last-segment fallback for legacy raw-string payloads.

        Also checks the legacy `payload.get("code")` alias used by older
        firmware in heartbeat payloads (predates v1.4.6 `device_code`).
        """
        return (
            payload.get("device_code")
            or payload.get("code")
            or device_topic.split("/")[-1]
        )

    def _handle_heartbeat(self, topic: str, payload):
        """Process device heartbeat - update online status and telemetry.

        `payload` is normally a dict (JSON-decoded by mqtt_client._on_message).
        v1.4.7 firmware on some devices has a buffer-overflow bug in
        publishHeartbeat() that produces non-UTF-8 garbage bytes instead of
        a JSON object. mqtt_client now keeps raw bytes instead of raising,
        so this handler receives bytes/str. Fallback: mark the device as
        alive (is_online=TRUE + last_heartbeat_at=NOW) so the dashboard
        doesn't flap, and log a warning so the operator sees the bug.
        """
        device_topic = self._extract_device_topic(topic)

        if not isinstance(payload, dict):
            # Garbage payload — likely a known firmware bug. Treat as
            # presence-only heartbeat. We can't extract firmware/RSSI/etc
            # but we CAN mark the device online.
            logger.warning(
                f"MqttListener: Non-dict heartbeat from {topic} "
                f"({type(payload).__name__}, len={len(payload) if payload else 0}). "
                "Treating as presence-only — device appears alive but "
                "firmware may be sending corrupted payload (reflash recommended)."
            )
            self._queue_work("_store_heartbeat_minimal", device_topic, None)
            return

        logger.debug(f"MqttListener: >>> HEARTBEAT RECEIVED from {device_topic}, payload={payload}")
        self._queue_work("_store_heartbeat", device_topic, payload)

    def _handle_lwt(self, topic: str, payload: dict):
        """Process LWT (Last-Will-and-Testament) — fired by the broker when
        the device's MQTT session ends unexpectedly (WiFi drop, power loss,
        watchdog reset). Payload is normally a JSON dict like
        `{"status":"offline","device_code":"esp32-XXXX"}` but some legacy
        firmware may publish a raw string, so coerce defensively.
        """
        device_topic = self._extract_device_topic(topic)
        if not isinstance(payload, dict):
            # mqtt_client._on_message tries json.loads first; if that failed
            # we got the raw string back. Best-effort parse, else treat as
            # opaque "offline" signal.
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except Exception:
                    payload = {"status": "offline", "_raw": payload[:120]}
            else:
                logger.warning(f"MqttListener: Invalid LWT payload from {topic}: {payload!r}")
                return
        # Bat-8 Relay (2026-12-08): firmware publishes retained
        # {"status":"online"} on its own LWT topic after connecting, to
        # clear a stale retained "offline" will. Never route that through
        # the offline flip — treat it as a presence bump instead.
        if payload.get("status") == "online":
            self._queue_work("_store_heartbeat_minimal", device_topic, payload)
            return
        self._queue_work("_store_lwt", device_topic, payload)

    def _handle_delta(self, topic: str, payload):
        """Dual-SHT40 derived stratification delta (T_A − T_B, H_A − H_B)."""
        if not isinstance(payload, dict):
            return
        device_topic = self._extract_device_topic(topic)
        self._queue_work("_store_delta", device_topic, payload)

    async def _store_delta(self, device_topic: str, payload: dict):
        """Store the /delta stream as time series (sensor_type temp_delta /
        hum_delta) — stratification + heater-cycle signal for brooder zones.
        sub_sensor 'a' is a placeholder: a delta is a PAIR property, and
        sensor_data has no sub_sensor column (migration 072 design)."""
        if not db.pool:
            return
        found = await self._get_device_id(device_topic)
        if not found:
            return
        device_id, _type_code = found
        now = datetime.now(timezone.utc)
        barn_id = await db.fetchval(
            "SELECT barn_id FROM devices WHERE id = $1", device_id
        )
        for key, stype, unit in (
            ("temp_delta_c", "temp_delta", "°C"),
            ("hum_delta_pct", "hum_delta", "%"),
        ):
            value = payload.get(key)
            if isinstance(value, (int, float)):
                await self._insert_sensor_reading(
                    now, device_id, stype, value, unit,
                    barn_id, payload.get("cycle_id"), "a",
                )

    def _handle_cmd_ack(self, topic: str, payload):
        """Bat-8 Relay simple command ack on cfarm/{code}/cmd_ack (2026-12-08).

        Coexists with brooder cmd_ack_tracker on the same wildcard topic:
        the tracker skips payloads WITHOUT `cmd_id` (its own namespace —
        brooder_service.py L416-418), this handler skips payloads WITH
        `cmd_id` and only processes `action == "relay"` acks.
        """
        if not isinstance(payload, dict):
            return
        if payload.get("cmd_id") is not None:
            return  # cmd_ack_tracker's namespace — not ours
        if payload.get("action") != "relay":
            return
        device_topic = self._extract_device_topic(topic)
        self._queue_work("_store_relay_ack", device_topic, payload)

    async def _store_relay_ack(self, device_topic: str, payload: dict):
        """Flip the newest matching 'sent' relay command to 'acknowledged'.

        Match by channel + state (text compare — the /relay API stores
        state as "on"/"off" strings in the jsonb payload). 'acknowledged'
        is the existing convention from _store_status's seq handling.
        Echoed `seq`/`cmd_id` never arrive here (filtered upstream).
        """
        if not db.pool:
            return
        channel = payload.get("channel")
        state = payload.get("state")
        if channel is None or state is None:
            return
        if isinstance(state, bool):
            state = "on" if state else "off"
        state = str(state).lower()
        if state not in ("on", "off"):
            return

        found = await self._get_device_id(device_topic)
        if not found:
            logger.debug(f"Relay ack: unknown device {device_topic}")
            return
        device_id = found[0]

        updated = await db.execute(
            """UPDATE device_commands
               SET status = 'acknowledged', acknowledged_at = NOW(),
                   delivered_at = NOW(), response_payload = $4::jsonb
               WHERE id = (
                   SELECT id FROM device_commands
                    WHERE device_id = $1 AND command_type = 'relay'
                      AND status = 'sent'
                      AND sent_at > NOW() - INTERVAL '60 seconds'
                      AND payload::jsonb ->> 'channel' = $2
                      AND lower(payload::jsonb ->> 'state') = $3
                    ORDER BY sent_at DESC LIMIT 1
                    FOR UPDATE SKIP LOCKED
               )""",
            device_id, str(channel), state, json.dumps(payload),
        )
        if updated and "UPDATE 0" not in str(updated):
            logger.debug(f"Relay ack: {device_topic} ch{channel}={state}")

    async def _check_relay_pair_conflict(self, device_topic: str, payload: dict):
        """Server-side counterpart of the firmware ON-cap watchdog (2026-12-08).

        The firmware watchdog cannot detect "both channels of ONE tarp ON
        simultaneously" — the pairing (bats.up/down_relay_channel) is free
        and lives in this DB, not on the board. But the heartbeat carries
        the device's REAL relay_states, so the server CAN check the
        invariant and force both channels off.

        Fires only when a tarp's up AND down channels are both on — that
        is always a fault (lost interlock, out-of-order commands): it
        brake-shorts the motor. Debounced per device (60 s) so a flapping
        board can't spam the broker.
        """
        states = payload.get("relay_states")
        if not isinstance(states, list) or len(states) < 2:
            return
        if not db.pool:
            return
        found = await self._get_device_id(device_topic)
        if not found:
            return
        device_id = found[0]

        # Debounce — one correction burst per device per minute.
        now = time.monotonic()
        last = self._last_pair_fix.get(device_topic, 0.0)
        if now - last < 60:
            return

        bats = await db.fetch(
            """SELECT id, name, up_relay_channel, down_relay_channel
                 FROM bats
                WHERE device_id = $1
                  AND up_relay_channel IS NOT NULL
                  AND down_relay_channel IS NOT NULL""",
            device_id,
        )
        if not bats:
            return

        for bat in bats:
            up, down = bat["up_relay_channel"], bat["down_relay_channel"]
            if not (0 < up <= len(states) and 0 < down <= len(states)):
                continue
            if states[up - 1] and states[down - 1]:
                self._last_pair_fix[device_topic] = now
                logger.warning(
                    f"RelayPairWatchdog: {device_topic} bat '{bat['name']}' "
                    f"(id={bat['id']}) ch{up}+ch{down} BOTH ON — forcing off"
                )
                mqtt_client.send_relay_command(device_topic, up, "off")
                mqtt_client.send_relay_command(device_topic, down, "off")

    async def _store_heartbeat(self, device_topic: str, payload: dict):
        """Store heartbeat data to database. Auto-creates device if not exists (MQTT auto-discovery)."""
        if not db.pool:
            logger.warning("MqttListener: db.pool is None, returning early")
            return

        logger.info(f"MqttListener: Processing heartbeat from {device_topic} with payload {payload}")

        now = datetime.now(timezone.utc)
        wifi_rssi = payload.get("rssi") or payload.get("wifi_rssi")
        ip_address = payload.get("ip") or payload.get("ip_address")
        uptime = payload.get("uptime") or payload.get("uptime_seconds")
        free_heap = payload.get("heap") or payload.get("free_heap_bytes")
        firmware = payload.get("firmware") or payload.get("firmware_version")
        device_code = self._device_code_from_payload(device_topic, payload)
        device_name = payload.get("name") or device_code
        device_type = payload.get("device_type") or payload.get("type") or "mixed"

        # ── Sub-sensor health (dual_sht40 firmware v1.0.0+) ──────────────
        # The firmware publishes a sub-sensor health snapshot in every heartbeat
        # so the server can flag degraded sub-sensors before they fail outright.
        # We extract the fields, normalise the per-sub state, and manage
        # _bad_since transitions (set on entry to BAD, clear on exit).
        sub_sensor_health_raw = payload.get("sub_sensor_health") or {}
        if not isinstance(sub_sensor_health_raw, dict):
            sub_sensor_health_raw = {}
        # asyncpg encodes JSONB as a string — must pre-serialise the dict
        # here, otherwise the JSONB parameter fails with "expected str, got dict".
        sub_sensor_health_json = json.dumps(sub_sensor_health_raw) if sub_sensor_health_raw else None
        sub_a_state_in = str(sub_sensor_health_raw.get("a") or "UNKNOWN").upper()
        sub_b_state_in = str(sub_sensor_health_raw.get("b") or "UNKNOWN").upper()
        # Clamp to allowed values (defensive against firmware bugs)
        allowed = {"UNKNOWN", "GOOD", "DEGRADED", "BAD"}
        sub_a_state = sub_a_state_in if sub_a_state_in in allowed else "UNKNOWN"
        sub_b_state = sub_b_state_in if sub_b_state_in in allowed else "UNKNOWN"
        sub_present_bitmask = int(payload.get("sub_sensors_present") or 0)
        sub_total_fails = payload.get("sub_sensor_total_fails") or {}
        if not isinstance(sub_total_fails, dict):
            sub_total_fails = {}
        sub_a_fails = int(sub_total_fails.get("a") or 0)
        sub_b_fails = int(sub_total_fails.get("b") or 0)

        # Fetch previous state to manage BAD→non-BAD and non-BAD→BAD transitions.
        prev = await db.fetchrow(
            """SELECT sub_sensor_a_state, sub_sensor_b_state
            FROM devices WHERE mqtt_topic = $1""",
            device_topic,
        )
        prev_a_state = prev["sub_sensor_a_state"] if prev else "UNKNOWN"
        prev_b_state = prev["sub_sensor_b_state"] if prev else "UNKNOWN"

        # v1.4.6: extract device-state counters into a single dataclass so
        # _apply_heartbeat_update + the auto-discovery INSERT stay in sync
        # via the same field set (see DeviceStateCounters docstring).
        device_state = extract_device_state(payload)

        # Set _bad_since ONLY on transition into BAD (preserve existing timestamp
        # while still BAD; clear on exit to GOOD/DEGRADED/UNKNOWN).
        # Use a sentinel string + COALESCE in SQL so we can keep the existing
        # value when the device was already BAD and is still BAD.
        if sub_a_state == "BAD" and prev_a_state != "BAD":
            a_bad_since = now
        elif sub_a_state != "BAD":
            a_bad_since = None  # cleared; SQL will set NULL
        else:
            a_bad_since = None  # already BAD; sentinel → keep existing via COALESCE
        if sub_b_state == "BAD" and prev_b_state != "BAD":
            b_bad_since = now
        elif sub_b_state != "BAD":
            b_bad_since = None
        else:
            b_bad_since = None  # sentinel → keep existing via COALESCE

        # Try UPDATE first, then INSERT if no rows affected (upsert with auto-discovery)
        result = await self._apply_heartbeat_update(
            device_topic=device_topic,
            now=now,
            wifi_rssi=wifi_rssi, ip_address=ip_address,
            uptime=uptime, free_heap=free_heap, firmware=firmware,
            sub_sensor_health_json=sub_sensor_health_json,
            sub_present_bitmask=sub_present_bitmask,
            sub_a_state=sub_a_state, sub_b_state=sub_b_state,
            a_transition=(sub_a_state == "BAD" and prev_a_state != "BAD"),
            b_transition=(sub_b_state == "BAD" and prev_b_state != "BAD"),
            sub_a_fails=sub_a_fails, sub_b_fails=sub_b_fails,
            device_state=device_state,
        )

        # If device doesn't exist, auto-create it (MQTT auto-discovery)
        if result == "UPDATE 0":
            # First, check if a row exists with the same device_code but a
            # different (stale) mqtt_topic. This happens when an operator
            # pre-creates a row before the firmware comes online and types
            # the topic without the device-type prefix — e.g. they type
            # `cfarm/esp32-2588/control` but the firmware publishes on
            # `cfarm/brooder-esp32-2588/heartbeat`. The heartbeat UPDATE
            # fails on mqtt_topic match, the INSERT fails on device_code
            # UNIQUE, and the device silently never comes online.
            #
            # Fix: auto-derive the firmware-reported topic onto the
            # pre-created row, then retry the heartbeat UPDATE.
            existing = await db.fetchrow(
                "SELECT id, mqtt_topic FROM devices WHERE device_code = $1 LIMIT 1",
                device_code,
            )
            if existing and existing["mqtt_topic"] != device_topic:
                old_topic = existing["mqtt_topic"]
                logger.warning(
                    f"Auto-deriving mqtt_topic for {device_code}: "
                    f"'{old_topic}' -> '{device_topic}' (firmware-reported topic)"
                )
                await db.execute(
                    "UPDATE devices SET mqtt_topic = $1, updated_at = NOW() WHERE id = $2",
                    device_topic, existing["id"],
                )
                # Keep _device_cache consistent: handlers in this process
                # (status/sensor) look up device_id by mqtt_topic. Without
                # this swap, the first status/sensor message after the fix
                # would still hit the stale entry and miss the row.
                #
                # The entry must be the (id, type_code) TUPLE that every
                # reader unpacks — `_store_sensor_data` does
                # `device_id, _type_code = found`, and a bare int here
                # raised ValueError inside the ingest queue worker.
                type_code = await db.fetchval(
                    """SELECT dt.code FROM devices d
                         JOIN device_types dt ON dt.id = d.device_type_id
                       WHERE d.id = $1""",
                    existing["id"],
                )
                self._device_cache[device_topic] = (existing["id"], type_code)
                self._device_cache.pop(old_topic, None)
                self._seed_topic_cache(device_topic, type_code, existing["id"])
                # Retry the heartbeat UPDATE — it should now match.
                # Sub-sensor transition logic is best-effort on this retry
                # (prev was fetched before the topic swap); the next 60s
                # heartbeat will use the correct prev state.
                result = await self._apply_heartbeat_update(
                    device_topic=device_topic,
                    now=now,
                    wifi_rssi=wifi_rssi, ip_address=ip_address,
                    uptime=uptime, free_heap=free_heap, firmware=firmware,
                    sub_sensor_health_json=sub_sensor_health_json,
                    sub_present_bitmask=sub_present_bitmask,
                    sub_a_state=sub_a_state, sub_b_state=sub_b_state,
                    a_transition=(sub_a_state == "BAD" and prev_a_state != "BAD"),
                    b_transition=(sub_b_state == "BAD" and prev_b_state != "BAD"),
                    sub_a_fails=sub_a_fails, sub_b_fails=sub_b_fails,
                    device_state=device_state,
                )

        if result == "UPDATE 0":
            # Try to determine device type. Legacy IDs (1-4) are hardcoded
            # for fast-path on hot heartbeats. New types added via migration
            # (e.g. dual_sht40 via 073) get a DB lookup by code — the actual
            # id depends on what other types the operator has added.
            type_mapping = {
                "relay": 1,        # Relay 4 Channel
                "relay_4ch": 1,
                "relay_8ch": 2,
                "sensor": 3,       # Sensor Only (1× SHT40 + 2× MQ)
                "mixed": 4,        # Mixed Relay + Sensor
            }
            if isinstance(device_type, str):
                key = device_type.lower()
                mapped = type_mapping.get(key)
                if mapped is not None:
                    device_type_id = mapped
                else:
                    # Unknown code (e.g. dual_sht40) — look up by code.
                    row = await db.fetchrow(
                        "SELECT id FROM device_types WHERE code = $1 LIMIT 1",
                        key,
                    )
                    if row:
                        device_type_id = row["id"]
                    else:
                        # Falling back to 4 ('mixed') is SILENT — the device
                        # goes online looking healthy with the wrong type.
                        # For an EV-Sensor that means its outdoor readings
                        # land in `sensor_data` with barn_id=NULL and
                        # corrupt the sensor_hourly aggregate. A typo'd
                        # device_type, or a missing migration (104 not run
                        # yet), must be loud. See scripts/104_ev_sensor.sql.
                        logger.warning(
                            "Unknown device_type %r from %s — falling back to "
                            "type 4 (mixed). If this is an EV-Sensor, run "
                            "migration 104_ev_sensor.sql before deploying it.",
                            key, device_topic,
                        )
                        device_type_id = 4
            else:
                device_type_id = 4

            # Extract barn_id from device_topic if possible (e.g., cfarm/barn1 -> barn1)
            barn_id = None
            if "/" in device_topic:
                parts = device_topic.split("/")
                if len(parts) >= 2:
                    potential_barn = parts[1]
                    # Check if this barn exists
                    barn_exists = await db.fetchval(
                        "SELECT 1 FROM barns WHERE id = $1", potential_barn
                    )
                    if barn_exists:
                        barn_id = potential_barn

            # First-heartbeat for a brand-new dual_sht40 device: populate the
            # sub-sensor health columns immediately rather than leaving the
            # defaults (UNKNOWN/NULL/0). If a sub-sensor is already BAD at
            # first contact, seed `_bad_since = now` so the > 1h alert rule
            # has a non-NULL timestamp to compare against.
            a_bad_since_initial = now if sub_a_state == "BAD" else None
            b_bad_since_initial = now if sub_b_state == "BAD" else None

            try:
                # v1.4.6: spread the dataclass into the parameter list so the
                # INSERT column order stays in lockstep with the UPDATE path
                # and DeviceStateCounters. asdict() preserves field order.
                ds = asdict(device_state)
                new_id = await db.fetchval(
                    """INSERT INTO devices (device_code, name, device_type_id, barn_id, mqtt_topic, is_online,
                        last_heartbeat_at, first_heartbeat_at, wifi_rssi, ip_address, uptime_seconds, free_heap_bytes,
                        firmware_version,
                        sub_sensor_health, sub_sensors_present,
                        sub_sensor_a_state, sub_sensor_b_state,
                        sub_sensor_a_bad_since, sub_sensor_b_bad_since,
                        sub_sensor_a_fails, sub_sensor_b_fails,
                        reset_reason, boot_count, wdt_reset_count, brownout_count, panic_count,
                        max_uptime_s, i2c_error_count, i2c_recovery_count,
                        wifi_disconnect_count, mqtt_disconnect_count,
                        sensor_state, heap_min,
                        created_at, updated_at)
                    VALUES ($1, $2, $3, $4, $5, TRUE, $6, $6, $7, $8, $9, $10, $11,
                            $12::jsonb, $13,
                            $14, $15,
                            $16, $17,
                            $18, $19,
                            $20, $21, $22, $23, $24,
                            $25, $26, $27,
                            $28, $29,
                            $30, $31,
                            $6, $6)
                    RETURNING id""",
                    device_code, device_name, device_type_id, barn_id, device_topic,
                    now, wifi_rssi, ip_address, uptime, free_heap, firmware,
                    sub_sensor_health_json, sub_present_bitmask,
                    sub_a_state, sub_b_state,
                    a_bad_since_initial, b_bad_since_initial,
                    sub_a_fails, sub_b_fails,
                    # v1.4.6 state counters (mirrors DeviceStateCounters order)
                    ds["reset_reason"],
                    ds["boot_count"], ds["wdt_reset_count"],
                    ds["brownout_count"], ds["panic_count"], ds["max_uptime_s"],
                    ds["i2c_error_count"], ds["i2c_recovery_count"],
                    ds["wifi_disconnect_count"], ds["mqtt_disconnect_count"],
                    ds["sensor_state"], ds["heap_min"],
                )
                logger.info(f"Auto-discovered new device via MQTT: {device_topic} ({device_code})")

                # A device first seen via heartbeat was, by definition, not
                # in the EV topic cache — it was built at startup or by an
                # operator editing /devices. Without seeding it here, the
                # very next /sensor packet takes the `sensor_data` path
                # and the outdoor reading lands with barn_id=NULL. Seed
                # both caches so the FIRST reading is routed correctly.
                if isinstance(device_type, str) and device_type.lower() == "ev_sensor":
                    self._ev_topics.add(device_topic)
                    self._device_cache[device_topic] = (new_id, "ev_sensor")
                    logger.info(
                        f"MqttListener: auto-discovered EV-Sensor {device_topic} "
                        f"(id={new_id}) — ingest routed to ev_sensor_data"
                    )

                # Same trap, same fix, for the lighting brain. A brain that
                # first appears via heartbeat was by definition not in the
                # startup cache, so without seeding, its very next /sensor
                # packet takes the wrong ingest branch.
                self._seed_topic_cache(device_topic, device_type, new_id)
            except Exception as e:
                # Race condition - another request might have created it first.
                # Most common cause: pre-created row has different mqtt_topic
                # than what the firmware actually publishes on — UPDATE fails
                # on mqtt_topic match, INSERT fails on device_code UNIQUE.
                # Log a WARNING (not error) so the mismatch surfaces in logs.
                if "duplicate key" in str(e).lower():
                    logger.warning(
                        f"Auto-create collision for {device_topic} "
                        f"(device_code already exists with different mqtt_topic "
                        f"— likely manual row creation): {e}"
                    )
                else:
                    logger.error(f"Failed to auto-create device {device_topic}: {e}")

        # v1.1.0 bat_relay_8ch: cross-check the device's real relay states
        # against the server-owned tarp pairing (bats.up/down_relay_channel).
        logger.debug(f"Heartbeat: {device_topic} rssi={wifi_rssi} ip={ip_address}")
        await self._check_relay_pair_conflict(device_topic, payload)

    async def _store_heartbeat_minimal(self, device_topic: str):
        """Presence-only heartbeat update for corrupted payloads.

        Used when _handle_heartbeat receives a non-dict (raw bytes / string)
        — the firmware is alive (the broker delivered the message) but the
        payload is unparseable (typically v1.4.7 buffer-overflow on
        esp32_brooder firmware). We can't extract RSSI / firmware / heap
        fields but we CAN mark the device as online so the dashboard
        doesn't flap. Full data updates resume once the device is
        reflashed with v1.4.8.

        Falls through silently if the row doesn't exist (auto-discovery
        only runs on valid payloads — we don't want to create a row for
        garbage that lacks a device_code either).
        """
        if not db.pool:
            return
        try:
            result = await db.execute(
                """UPDATE devices
                      SET is_online = TRUE,
                          last_heartbeat_at = NOW(),
                          updated_at = NOW()
                    WHERE mqtt_topic = $1""",
                device_topic,
            )
            if result == "UPDATE 0":
                logger.debug(
                    f"Heartbeat-minimal: no row for {device_topic} (no auto-create on garbage payload)"
                )
            else:
                logger.info(
                    f"Heartbeat-minimal: marked {device_topic} online (corrupted payload)"
                )
        except Exception as e:
            logger.error(f"Heartbeat-minimal: failed for {device_topic}: {e}")

    async def _apply_heartbeat_update(
        self,
        device_topic: str,
        now,
        wifi_rssi, ip_address, uptime, free_heap, firmware,
        sub_sensor_health_json,
        sub_present_bitmask: int,
        sub_a_state: str, sub_b_state: str,
        a_transition: bool, b_transition: bool,
        sub_a_fails: int, sub_b_fails: int,
        device_state: DeviceStateCounters,
    ) -> str:
        """Run the heartbeat UPDATE on devices WHERE mqtt_topic = $device_topic.

        Returned string is the asyncpg result tag ("UPDATE N"). Callers
        branch on "UPDATE 0" to detect unknown-topic devices and either
        retry after auto-deriving mqtt_topic, or fall through to the
        auto-discovery INSERT path. Extracted as a helper so the initial
        attempt and the post-derive retry share a single SQL definition —
        any future column/parameter change touches one place.

        v1.4.6: `device_state` carries the firmware-reported counters in a
        single dataclass (see DeviceStateCounters docstring). Persistent
        counters use GREATEST() so out-of-order packets don't decrease
        the value; runtime counters are direct assignments because they
        reset on power-cycle — a value going DOWN is legitimate.
        """
        # Spread the dataclass into the parameter list. Order MUST match the
        # $16..$27 placeholders in the SQL below. Keep this in sync with
        # DeviceStateCounters and the auto-discovery INSERT.
        state = device_state
        return await db.execute(
            """UPDATE devices SET
                is_online = TRUE,
                last_heartbeat_at = $1,
                first_heartbeat_at = COALESCE(first_heartbeat_at, $1),
                wifi_rssi = COALESCE($2, wifi_rssi),
                ip_address = COALESCE($3, ip_address),
                uptime_seconds = COALESCE($4, uptime_seconds),
                free_heap_bytes = COALESCE($5, free_heap_bytes),
                firmware_version = COALESCE($6, firmware_version),
                sub_sensor_health = $8::jsonb,
                sub_sensors_present = $9,
                sub_sensor_a_state = $10::character varying,
                sub_sensor_b_state = $11::character varying,
                sub_sensor_a_bad_since = CASE
                    WHEN $12::boolean THEN $1
                    WHEN NOT $12::boolean AND $10::text != 'BAD' THEN NULL
                    ELSE sub_sensor_a_bad_since
                END,
                sub_sensor_b_bad_since = CASE
                    WHEN $13::boolean THEN $1
                    WHEN NOT $13::boolean AND $11::text != 'BAD' THEN NULL
                    ELSE sub_sensor_b_bad_since
                END,
                sub_sensor_a_fails = $14,
                sub_sensor_b_fails = $15,
                -- v1.4.6: device-state counters (see migration 084).
                -- COALESCE on reset_reason/sensor_state/heap_min keeps the
                -- existing column value when older firmware omits the field.
                reset_reason           = COALESCE($16, reset_reason),
                boot_count             = GREATEST(boot_count, $17),
                wdt_reset_count        = GREATEST(wdt_reset_count, $18),
                brownout_count         = GREATEST(brownout_count, $19),
                panic_count            = GREATEST(panic_count, $20),
                max_uptime_s           = GREATEST(max_uptime_s, $21),
                i2c_error_count        = $22,
                i2c_recovery_count     = $23,
                wifi_disconnect_count  = $24,
                mqtt_disconnect_count  = $25,
                sensor_state           = COALESCE($26, sensor_state),
                heap_min               = COALESCE($27, heap_min),
                updated_at = $1
            WHERE mqtt_topic = $7""",
            now, wifi_rssi, ip_address, uptime, free_heap, firmware, device_topic,
            sub_sensor_health_json, sub_present_bitmask,
            sub_a_state, sub_b_state,
            # booleans: True → set timestamp; False → conditional clear
            a_transition, b_transition,
            sub_a_fails, sub_b_fails,
            # v1.4.6 state counters (mirrors DeviceStateCounters field order)
            state.reset_reason,
            state.boot_count, state.wdt_reset_count,
            state.brownout_count, state.panic_count, state.max_uptime_s,
            state.i2c_error_count, state.i2c_recovery_count,
            state.wifi_disconnect_count, state.mqtt_disconnect_count,
            state.sensor_state, state.heap_min,
        )

    async def _store_lwt(self, device_topic: str, payload: dict):
        """Mark the device OFFLINE on LWT receipt.

        The broker auto-publishes the will payload when the ESP's MQTT
        session ends unexpectedly (WiFi drop, power loss, watchdog reset).
        Topic is `cfarm/{code}/lwt` and payload is normally
        `{"status":"offline","device_code":"esp32-XXXX"}`.

        Why we act here instead of waiting for the 180s heartbeat sweep in
        device_service.check_offline:
        - The UI / dashboards see a stale "online" badge for up to 3min on
          a true offline event otherwise.
        - ESP32s with `setKeepAlive(60)` (broker timeout = 90s) fire LWT
          within ~30s of a WiFi drop. Capturing it directly shortens the
          gap for alerts.

        LWW (last-write-wins) hysteresis: ONLY flip is_online=FALSE when the
        last_heartbeat_at is older than LWT_HYSTERESIS_SECONDS. Why:
        - With keepalive=60s and heartbeats every 60s, broker timeout
          (1.5 × 60 = 90s) fires after a single dropped heartbeat. ESP32
          reconnects within ~10-15s and publishes a fresh heartbeat.
          Naively trusting every LWT would flap is_online every ~90s even
          though the device is alive. Live measurement on esp32-1168
          showed LWTs at exactly 89-92s intervals.
        - A real offline event still trips this guard: if the device is
          truly gone, the next heartbeat never lands, check_offline (180s
          sweep) catches it within ~3min anyway. The hysteresis just
          suppresses false-positive flips from brief packet drops.
        - The hysteresis window (30s) is below the firmware heartbeat
          interval (60s pre-fix, 30s post-fix) so a single missed
          heartbeat will cross the threshold and let a real LWT through.
        """
        if not db.pool:
            return
        # Prefer device_code from payload (firmware-authored, authoritative);
        # fall back to device_topic last part if older ESP sends only raw.
        device_code = self._device_code_from_payload(device_topic, payload)
        # UPDATE by both keys so legacy rows with topic-prefix mismatches still match.
        # Hysteresis guard: skip the flip if last_heartbeat_at is fresh —
        # the device was actively heartbeating when this LWT fired, so it's
        # almost certainly a broker-side false positive (session timeout
        # after a single dropped packet), not a real disconnect.
        LWT_HYSTERESIS_SECONDS = 30
        result = await db.execute(
            f"""UPDATE devices
                  SET is_online = FALSE,
                      updated_at = NOW()
                WHERE (mqtt_topic = $1 OR device_code = $2)
                  AND (last_heartbeat_at IS NULL
                       OR last_heartbeat_at < NOW() - make_interval(secs => {LWT_HYSTERESIS_SECONDS}))""",
            device_topic, device_code,
        )
        # Drop cache so next sensor/heartbeat re-reads the row id cleanly.
        self._device_cache.pop(device_topic, None)
        if result == "UPDATE 1":
            logger.info(
                f"LWT: marked {device_code} OFFLINE (topic={device_topic}, "
                f"hysteresis={LWT_HYSTERESIS_SECONDS}s, payload={payload})"
            )
        elif result == "UPDATE 0":
            # Two valid reasons for UPDATE 0:
            #  1. No matching device row (first-boot before first heartbeat).
            #  2. Device is currently heartbeating — LWT ignored due to
            #     hysteresis. Log at DEBUG (this is the common case under
            #     flaky WiFi + keepalive=60s).
            row = await db.fetchrow(
                """SELECT last_heartbeat_at,
                          EXTRACT(EPOCH FROM (NOW() - last_heartbeat_at))::int AS hb_ago_s
                     FROM devices
                    WHERE mqtt_topic = $1 OR device_code = $2
                    LIMIT 1""",
                device_topic, device_code,
            )
            if row is None:
                logger.debug(
                    f"LWT: no device matched topic={device_topic} code={device_code} "
                    f"(likely first-boot before first heartbeat)"
                )
            else:
                logger.debug(
                    f"LWT: IGNORED (heartbeat {row['hb_ago_s']}s ago < {LWT_HYSTERESIS_SECONDS}s "
                    f"hysteresis) for {device_code} — broker-side false positive, "
                    f"device is actively heartbeating"
                )

    def _handle_status(self, topic: str, payload: dict):
        """Process device status update (relay state changes)."""
        device_topic = self._extract_device_topic(topic)

        if not isinstance(payload, dict):
            # Corrupted/garbage status payload — same handling as heartbeat:
            # queue a presence-only bump so the device doesn't go offline
            # purely because its JSON is malformed.
            logger.warning(
                "MqttListener: Non-dict status payload from %s (%d bytes) — "
                "marking online only",
                topic, len(payload) if isinstance(payload, (bytes, bytearray, str)) else 0,
            )
            self._queue_work("_store_heartbeat_minimal", device_topic)
            return

        self._queue_work("_store_status", device_topic, payload)

    def _handle_diagnostic(self, topic: str, payload: dict):
        """Process event-driven diagnostic notification from firmware (v1.4.6+).

        Topic: cfarm/{code}/diagnostic
        Payload schema: {
            device_code, device_type, event_type, uptime_s,
            reset_reason, boot_count, sensor_state, details: {...}
        }

        Common event_types: "boot", "sensor_state_change", "i2c_recovery",
        "mode_transition", "heap_low". Each event is persisted to the
        device row's last_diagnostic_event (JSONB) + last_diagnostic_at
        timestamp. Abnormal boot events ("boot" with non-power_on reason)
        additionally surface a WARNING log line so operators see them in
        /app_8002.stderr.log without needing to query the DB.
        """
        device_topic = self._extract_device_topic(topic)
        if not isinstance(payload, dict):
            # mqtt_client._on_message tries json.loads first; if that failed
            # we got the raw string back. Best-effort parse, else treat as
            # opaque diagnostic event so we don't drop it entirely.
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except Exception:
                    payload = {"event_type": "unknown", "_raw": payload[:120]}
            else:
                logger.warning(f"MqttListener: Invalid diagnostic payload from {topic}: {payload!r}")
                return

        self._queue_work("_store_diagnostic", device_topic, payload)

    async def _store_diagnostic(self, device_topic: str, payload: dict):
        """Persist the diagnostic event to the device row.

        Behavior:
        1. UPDATE devices SET last_diagnostic_at = NOW(), last_diagnostic_event = $2,
           reset_reason = COALESCE($3, reset_reason), sensor_state = COALESCE($4, ...).
           Matching by mqtt_topic OR device_code handles pre-created rows where
           the operator set a stale mqtt_topic (mirrors the heartbeat path's
           auto-derive logic, but no auto-create here — diagnostics from an
           unknown device would already imply that earlier heartbeats were
           either dropped or the device is misconfigured).
        2. If event_type=boot AND reset_reason is abnormal (not power_on,
           external, software), log a WARNING so the operator sees the
           abnormal reboot in the running log without needing to query DB.
        """
        if not db.pool:
            return

        device_code = self._device_code_from_payload(device_topic, payload)
        event_type = payload.get("event_type") or "unknown"
        reset_reason = payload.get("reset_reason")
        sensor_state = payload.get("sensor_state")

        # Persist event. We don't try to bump counters here because the
        # heartbeat (≤30s later) will do that — diagnostic topic is for
        # *event-driven* state transitions, not duplicate counter writes.
        try:
            await db.execute(
                """UPDATE devices
                      SET last_diagnostic_at    = NOW(),
                          last_diagnostic_event = $1::jsonb,
                          reset_reason          = COALESCE($2, reset_reason),
                          sensor_state          = COALESCE($3, sensor_state),
                          updated_at            = NOW()
                    WHERE mqtt_topic = $4 OR device_code = $5""",
                json.dumps(payload),
                reset_reason,
                sensor_state,
                device_topic,
                device_code,
            )
        except Exception as e:
            logger.error(f"Diagnostic: failed to persist event for {device_code}: {e}")
            return

        # Surface abnormal boots in the log. EXPECTED_RESET_REASONS mirrors
        # the firmware's "benign" classification (firmware doesn't bump a
        # counter for power_on/software/external); anything else means the
        # device rebooted for a reason the operator should investigate.
        if event_type == "boot" and reset_reason not in EXPECTED_RESET_REASONS:
            logger.warning(
                "Device %s booted with abnormal reset_reason=%s (boot #%s, "
                "uptime_s=%s). Check dashboard /devices for full state.",
                device_code,
                reset_reason,
                payload.get("boot_count"),
                payload.get("uptime_s"),
            )
        else:
            logger.info(
                "Diagnostic event: device=%s event=%s reset_reason=%s "
                "sensor_state=%s uptime_s=%s",
                device_code, event_type, reset_reason, sensor_state,
                payload.get("uptime_s"),
            )

    async def _store_status(self, device_topic: str, payload: dict):
        """Store device state change to database. Auto-creates device if not exists."""
        if not db.pool:
            return

        now = datetime.now(timezone.utc)

        # Get device_id from cache or DB
        found = await self._get_device_id(device_topic)
        if not found:
            logger.warning(f"Status: Unknown device {device_topic}, triggering auto-discovery")
            # Try to get device_id again after potential auto-creation from heartbeat
            found = await self._get_device_id(device_topic)
            if not found:
                return
        device_id = found[0]

        channel = payload.get("channel")
        state = payload.get("state")
        if channel is None or state is None:
            return

        # Upsert current state
        await db.execute(
            """INSERT INTO device_states (device_id, channel_number, state, updated_at)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (device_id, channel_number)
            DO UPDATE SET state = $3, updated_at = $4""",
            device_id, channel, state, now,
        )

        # Append to state log (time-series)
        await db.execute(
            """INSERT INTO device_state_log (time, device_id, channel_number, state, source)
            VALUES ($1, $2, $3, $4, $5)""",
            now, device_id, channel, state, payload.get("source", "device"),
        )

        # Handle acknowledgment if sequence number provided
        seq = payload.get("seq")
        if seq is not None:
            await db.execute(
                """UPDATE device_commands
                SET status = 'acknowledged', acknowledged_at = NOW()
                WHERE device_id = $1 AND sequence_number = $2 AND status = 'pending'""",
                device_id, seq,
            )
            logger.debug(f"Ack: device={device_topic} seq={seq}")

        logger.debug(f"Status: {device_topic} ch{channel}={state}")

    def _handle_sensor_data(self, topic: str, payload: dict):
        """Process sensor data (temperature, humidity, etc.)."""
        device_topic = self._extract_device_topic(topic)
        sub_sensor = self._extract_sub_sensor(topic)

        if not isinstance(payload, dict):
            # Corrupted sensor payload — same handling as heartbeat:
            # mark the device online (presence-only) so the dashboard
            # reflects that the device is alive even if we can't parse
            # its sensor fields.
            logger.warning(
                "MqttListener: Non-dict sensor payload from %s (%d bytes) — "
                "marking online only",
                topic, len(payload) if isinstance(payload, (bytes, bytearray, str)) else 0,
            )
            self._queue_work("_store_heartbeat_minimal", device_topic)
            return

        # Stash sub-sensor in payload (underscore-prefixed = metadata, not a sensor key).
        if sub_sensor:
            payload["_sub_sensor"] = sub_sensor

        self._queue_work("_store_sensor_data", device_topic, payload)

    async def _maybe_handle_mq_tare(self, device_id: int, stype: str, value, ts) -> None:
        """Single hook for mq_tare on both sensor-list and flat payloads.

        `mq_tare_service.on_sensor_reading` is internally exception-safe,
        so we don't need a defensive try/except here.
        """
        if stype in MQ_SENSOR_TYPES and isinstance(value, (int, float)):
            await mq_tare_service.on_sensor_reading(device_id, stype, int(value), ts)

    async def _store_sensor_data(self, device_topic: str, payload: dict):
        """Store sensor reading to TimescaleDB. Auto-creates device if not exists."""
        if not db.pool:
            return

        now = datetime.now(timezone.utc)
        found = await self._get_device_id(device_topic)
        if not found:
            logger.warning(f"Sensor: Unknown device {device_topic}, triggering auto-discovery")
            # Trigger heartbeat check to auto-create device
            found = await self._get_device_id(device_topic)
            if not found:
                return
        device_id, _type_code = found

        # ── Heartbeat fallback ───────────────────────────────────────────
        # Some ESP32 firmwares ship telemetry more often than heartbeats
        # (e.g. dual-SHT40 sends /sensor every 10s but /heartbeat only every
        # 60s). If the heartbeat is dropped (queue contention, network
        # blip), the 180s staleness sweep in device_service.check_offline
        # would flip is_online=FALSE while the device is still happily
        # reporting temperatures.
        #
        # Bump last_heartbeat_at here as a fallback freshness signal,
        # throttled to 30s per device so the extra UPDATE doesn't add to
        # the hypertable write contention.
        last_bump = self._last_heartbeat_bump.get(device_topic, 0.0)
        if (now.timestamp() - last_bump) >= 30.0:
            self._last_heartbeat_bump[device_topic] = now.timestamp()
            try:
                await db.execute(
                    "UPDATE devices SET last_heartbeat_at = $1, "
                    "                       updated_at = $1 "
                    "                  WHERE id = $2",
                    now, device_id,
                )
            except Exception as e:
                # Non-fatal — the next /heartbeat will repair this.
                logger.debug(f"sensor-fallback heartbeat bump failed for "
                             f"{device_topic}: {e}")

        # ── EV-Sensor branch ────────────────────────────────────────────
        # Placed here on purpose:
        #   AFTER the heartbeat fallback (above) so an EV node that stops
        #     sending /heartbeat still keeps is_online honest;
        #   BEFORE the barn_id lookup below, which is meaningless for EV
        #     (barn_id is NULL by design) — saves one query per reading.
        # Note `device_topic in self._ev_topics` rather than
        # `type_code == 'ev_sensor'`: the set is the fast path, and it is
        # populated by _get_device_id / refresh_ev_topic_cache, both of
        # which read the same authoritative type_code.
        if device_topic in self._ev_topics:
            await self._store_ev_reading(device_id, payload, now)
            return

        # ── Lighting-brain branch ──────────────────────────────────────
        # Same placement rationale as the EV branch above: after the
        # heartbeat fallback so a brain that stopped sending /heartbeat
        # still keeps is_online honest, before the barn_id lookup below
        # (which this path does not need — _store_dimmer_reading fetches
        # it itself, together with the rest of its writes).
        if device_topic in self._dimmer_topics:
            await self._store_dimmer_reading(device_topic, device_id, payload, now)
            return

        # ── sensor_ok gate (mother_sensor 1.0.4+) ───────────────────────
        # A dead SHT40 used to re-publish its frozen last temperature every
        # 4s with a fresh timestamp — invisible to staleness/glitch filters.
        # Firmware now flags that with sensor_ok:false; skip storing the
        # reading but keep the heartbeat bump above so is_online stays
        # honest. Firmwares that never send the key are unaffected (None).
        if payload.get("sensor_ok") is False:
            logger.debug(f"sensor_ok=false from {device_topic} — frozen "
                         f"reading not stored (fail_count="
                         f"{payload.get('sht4_fail_count')})")
            return

        # Get barn_id for this device
        barn_id = await db.fetchval(
            "SELECT barn_id FROM devices WHERE id = $1", device_id
        )

        # Sub-sensor identity (a/b for dual-SHT40 nodes). Default 'a' for
        # legacy single-sensor devices and unknown topics.
        sub_sensor = payload.get("_sub_sensor") or "a"

        # Support multiple sensor readings in one message
        # Format: {"temperature": 28.5, "humidity": 65.2}
        # Or: {"sensors": [{"type": "temperature", "value": 28.5, "unit": "°C"}]}
        sensors = payload.get("sensors")
        if sensors and isinstance(sensors, list):
            for s in sensors:
                stype = s.get("type", "unknown")
                sval = s.get("value", 0)
                await self._insert_sensor_reading(
                    now, device_id, stype,
                    sval, s.get("unit", ""),
                    barn_id, payload.get("cycle_id"),
                    sub_sensor,
                )
                await self._maybe_handle_mq_tare(device_id, stype, sval, now)
        else:
            # Flat format - iterate known sensor keys
            sensor_map = {
                "temperature": "°C",
                "humidity": "%",
                "light": "lux",
                "soil_moisture": "%",
                "co2": "ppm",
                "nh3": "ppm",
                "pressure": "hPa",
                "wind_speed": "m/s",
                "mq135_raw": "ADC",
                "mq137_raw": "ADC",
            }
            for key, unit in sensor_map.items():
                if key in payload:
                    value = payload[key]
                    if isinstance(value, (int, float)):
                        await self._insert_sensor_reading(
                            now, device_id, key, value, unit,
                            barn_id, payload.get("cycle_id"),
                            sub_sensor,
                        )
                        await self._maybe_handle_mq_tare(device_id, key, value, now)

    async def _insert_sensor_reading(
        self, time, device_id, sensor_type, value, unit, barn_id, cycle_id,
        sub_sensor: str = "a", conn=None,
    ):
        """Insert a single sensor reading.

        Dual-writes to:
          - sensor_data   (hypertable; full time-series — sub_sensor NOT stored here,
                          would force re-partitioning. Whichever sub-sensor wrote
                          last is what's in the history.)
          - sensor_latest (snapshot; one row per (device_id, sensor_type, sub_sensor))

        `conn` lets a caller that is already inside db.transaction() pass
        its connection so both halves of the dual-write join that
        transaction. Left as None, the two writes use independent pool
        connections — which is fine for a plain reading, but for the
        dimmer ingest it means sensor_data could commit while the
        dispatch-ack half rolls back.
        """
        run = conn.execute if conn is not None else db.execute

        # 1. Full time-series (no sub_sensor column on hypertable).
        await run(
            """INSERT INTO sensor_data (time, device_id, sensor_type, value, unit, barn_id, cycle_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7)""",
            time, device_id, sensor_type, float(value), unit, barn_id, cycle_id,
        )

        # 2. Snapshot — keep separate rows per sub_sensor so the join
        #    in brooder_service.py (`sl.sub_sensor = bzs.sub_sensor`) works.
        await run(
            """INSERT INTO sensor_latest (device_id, sensor_type, sub_sensor, value, unit, time, barn_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (device_id, sensor_type, sub_sensor)
            DO UPDATE SET value = EXCLUDED.value, unit = EXCLUDED.unit,
                          time = EXCLUDED.time, barn_id = EXCLUDED.barn_id""",
            device_id, sensor_type, sub_sensor, float(value), unit, time, barn_id,
        )

    async def _store_dimmer_reading(
        self, device_topic: str, device_id: int, payload: dict, now
    ) -> None:
        """Ingest one /sensor packet from a lighting brain.

        Lux goes to the SHARED sensor tables as sensor_type='light',
        unit='lux' — unlike EV-Sensor, a brain lives inside a barn and has
        a real barn_id, so there is no aggregate to poison and the
        /sensors page gets lux for free. (The EV tables exist because
        barn_id was NULL there, not because sensors need a private home.)

        `applied_pct` — what the device says its output actually is — is
        recorded SEPARATELY from the server's `planned_pct`. Merging them
        would recreate the "28 phút trước" bug: one number standing in
        for two different claims about the world.

        Everything below is one transaction. A sensor_data row that
        commits while its dispatch-ack half rolls back leaves the UI
        showing live lux next to a dispatch stuck at "chưa phản hồi"
        forever, with no way to tell the two apart.

        Anything rejected here is logged at WARNING, never DEBUG — see
        the _store_ev_reading comment and the migration 088 precedent,
        where a swallowed CHECK violation shipped with zero audit rows and
        no visible error.
        """
        lux = payload.get("lux")
        if not isinstance(lux, (int, float)) or isinstance(lux, bool) or lux < 0:
            # BH1750 returns -1.0 on I2C failure, so a negative value is
            # the sensor's own error sentinel, not a measurement. The same
            # mistake made 58% of the EV-Sensor readings useless in v1.0.0.
            #
            # Only the LUX is rejected. This used to `return` and drop the
            # whole packet, on the reasoning that the firmware re-sends seq
            # every 60s so the ack would land on a later packet. That
            # reasoning assumes the sensor eventually recovers, and with a
            # permanently absent BH1750 there is no later packet: applied_
            # pct stayed NULL forever and every dispatch read "chưa phản
            # hồi" for a brain that was driving the lamp perfectly. The
            # lux sensor is a sensor; applied_pct is the actuator, and one
            # being dead must not blind the other.
            logger.warning(
                "Dimmer brain %s (id=%s): no usable 'lux' (%r) — lux not stored, "
                "but applied_pct/seq in this packet ARE processed",
                device_topic, device_id, lux,
            )
            lux = None

        applied = payload.get("applied_pct")
        if not isinstance(applied, (int, float)) or isinstance(applied, bool):
            applied = None
        else:
            applied = int(applied)
            if not (0 <= applied <= 100):
                logger.warning(
                    "Dimmer brain %s reported out-of-range applied_pct=%r, "
                    "stored as NULL", device_topic, payload.get("applied_pct"),
                )
                applied = None

        seq = payload.get("seq")
        if not isinstance(seq, (int, float)) or isinstance(seq, bool):
            seq = None
        else:
            seq = int(seq)

        # Distinguish "the server told it 90%" from "it decided on 90% by
        # itself because it lost the server". Without this the audit trail
        # credits the server with a failsafe it never commanded.
        failsafe = payload.get("failsafe")
        source = {
            "boot": "failsafe_boot",
            "lost": "failsafe_lost",
        }.get(str(failsafe or "").lower(), "command")

        mode = payload.get("mode")
        mode = mode if mode in ("open_loop", "closed_loop_lux") else "open_loop"

        try:
            async with db.transaction() as tx:
                # Resolve BOTH the barn (for sensor_data) and the device
                # code (the history table's key) in one lookup. The
                # listener routes by mqtt_topic, but
                # `dimmer_power_history.device_code` and
                # `dimmer_zone_devices.device_code` are the devices
                # table's code — keying on the topic would make this ack
                # UPDATE miss every row the dispatcher wrote whenever the
                # topic carries a prefix.
                dev = await tx.fetchrow(
                    "SELECT barn_id, device_code FROM devices WHERE id = $1",
                    device_id,
                )
                barn_id = dev["barn_id"] if dev else None
                device_code = (dev["device_code"] if dev else None) or device_topic
                # Written inside the transaction, through the existing
                # helper, so sensor_latest is maintained by the same
                # path every other sensor type already uses. Skipped
                # entirely when lux is unusable — a dead light sensor
                # means no lux row, not a zero-lux row. `sensor_latest`
                # keeps its last good value, which is what an operator
                # needs to see (stale light reading) rather than a
                # fabricated 0.
                if lux is not None:
                    await self._insert_sensor_reading(
                        now, device_id, "light", float(lux), "lux",
                        barn_id, None, "a", conn=tx,
                    )

                # Ack path first. If this seq matches an open dispatch row,
                # closing THAT row is the whole story — writing a second
                # row for the same command would double-count it in the
                # timeline.
                closed = False
                if seq is not None and applied is not None:
                    closed = await tx.fetchval(
                        """UPDATE dimmer_power_history
                              SET applied_pct = $1, ack_at = $2
                            WHERE device_code = $3 AND seq = $4
                              AND applied_pct IS NULL
                        RETURNING TRUE""",
                        applied, now, device_code, seq,
                    ) is not None

                if applied is not None and not closed:
                    # No pending dispatch answered this — the device is
                    # reporting on its own, which for open_loop means it is
                    # running on failsafe, or simply echoing its last value.
                    # planned_pct mirrors applied_pct here because there is
                    # no server-side intent to record; zone_id stays NULL
                    # for the same reason. `source` is what separates this
                    # from a command the server actually issued.
                    #
                    # But ONLY when it is actually a change. The firmware
                    # reports every 60s regardless, so inserting
                    # unconditionally turned a device sitting still at its
                    # failsafe percentage into 1440 identical audit rows a
                    # day, and buried the one transition that mattered.
                    # Same rule as the dispatcher: this table records
                    # transitions, not samples. Compare against the last
                    # row for this device — value AND source, so
                    # failsafe_lost -> command at the same percentage is
                    # still recorded.
                    prev = await tx.fetchrow(
                        """SELECT applied_pct, source
                             FROM dimmer_power_history
                            WHERE device_code = $1
                            ORDER BY created_at DESC, id DESC
                            LIMIT 1""",
                        device_code,
                    )
                    unchanged = (
                        prev is not None
                        and prev["applied_pct"] == applied
                        and prev["source"] == source
                    )
                    if unchanged:
                        return

                    await tx.execute(
                        """INSERT INTO dimmer_power_history
                               (zone_id, device_code, channel, planned_pct,
                                applied_pct, mode, source, seq, ack_at, created_at)
                           VALUES (NULL, $1, 0, $2, $2, $3, $4, $5, $6, $6)""",
                        device_code, applied, mode, source, seq, now,
                    )
        except Exception as e:
            logger.warning(
                "Dimmer brain %s (id=%s): failed to store reading "
                "(lux=%s applied_pct=%s seq=%s): %s",
                device_topic, device_id, lux, applied, seq, e,
            )

    async def _store_ev_reading(self, device_id: int, payload: dict, now) -> None:
        """Store an outdoor EV-Sensor reading into ev_sensor_* tables.

        Deliberately NOT `sensor_data`: this device belongs to no barn, and
        `sensor_data` is barn-scoped — writing barn_id=NULL rows there would
        pollute the `sensor_hourly` aggregate and every un-filtered query.

        `now` is the server receive time, not the payload's `timestamp`
        field — that field is `millis()` (uptime), not epoch, in both the
        mother-sensor and dual-SHT40 firmwares.

        Both tables are written in one transaction: a row in the hypertable
        without its `ev_sensor_latest` counterpart would leave the UI
        showing a stale value forever.
        """
        temperature = payload.get("temperature")
        if not isinstance(temperature, (int, float)) or isinstance(temperature, bool):
            logger.warning(
                "EV-Sensor device_id=%s dropped: no numeric 'temperature' in payload %r",
                device_id, payload,
            )
            return

        humidity = payload.get("humidity")
        if not isinstance(humidity, (int, float)) or isinstance(humidity, bool):
            humidity = None

        rssi = payload.get("rssi")
        if not isinstance(rssi, (int, float)) or isinstance(rssi, bool):
            rssi = None
        else:
            rssi = int(rssi)

        raw = json.dumps(payload)

        try:
            async with db.transaction() as tx:
                await tx.execute(
                    """INSERT INTO ev_sensor_data
                           (time, device_id, temperature_c, humidity_c, rssi, raw)
                       VALUES ($1, $2, $3, $4, $5, $6::jsonb)""",
                    now, device_id, float(temperature),
                    float(humidity) if humidity is not None else None,
                    rssi, raw,
                )
                await tx.execute(
                    """INSERT INTO ev_sensor_latest
                           (device_id, time, temperature_c, humidity_c, rssi, raw, updated_at)
                       VALUES ($1, $2, $3, $4, $5, $6::jsonb, $2)
                       ON CONFLICT (device_id) DO UPDATE
                           SET time = EXCLUDED.time,
                               temperature_c = EXCLUDED.temperature_c,
                               humidity_c = EXCLUDED.humidity_c,
                               rssi = EXCLUDED.rssi,
                               raw = EXCLUDED.raw,
                               updated_at = EXCLUDED.updated_at""",
                    device_id, now, float(temperature),
                    float(humidity) if humidity is not None else None,
                    rssi, raw,
                )
        except Exception as e:
            # WARNING, never DEBUG. A CHECK violation here (out-of-range
            # temperature) means the device published garbage — the
            # _record_power_change() precedent swallowed exactly this at
            # DEBUG and migration 088 shipped with zero audit rows and no
            # visible error. The operator has to see it.
            logger.warning(
                "EV-Sensor device_id=%s: failed to store reading "
                "(temp=%s humidity=%s): %s",
                device_id, temperature, humidity, e,
            )

    async def _get_device_id(self, device_topic: str) -> tuple[int, str | None] | None:
        """Get (device_id, type_code) from topic, with cache.

        The type_code rides along so the ingest path can route EV-Sensor
        readings without a second query. `_ev_topics` is keyed by
        device_topic, so the same cache hit serves both concerns —
        steady state stays one lookup, zero queries.
        """
        cached = self._device_cache.get(device_topic)
        if cached is not None:
            return cached

        row = await db.fetchrow(
            """SELECT d.id, dt.code AS type_code
                 FROM devices d
                 LEFT JOIN device_types dt ON dt.id = d.device_type_id
                WHERE d.mqtt_topic = $1""",
            device_topic,
        )
        if not row:
            return None

        entry = (row["id"], row["type_code"])
        self._device_cache[device_topic] = entry
        self._seed_topic_cache(device_topic, row["type_code"], row["id"])
        return entry

    # Type codes that get their own ingest branch in _store_sensor_data.
    # Kept next to the helper rather than inline at each call site so a
    # future type cannot be half-added: there is one list to extend.
    _SPECIAL_INGEST_TYPES = {
        "ev_sensor": "_ev_topics",
        "dimmer_brain": "_dimmer_topics",
    }

    def _seed_topic_cache(self, device_topic: str, type_code, device_id: int) -> None:
        """Add a newly-seen topic to whichever ingest-routing set it belongs to.

        Called from the two places a device can appear without the startup
        cache having known about it: heartbeat auto-discovery and the
        auto-derive path for a pre-created row with a mistyped topic. Both
        were sites that seeded only _ev_topics, so a dimmer brain first seen
        through either one took the generic sensor_data branch and its lux
        landed as an ordinary 'light' reading with no dispatch history.
        """
        if not isinstance(type_code, str):
            return
        attr = self._SPECIAL_INGEST_TYPES.get(type_code.lower())
        if attr:
            getattr(self, attr).add(device_topic)
            if type_code.lower() == "dimmer_brain":
                logger.info(
                    "MqttListener: dimmer-brain topic %s (id=%s) — "
                    "ingest routed to _store_dimmer_reading",
                    device_topic, device_id,
                )

    async def refresh_dimmer_topic_cache(self) -> int:
        """Reload the set of lighting-brain topics from the DB.

        Mirrors refresh_ev_topic_cache — startup plus every device
        create/edit, so registering a brain in /devices takes effect
        without a restart. Called together with the EV refresh on purpose:
        an operator changing a device's type in /devices must not leave
        one of the two caches stale.
        """
        if not db.pool:
            return 0
        rows = await db.fetch(
            """SELECT d.mqtt_topic
                 FROM devices d
                 JOIN device_types dt ON dt.id = d.device_type_id
                WHERE dt.code = 'dimmer_brain' AND d.mqtt_topic IS NOT NULL"""
        )
        self._dimmer_topics = {r["mqtt_topic"] for r in rows}
        logger.info(
            "MqttListener: dimmer-brain topic cache loaded (%d topic(s))",
            len(self._dimmer_topics),
        )
        return len(self._dimmer_topics)

    async def refresh_ev_topic_cache(self) -> int:
        """Reload the set of EV-Sensor topics from the DB.

        Called at startup and after any device create/edit, so adding an
        EV node in /devices takes effect without a server restart.
        """
        if not db.pool:
            return 0
        rows = await db.fetch(
            """SELECT d.mqtt_topic
                 FROM devices d
                 JOIN device_types dt ON dt.id = d.device_type_id
                WHERE dt.code = 'ev_sensor' AND d.mqtt_topic IS NOT NULL"""
        )
        self._ev_topics = {r["mqtt_topic"] for r in rows}
        logger.info(
            "MqttListener: EV-Sensor topic cache loaded (%d topic(s))", len(self._ev_topics)
        )
        return len(self._ev_topics)


# Module-level singleton
mqtt_listener = MqttListener()
