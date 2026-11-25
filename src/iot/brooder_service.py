"""Brooder Service - Server-side PID for chicken brooder heating.

Architecture (Master-Edge with bumpless failsafe):
    ESP32 node                         Local Server (this module)
    ─────────                          ──────────────────────────
    2x SHT40 → min(T1,T2)  ──MQTT──►   Subscribe telemetry
                          ◄──MQTT──   Publish power (PID output)
                          ◄──MQTT──   Publish setpoint (cached in NVS on ESP32)

Day-age setpoint auto-calculated from cycle.brooding_start_date.
Manual override via brooder_nodes.manual_setpoint (Dashboard).

Failsafe: ESP32 switches to local PID if no MQTT cmd in 5s. This module
just needs to keep publishing — if it goes down, ESP32 holds last setpoint
from NVS.

Topics:
    Subscribe:  cfarm/brooder-+/telemetry  (QoS 0)
                cfarm/brooder-+/status     (QoS 1)
                cfarm/brooder-+/lwt        (QoS 1)
    Publish:    cfarm/brooder-{code}/power     (QoS 1, not retained)
                cfarm/brooder-{code}/setpoint  (QoS 1, retained)

Database:
    brooder_nodes (device_code PK, cycle_id FK→cycles.id, manual_setpoint,
                   enabled, created_at, updated_at)
    telemetry → reuses sensor_data hypertable (sensor_type='brooder_temp')
"""

import asyncio
import json
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Dict, List, Tuple

from src.iot.inverter_temp_controller import InverterTempController as PID  # noqa: F811  legacy alias
from src.iot.inverter_temp_controller import IncrementalInverterController  # 2026-09-29: PLUS TIME mode
from src.iot.inverter_temp_controller import ManifestController  # 2026-10-01: MANIFEST mode

from src.iot.mqtt_client import mqtt_client
from src.iot.device_state import EXPECTED_RESET_REASONS
from src.services.database.db import db

logger = logging.getLogger(__name__)


# ============================================================
# Power-history audit trail (brooder_power_history hypertable).
#
# Insertion policy: record ONLY when power % actually changes. A tick that
# publishes the same power as last time is not recorded — otherwise the
# PID's 4-6s cadence would inflate the table to 36k rows/day/heater.
# The single-ESP and zone controllers each track their own "last recorded"
# field on the in-memory state and compare before INSERTing.
# ============================================================

async def _record_power_change(
    *,
    device_code: str,
    channel: int,
    power_pct: int,
    setpoint_c: Optional[float],
    pid_input_c: Optional[float],
    source: str,                       # 'pid' | 'setpoint_change' | 'mode_change' | 'manual_override'
    zone_id: Optional[int] = None,
    heater_id: Optional[int] = None,
    note: Optional[str] = None,
) -> None:
    """Append one row to brooder_power_history. Best-effort, never raises.

    Called from PID loops, manual setpoint changes, and mode transitions.
    Failures are logged at DEBUG so they don't pollute stderr.log but are
    visible to anyone chasing a missing audit row.
    """
    try:
        await db.execute(
            """
            INSERT INTO brooder_power_history
                (zone_id, heater_id, device_code, channel,
                 power_pct, setpoint_c, pid_input_c, source, note)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
            """,
            zone_id, heater_id, device_code, channel,
            power_pct, setpoint_c, pid_input_c, source, note,
        )
    except Exception as e:
        logger.debug(f"brooder_power_history insert skipped: {e}")


async def _record_mode_change(node: "BrooderNode",
                              old_mode: str,
                              new_mode: str,
                              *,
                              note: Optional[str] = None,
                              zone_id: Optional[int] = None,
                              heater_id: Optional[int] = None,
                              channel: int = 1) -> None:
    """Record one brooder_power_history row for a node-level mode change.

    No-op when old_mode == new_mode (caller may still call without guarding).
    Records at the node's current ``last_power_sent`` so the audit trail can
    answer "what power was the heater at when it entered failsafe?".
    """
    if old_mode == new_mode:
        return
    parts = [f"{old_mode}→{new_mode}"]
    if note:
        parts.append(note)
    await _record_power_change(
        zone_id=zone_id, heater_id=heater_id,
        device_code=node.device_code, channel=channel,
        power_pct=node.last_power_sent or 0,
        setpoint_c=node.pid.setpoint if node.pid else None,
        pid_input_c=node.last_temp_min,
        source='mode_change',
        note='; '.join(parts),
    )


async def _maybe_record_pid_heartbeat(
    h, *, temp: float, out_pct: int, source_label: str, source: str = "pid"
) -> None:
    """Write a heartbeat audit row if HEARTBEAT_AUDIT_S has elapsed
    since the last heartbeat.

    Used by both skip-gate and compute branches of _tick_device_heaters so
    the operator can see the controller is reading temp vs setpoint during
    long steady-state stretches (output % unchanged). Does NOT touch
    h.last_power_pct_recorded — that's the real-change dedup key and must
    stay independent so the next real-change audit row is still recorded.

    `source` is the controller that actually owns the output this tick
    ('pid' or 'plus_time'). It was previously hardcoded to 'pid_heartbeat',
    which mislabelled every PLUS TIME heartbeat as positional PID — that
    made the audit log look like two controllers were fighting when only
    one was running. `source_label` ('skip' for the skip-gate branch,
    'compute' for the compute branch with unchanged output) goes in `note`.
    """
    if h.last_pid_input_at is None:
        return  # no PID has ever run for this heater — nothing to heartbeat
    now = datetime.now(timezone.utc)
    if h.last_heartbeat_at is not None and \
       (now - h.last_heartbeat_at).total_seconds() < PID_HEARTBEAT_AUDIT_S:
        return
    h.last_heartbeat_at = now
    idle_s = int((now - h.last_pid_input_at).total_seconds())
    await _record_power_change(
        zone_id=h.zone_id, heater_id=h.id,
        device_code=h.device_code, channel=h.channel,
        power_pct=out_pct,
        setpoint_c=h.pid.setpoint,
        pid_input_c=temp,
        source=source,
        note=f'{source_label} idle {idle_s}s',
    )


# ============================================================
# CMD ACK TRACKER (Phase 1 of end-to-end cmd_id + cmd_ack plan)
# ============================================================
#
# Server-side half of the ESP32 cmd_id round-trip (Phase 1 of 3).
# Goal: prove "server SENT command X" actually reaches the device, not
# just "server queued it on the broker". The current audit log only
# captures the publish side; a WiFi flap, dropped QoS packet, or ESP32
# mid-WDT-reset can swallow a command without leaving any trace.
#
# Phase 1 (server-only, 2026-09-27):
#   - Every `/power` publish carries a monotonic `cmd_id` int in payload.
#     Old firmware ignores unknown JSON keys (ArduinoJson tolerates them),
#     so existing ESP32 keep working unchanged.
#   - Subscribe `cfarm/+/cmd_ack` for Phase 2 firmware's ack messages.
#     In Phase 1 this stays silent — the sweep will mark every command
#     MISSING_ACK after 5s, which is the EXPECTED baseline we can grep
#     against later.
#   - Periodic sweep (1Hz) writes `cmd_ack_timeout` audit rows for any
#     in-flight cmd_id older than CMD_ACK_TIMEOUT_S. Keepalive source
#     is excluded to avoid audit-table flood (~14k rows/day/device).
#
# Phase 2 (firmware): ESP32 echoes {cmd_id} back on /cmd_ack after
#   applying the power command. Server matches by cmd_id, writes
#   `cmd_ack` audit row with measured latency.
#
# Phase 3 (rollout): flash firmware to one device at a time, verify,
#   then proceed. See plan doc 2026-09-27.

CMD_ACK_TIMEOUT_S = 5.0  # 5s = generous for QoS1 + worst-case broker latency
CMD_ACK_KEEPALIVE_TIMEOUT_LOG = False  # keepalives skip timeout audit rows


class _PendingCmd:
    """In-flight command awaiting ack. Lightweight value object."""
    __slots__ = (
        "cmd_id", "device_code", "channel", "zone_id", "heater_id",
        "power_pct", "setpoint_c", "pid_input_c", "source", "note",
        "sent_at",
    )
    def __init__(self, *, cmd_id, device_code, channel, zone_id, heater_id,
                 power_pct, setpoint_c, pid_input_c, source, note, sent_at):
        self.cmd_id = cmd_id
        self.device_code = device_code
        self.channel = channel
        self.zone_id = zone_id
        self.heater_id = heater_id
        self.power_pct = power_pct
        self.setpoint_c = setpoint_c
        self.pid_input_c = pid_input_c
        self.source = source
        self.note = note
        self.sent_at = sent_at


class CmdAckTracker:
    """Server-side tracker for `cmd_id` ↔ `cmd_ack` round-trip on /power.

    Thread-safety: register_send / mark_acked may be called from any
    thread (MQTT callback runs on paho's IO thread; sweep runs on the
    asyncio loop). A single threading.Lock guards the pending dict.

    Lifecycle:
      - __init__: subscribe MQTT (safe at import time — pattern used by
        BrooderController / ZoneController / HeaterController).
      - start(): create the asyncio sweep task. Call once from main.py
        startup_event AFTER mqtt_client.connect() so the broker is up
        before any acks arrive.
    """

    def __init__(self):
        self._pending: Dict[int, _PendingCmd] = {}
        self._lock = threading.Lock()
        self._next_cmd_id = 0
        self._sweep_task: Optional[asyncio.Task] = None
        # Subscribe at construction time. mqtt_client is module-level
        # singleton; broker may not be connected yet, but in-process
        # dispatch is independent of broker connection.
        mqtt_client.subscribe("cfarm/+/cmd_ack", self._on_cmd_ack)

    def register_send(self, *, device_code: str, channel: int,
                       zone_id: Optional[int], heater_id: Optional[int],
                       power_pct: int, setpoint_c: Optional[float],
                       pid_input_c: Optional[float], source: str,
                       note: Optional[str] = None) -> int:
        """Allocate next monotonic cmd_id, record in-flight metadata.

        Caller MUST publish payload with the returned cmd_id. If the
        corresponding ack doesn't arrive within CMD_ACK_TIMEOUT_S, the
        sweep loop writes a `cmd_ack_timeout` audit row (skipping
        source='keepalive' to avoid noise).
        """
        with self._lock:
            self._next_cmd_id += 1
            cid = self._next_cmd_id
            self._pending[cid] = _PendingCmd(
                cmd_id=cid, device_code=device_code, channel=channel,
                zone_id=zone_id, heater_id=heater_id,
                power_pct=power_pct, setpoint_c=setpoint_c,
                pid_input_c=pid_input_c, source=source,
                note=note or "", sent_at=datetime.now(timezone.utc),
            )
            return cid

    def mark_acked(self, cmd_id: int) -> Optional[_PendingCmd]:
        """Resolve an ack. Returns the pending entry (and removes it) or
        None if cmd_id was unknown / already acked. Schedules an audit
        row on the asyncio loop (this is called from the MQTT IO
        thread, not async)."""
        with self._lock:
            entry = self._pending.pop(cmd_id, None)
        if entry is None:
            return None
        latency_ms = (datetime.now(timezone.utc) - entry.sent_at).total_seconds() * 1000
        # Schedule audit row on the captured asyncio loop. Phase 1 will
        # rarely hit this branch (firmware doesn't ack yet); Phase 2+
        # firmware will. Best-effort — if the loop has been torn down
        # the audit row is dropped (not critical).
        mqtt_client.schedule_coroutine(_record_power_change(
            zone_id=entry.zone_id, heater_id=entry.heater_id,
            device_code=entry.device_code, channel=entry.channel,
            power_pct=entry.power_pct,
            setpoint_c=entry.setpoint_c,
            pid_input_c=entry.pid_input_c,
            source='cmd_ack',
            note=f"cmd_id={cmd_id} latency={latency_ms:.0f}ms",
        ))
        return entry

    def _on_cmd_ack(self, topic: str, payload) -> None:
        """MQTT callback for `cfarm/+/cmd_ack`. Runs on paho IO thread.

        Phase 2 firmware publishes JSON: {cmd_id, device_code, status,
        applied_pct, msg}. status="ignored" with msg="heater_disabled"
        signals firmware v1.5.3+ rejected the /power because the
        heaterEnabled gate is false — we then inhibit further publishes
        to stop the PID integral wind-up loop.
        """
        if isinstance(payload, (bytes, bytearray)):
            try:
                payload = json.loads(payload.decode('utf-8'))
            except Exception:
                return
        if not isinstance(payload, dict):
            return
        cmd_id = payload.get('cmd_id')
        if cmd_id is None:
            return
        try:
            entry = self.mark_acked(int(cmd_id))
        except (TypeError, ValueError):
            return
        # Firmware v2.0.0 only emits status="applied" or "ignored" with
        # msg="Cong suat khong nam trong 0..100" (out-of-range guard).
        # The v1.5.4 "heater_disabled" ack is gone — firmware no longer
        # carries the heaterEnabled gate (server is sole authority).
        # mark_acked() above already recorded the entry for audit;
        # any 'ignored' status is just one-off garbage from server-side
        # bad payload and needs no special handling.

    def start(self) -> None:
        """Start the sweep task. Idempotent."""
        if self._sweep_task is not None and not self._sweep_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("CmdAckTracker.start() called outside an event loop")
            return
        self._sweep_task = loop.create_task(self._sweep_loop())
        logger.info("CmdAckTracker: sweep task started")

    async def stop(self) -> None:
        if self._sweep_task and not self._sweep_task.done():
            self._sweep_task.cancel()
            try:
                await self._sweep_task
            except asyncio.CancelledError:
                pass

    async def _sweep_loop(self) -> None:
        """Scan pending dict every 1s. Mark entries older than timeout
        as `cmd_ack_timeout` (skip keepalive source)."""
        while True:
            try:
                await asyncio.sleep(1)
                await self._sweep_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"CmdAckTracker sweep error: {e}", exc_info=True)

    async def _sweep_once(self) -> None:
        now = datetime.now(timezone.utc)
        expired: List[_PendingCmd] = []
        with self._lock:
            for cid, entry in list(self._pending.items()):
                age_s = (now - entry.sent_at).total_seconds()
                if age_s > CMD_ACK_TIMEOUT_S:
                    expired.append(entry)
                    del self._pending[cid]
        for entry in expired:
            # Keepalive publishes every 6s per device — without this
            # guard the audit table would balloon to ~28k rows/day/device.
            # Phase 2 ack-matching gives us per-command coverage without
            # the noise; missing keepalives only matter if telemetry also
            # stops, which the existing staleness detector already catches.
            if entry.source == 'keepalive':
                continue
            await _record_power_change(
                zone_id=entry.zone_id, heater_id=entry.heater_id,
                device_code=entry.device_code, channel=entry.channel,
                power_pct=entry.power_pct,
                setpoint_c=entry.setpoint_c,
                pid_input_c=entry.pid_input_c,
                source='cmd_ack_timeout',
                note=f"cmd_id={entry.cmd_id} MISSING (no ack in {CMD_ACK_TIMEOUT_S:.0f}s)",
            )
            logger.warning(
                f"CmdAckTracker: cmd_id={entry.cmd_id} {entry.device_code} "
                f"ch{entry.channel} {entry.source} MISSING (no ack in "
                f"{CMD_ACK_TIMEOUT_S:.0f}s)"
            )

    # ─── diagnostics ─────────────────────────────────────────

    def stats(self) -> dict:
        with self._lock:
            pending = len(self._pending)
            oldest_cid = min(self._pending) if self._pending else None
        return {
            "pending_count":    pending,
            "next_cmd_id":      self._next_cmd_id,
            "oldest_pending":   oldest_cid,
            "timeout_s":        CMD_ACK_TIMEOUT_S,
        }


# ============================================================
# Module-level singleton — imported wherever /power publishes happen.
# ============================================================

cmd_ack_tracker = CmdAckTracker()


# ============================================================
# SETPOINT TABLE (Vietnamese free-range tropical chickens)
# Day-age (1-indexed) → setpoint °C
# ============================================================

SETPOINT_TABLE: List[tuple] = [
    (1,   3,   33.5),
    (4,   7,   32.0),
    (8,   14,  29.5),
    (15,  21,  27.0),
    (22,  28,  25.0),
    (29, 999,  22.0),    # 29+ → 22°C (or heater OFF via manual override)
]

DEFAULT_SETPOINT_C    = 33.5
# Max setpoint the server will accept. Bumped down from 38.0°C on 2026-09-18 —
# chicks cooked past 35°C start to show mortality spike in week 1.
#
# CẢNH BÁO 2026-09-30: comment cũ ở đây nói firmware có chốt nhiệt mềm
# EMERGENCY_MAX_TEMP_C (latch 35.1°C / release 34.6°C) và bảo "firmware clamps
# incoming setpoints". Điều đó KHÔNG còn đúng với firmware v2.0.1: node sưởi
# là "pure actuator" — không đọc nhiệt độ và bỏ qua trường `setpoint` trong
# payload. Xem firmware/esp32_brooder/esp32_brooder.ino dòng 24.
#
# Hệ quả: ô quá nhiệt PHẦN MỀM chỉ còn ở server side. Nếu server chết, chống
# nóng duy nhất là rơ-le bimetal cơ khí 38°C trên dây L — mà đó là chống quá
# nhiệt, KHÔNG phải chống quá setpoint. FAILSAFE_POWER_PCT của firmware chống
# lạnh, không chống nóng.
#
# Người vận hành đã được thông báo rủi ro này và chọn không khôi phục chốt mềm
# (2026-09-30). Xem docs/plus-time-discussion-log.md §11.6.
MAX_SAFE_TEMPERATURE  = 34.6
TELEMETRY_STALE_S     = 120    # Mark node as stale after 2 minutes no data
SENSOR_TYPE_CODE      = "brooder_temp"   # entry in sensor_types table
SENSOR_TYPE_POWER_CODE = "brooder_power"  # actuator output stream (%)


def _seconds_since(dt: Optional[datetime]) -> Optional[int]:
    """Seconds between now (UTC) and ``dt``. None when ``dt`` is None.

    Used by ``BrooderNode.to_dict`` / ``Zone.to_dict`` to expose a
    humanizable ``last_seen_seconds`` for the UI (color-coded by freshness).
    Returned as int (not float) so JSON consumers don't carry trailing noise.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))


def _max_member_last_seen(zone) -> Optional[int]:
    """Smallest (i.e. freshest) ``last_seen_seconds`` across zone members.

    A zone with one fresh + one stale member should look fresh overall —
    "last activity" should mean "most recent activity". Returns None when
    no member has ever reported telemetry.
    """
    freshest: Optional[int] = None
    for n in zone.member_nodes.values():
        s = _seconds_since(n.last_telemetry_at)
        if s is None:
            continue
        if freshest is None or s < freshest:
            freshest = s
    return freshest


def build_setpoint_payload(setpoint: float, manual_override: bool,
                           fallback_delta_c: float) -> dict:
    """Single source for the MQTT setpoint payload published to ESP32.

    All 5 publish sites in this module + 1 in routes/brooder.py use this
    helper so that adding a new field (e.g. emergency_off, sensor_bias)
    requires editing one place, not six. Mirrors firmware topic_setpoint
    schema in esp32_brooder.ino. mac `now()` is captured here so the
    timestamp is consistent with the moment of publish.
    """
    return {
        "setpoint":         setpoint,
        "max_safe":         MAX_SAFE_TEMPERATURE,
        "manual_override":  manual_override,
        "fallback_delta_c": fallback_delta_c,
        "ts":               datetime.now(timezone.utc).isoformat(),
    }


def extract_device_code(topic: str) -> Optional[str]:
    """Parse device code from a `cfarm/brooder-{code}/...` MQTT topic.

    Used by both BrooderController (per-node legacy path) and ZoneController
    (multi-ESP zone path). Module-level helper because both controllers
    subscribe to the same topic prefix and parse identically — keeping this
    out of class scope avoids subtle drift if one class updated its
    predicate but the other didn't.
    """
    parts = topic.split('/')
    if len(parts) >= 3 and parts[0] == 'cfarm' and parts[1].startswith('brooder-'):
        return parts[1][len('brooder-'):]
    return None

# Zone-reference (reference sensor) tunables
ZONE_TEMP_PUBLISH_S   = 20     # Server → brooder zone_temp cadence
ZONE_TEMP_STALE_S     = 180    # Drop a sensor reading older than 3 min (was 5)
ZONE_TEMP_SENSOR_TYPE = "temperature"  # sensor_latest.sensor_type for env sensors

# PID power-publish heartbeat to ESP32. Firmware FAILSAFE_TIMEOUT_MS=5000
# (esp32_brooder.ino:116) → lastMqttCmdMs resets only on /power or /cmd topics
# (NOT on /setpoint). If server only publishes /power when input changes,
# ESP32 would stay in FAILSAFE for the full 5s timeout window. PID_HEARTBEAT_S=4
# (just under 5s) keeps ESP32 in NORMAL continuously when server is alive and
# telemetry is flowing — but doesn't drown MQTT (one publish per telemetry
# event since telemetry cadence is 5s). Both BrooderController._tick_pid and
# ZoneController._tick_zone_pid use this constant for the skip window.
PID_HEARTBEAT_S       = 4

# Brooder-power-history PID heartbeat (diagnostic audit row written by
# _maybe_record_pid_heartbeat every HEARTBEAT_AUDIT_S seconds even when
# power % doesn't change). Tells operator "PID is alive + reading SP/input"
# during long steady-state stretches. Distinct from PID_HEARTBEAT_S above
# (which is the MQTT-publish cadence to keep ESP32 FAILSAFE happy).
PID_HEARTBEAT_AUDIT_S = float(os.environ.get("BROODER_PID_HEARTBEAT_S", "30"))

# PID tuning — v1.4.1 spam-failsafe + temp-stability pack (2026-09-23):
# - Kp 12 -> 6:  was overshooting setpoint by 2-3 degC then snapping to 0%
#               on overshoot correction (user-reported "100% rồi tắt luôn"
#               = visible 100->0 snap). Half as aggressive ramp-up.
# - Slew clamp:  limits raw PID output to +-SLEW_PCT_PER_TICK per publish
#               cycle. PID still computes true target; client only sees
#               gradual change.
# Matches the firmware local-PID so server and failsafe behave identically.
# 2026-09-29: Kp 6 -> 8 + Ki 0.5 -> 1.0. Operator feedback: with sample_time
# at 2s and slew 25%/s the PID was climbing only ~2%/tick on cold-start
# ("vài % một rất lâu" — a few percent at a time is too slow for hot
# weather response). With Kp=8 and Ki=1.0 + wall-clock dt:
#   cold-start (err=+5 degC): first tick target = 8*5 + 1.0*5*5 = 65 %
#   second tick target = 8*5 + 1.0*5*5*2 = 90 %
#   third tick target = 100 % (clamped)
# So cold-start reaches 100% in 3 ticks (was 30+ ticks). Near setpoint the
# v1.5.7 inverter-spec behavior (holding power from I, soft-cutoff at +0.5)
# still applies — only the cold-start ramp speed changed.
PID_KP = 8.0
# v1.5.7: Ki bumped 0.25 -> 0.5 per operator's inverter spec. Faster
# integral accumulation matches the heat-loss rate of a chicken brooder
# (~50-100W through insulation) so holding power stabilizes within
# 100-200s of reaching setpoint instead of 5-10 minutes.
# 2026-09-29: Ki 0.5 -> 1.0 (paired with Kp bump, see above).
PID_KI = 1.0
PID_KD = 25.0
PID_OUTPUT_LIMITS = (0, 100)
PID_SAMPLE_TIME_S  = 2.0
# 2026-09-29: ramp ceiling for InverterTempController. With sample_time=2.0s
# + slew 25%/s -> max 50% change per tick. Cold-start reaches 0->100 in ~2 ticks
# (was 5+ ticks at the old 10%/s default). Stops being the bottleneck —
# operator said the slow ramp made hot-weather response sluggish.
PID_SLEW_RATE_PER_SEC = 25.0
# 2026-09-29: per-tick min/max step. Operator feedback: PID was responding
# only 2-5%/tick near setpoint — too slow to compensate when sun hits /
# weather shifts, causing large thermal oscillation. With min_step=23 the
# PID forces a real swing every direction change (e.g. 50% -> 73% or
# 50% -> 27%) instead of crawling. max_step=70 caps the swing so we never
# slam from 0 to 100 in one tick (which would stress the heater relay).
# Min step only fires when delta != 0; at steady state the controller
# sits quietly (no forced oscillation).
PID_MIN_STEP_PCT  = 23.0
PID_MAX_STEP_PCT  = 70.0

# ── PLUS TIME controller (operator-approved 2026-09-29 spec) ────────
# Velocity/incremental PID parameters used ONLY when PLUS TIME mode is
# active for a zone. Distinct from the positional PID constants above —
# the two algorithms are independent (IncrementalInverterController is
# its own class). Operator-approved parameters for Zone 49 calibration.
#
# 2026-09-30: weights are no longer module-level constants — they're loaded
# from the singleton row in brooder_plus_time_tuning (see migration 095) and
# cached in _plus_time_tuning_cache. Hot-reloadable via
# POST /api/brooder/plus-time/tuning. Defaults below are used when the DB
# row is missing (first-run safety) and must match the seed in
# scripts/095_plus_time_tuning.sql.

# Operator-approved defaults (Zone 49 calibration, 2026-09-29).
PLUS_TIME_TUNING_DEFAULTS: Dict[str, float] = {
    "kp": 14.0, "ki": 0.03, "kd": 20.0,
    "deadband_c": 0.20, "max_delta_per_cycle": 5.0,
    "min_output_pct": 0.0, "max_output_pct": 95.0,
    "t_band_c": 0.8, "t_over_c": 0.5, "ramp_rate_c_per_min": 0.4,
    "trim_rate_pct": 2.0,
    "descent_scale": 2.0, "min_step_pct": 12.0,
}

# Allowed ranges for operator-driven edits (Pydantic mirrors these in
# src/server/routes/brooder.py:PlusTimeTuningRequest).
PLUS_TIME_TUNING_BOUNDS: Dict[str, Tuple[float, float]] = {
    "kp": (0.0, 100.0), "ki": (0.0, 5.0), "kd": (0.0, 100.0),
    "deadband_c": (0.0, 5.0), "max_delta_per_cycle": (0.0, 50.0),
    "min_output_pct": (0.0, 100.0), "max_output_pct": (0.0, 100.0),
    "t_band_c": (0.0, 10.0), "t_over_c": (0.0, 5.0),
    "ramp_rate_c_per_min": (0.0, 5.0),
    "trim_rate_pct": (0.0, 20.0),
    "descent_scale": (1.0, 5.0), "min_step_pct": (0.0, 50.0),
}

# Module-level cache. Populated at server startup by
# load_plus_time_tuning_from_db() and refreshed in-place by
# update_plus_time_tuning(). Reads on every compute_power_plus_time call
# are dict-get — safe under CPython GIL (single-bytecode assignment).
_plus_time_tuning_cache: Dict[str, float] = {}


def _tuning_hash(t: Dict[str, float]) -> str:
    """Stable string hash for tuning dict — used by Heater.compute_power_plus_time
    to detect tuning changes and recreate the IncrementalInverterController."""
    return "|".join(f"{k}={t[k]:.6f}" for k in sorted(t))


def _plus_time_tuning() -> Dict[str, float]:
    """Return the current PLUS TIME tuning dict (cached).

    Always returns a fresh dict so callers can't accidentally mutate the
    cache. If the cache hasn't been populated yet (e.g. test isolation),
    returns the operator-approved defaults as a safe fallback.
    """
    if not _plus_time_tuning_cache:
        return dict(PLUS_TIME_TUNING_DEFAULTS)
    return dict(_plus_time_tuning_cache)


async def load_plus_time_tuning_from_db() -> Dict[str, float]:
    """Load the singleton tuning row from brooder_plus_time_tuning into the
    module-level cache. Called at server startup (after DB pool is ready)
    and at the start of update_plus_time_tuning() for cache refresh.

    First-run safety: if the row is missing (e.g. operator ran POST without
    migration 095 having been applied), insert a defaults row, then re-read.
    """
    global _plus_time_tuning_cache
    row = await db.fetchrow("SELECT * FROM brooder_plus_time_tuning WHERE id = 1")
    if row is None:
        # First-run safety — seed defaults so the row exists, then read.
        seed = ", ".join(f"{k}={v}" for k, v in PLUS_TIME_TUNING_DEFAULTS.items())
        try:
            await db.execute(
                f"INSERT INTO brooder_plus_time_tuning (id, {seed}) "
                f"VALUES (1) ON CONFLICT (id) DO NOTHING"
            )
        except Exception as e:
            logger.warning("PLUS TIME tuning seed INSERT failed (table missing?): %s", e)
            _plus_time_tuning_cache = dict(PLUS_TIME_TUNING_DEFAULTS)
            return _plus_time_tuning_cache
        row = await db.fetchrow("SELECT * FROM brooder_plus_time_tuning WHERE id = 1")
    if row is None:
        _plus_time_tuning_cache = dict(PLUS_TIME_TUNING_DEFAULTS)
    else:
        # Strip metadata columns — only tuning weights go into the cache.
        _plus_time_tuning_cache = {
            k: float(v) for k, v in dict(row).items()
            if k in PLUS_TIME_TUNING_DEFAULTS
        }
    logger.info(
        "PLUS TIME tuning loaded: Kp=%s Ki=%s Kd=%s T_band=%s T_over=%s "
        "ramp=%s slew_cap=%s deadband=%s trim=%s descent_x=%s",
        _plus_time_tuning_cache.get("kp"),
        _plus_time_tuning_cache.get("ki"),
        _plus_time_tuning_cache.get("kd"),
        _plus_time_tuning_cache.get("t_band_c"),
        _plus_time_tuning_cache.get("t_over_c"),
        _plus_time_tuning_cache.get("ramp_rate_c_per_min"),
        _plus_time_tuning_cache.get("max_delta_per_cycle"),
        _plus_time_tuning_cache.get("deadband_c"),
        _plus_time_tuning_cache.get("trim_rate_pct"),
        _plus_time_tuning_cache.get("descent_scale"),
    )
    return _plus_time_tuning_cache


async def update_plus_time_tuning(new_values: Dict[str, float],
                                  updated_by: str = "") -> Dict[str, float]:
    """Persist new tuning values to DB, refresh cache. Validates ranges.

    `new_values` is a partial dict — unspecified fields keep their current
    values. Raises ValueError on out-of-range or unknown keys (the API
    layer converts these to HTTP 422 via Pydantic).

    Returns the post-update cache (always has all 10 keys).
    """
    global _plus_time_tuning_cache
    # Build merged dict from current cache + new values
    merged = dict(_plus_time_tuning_cache) if _plus_time_tuning_cache else dict(PLUS_TIME_TUNING_DEFAULTS)
    # Validate every key the caller sent
    for k, v in new_values.items():
        if k not in PLUS_TIME_TUNING_BOUNDS:
            raise ValueError(f"Unknown tuning field: {k}")
        lo, hi = PLUS_TIME_TUNING_BOUNDS[k]
        if not (lo <= float(v) <= hi):
            raise ValueError(f"{k}={v} out of range [{lo}, {hi}]")
        merged[k] = float(v)
    # Persist full row via INSERT ... ON CONFLICT — mirrors sync_config pattern
    cols = list(merged.keys())
    placeholders = ", ".join(f"${i+1}" for i in range(len(cols)))
    update_set = ", ".join(f"{k}=EXCLUDED.{k}" for k in cols)
    args = list(merged.values()) + [updated_by or "anonymous"]
    await db.execute(
        f"INSERT INTO brooder_plus_time_tuning "
        f"(id, {', '.join(cols)}, updated_at, updated_by) "
        f"VALUES (1, {placeholders}, NOW(), ${len(cols)+1}) "
        f"ON CONFLICT (id) DO UPDATE SET "
        f"{update_set}, updated_at=NOW(), updated_by=EXCLUDED.updated_by",
        *args,
    )
    # Atomic cache refresh (single dict assignment under GIL).
    _plus_time_tuning_cache = merged
    logger.info(
        "PLUS TIME tuning updated by %s: %s",
        updated_by or "anonymous",
        ", ".join(f"{k}={v}" for k, v in new_values.items()),
    )
    return _plus_time_tuning_cache


# ── MANIFEST tuning (2026-10-01) ────────────────────────────────────────
# Same shape as the PLUS TIME block above: a singleton DB row, a module-level
# cache, hot-reloadable without a restart. The seed in
# scripts/100_manifest_tuning.sql MUST match these defaults.
#
# The estimation gates (min_r2, min_span_pct, min_mean_power_pct, window_min)
# live here rather than in the estimator module so the operator can retune
# them from the same screen as the control weights — the two are a matched
# pair, and loosening one without the other is how a fit starts returning
# noise.
#
# Note there is no ki here, and there never should be. See the class
# docstring of ManifestController for why the anchor row already fills that
# role and an integral term would only fight it.

MANIFEST_TUNING_DEFAULTS: Dict[str, float] = {
    # Control weights.
    "kp_manifest": 12.0,        # % of power per °C of trimmed error, near target
    # Far-from-setpoint gain, split at fast_err_c. One gain could not do
    # both: at 12 a 0.5 °C error produced +4.3%, so a zone half a degree
    # cold sat on its anchor and never recovered — and because the output
    # was 0.3% from target, no slew cap was ever binding, so raising one
    # would have changed nothing.
    "kp_far": 40.0,
    "deadband_c": 0.15,         # no trim inside this band; power holds P*
    "corr_band_pct": 25.0,      # the trim may never leave ± this around P*
    # Two-tier slew (2026-10-01). The single flat cap these replaced capped
    # every tick at 5%, so reaching a 60% anchor took twelve ticks of the zone
    # still being cold — the cap was the temperature swing, not a rail. Far
    # from setpoint the step is large so the zone gets to the anchor promptly;
    # close to setpoint it is small so it settles instead of overshooting.
    "fast_err_c": 0.3,          # beyond this |error|, use fast_step_pct
    "fast_step_pct": 20.0,      # slew cap per tick while off target
    "slow_step_pct": 2.0,       # slew cap per tick while on target
    "min_output_pct": 0.0,
    "max_output_pct": 95.0,
    "t_over_c": 0.5,            # over-temp cutoff — unchanged protection
    "lambda_correction": 0.15,  # how fast an 'auto' anchor tracks P*
    # Estimation gates.
    "min_mean_power_pct": 20.0,  # reject daytime: no excitation, no fit
    "min_r2": 0.30,
    "min_span_pct": 40.0,
    "window_min": 60.0,
    # Observer (2026-10-01) — the anchor tuner that replaced the offline
    # regression. These govern anchor += ki * (T_set - T) * dt, which is the
    # operator's hand-trimming loop, closed.
    #
    # ki and the per-cycle cap were doubled on 2026-10-02: at ki=0.5 the
    # anchor needed ~80 min to close the 19% gap between the hand-set 57%
    # and the ~76% the night actually demanded. The ceiling on how fast this
    # can go is not the loop gain but the measurement delay against the
    # plant. Measured from the two clean power steps in zone 49 on
    # 2026-10-01, the zone takes 180-295 min to answer a change in power,
    # while the observer's own signal is the mean over obs_window_min —
    # a margin of 12-20x. ki and cap share that margin, so doubling the
    # step spends a quarter of it. Raising ki without shortening the
    # window would raise loop gain against a fixed delay, which is how an
    # integral tuner starts hunting.
    #
    # Note what this cannot fix: a faster anchor does not warm the zone
    # faster. The plant is the slow part, and the response to a zone that
    # is genuinely too cold belongs to kp_far, not to this integrator.
    "obs_ki_pct_per_c_min": 1.0,   # integral gain, % per °C per minute
    "obs_max_step_pct": 3.0,       # hard cap on one cycle's move
    "obs_deadband_c": 0.15,        # inside this, hold — "already good"
    "obs_window_min": 15.0,        # averaging window for temp + dT/dt
    "obs_max_dev_c": 1.5,          # only tune while this close to setpoint
    # Ambient feedforward (2026-10-02). % of power added to the anchor per
    # °C that outdoor temperature sits below the 7-day reference. SHIPS
    # AT 0.0, which means OFF: the bias is then exactly 0.0% and this
    # round changed no power output anywhere in the system.
    #
    # The number it is NOT is 11.7, from the old `P* = 393.2 − 11.7·T_amb`
    # formula. That coefficient was fit on 44 hourly points that were the
    # same daily curve repeated three times, so hour-of-day and outdoor
    # temperature were collinear and the fit could not separate heat loss
    # from the time of day. The arithmetic also fails: 11.7 %/°C across an
    # 8 °C night is +94%, nearly the whole power range, for an insulated
    # barn. At the live 28.5 °C it predicts 59.7% where the zone holds
    # 45–47%. See src/iot/ambient_feedforward.py and brooder_ambient_log.
    "amb_gain_pct_per_c": 0.0,
}

MANIFEST_TUNING_BOUNDS: Dict[str, Tuple[float, float]] = {
    "kp_manifest": (0.0, 100.0),
    "kp_far": (0.0, 200.0),
    "deadband_c": (0.0, 5.0),
    "corr_band_pct": (0.0, 60.0),
    "fast_err_c": (0.0, 5.0),
    "fast_step_pct": (0.0, 100.0),
    "slow_step_pct": (0.0, 100.0),
    "min_output_pct": (0.0, 100.0),
    "max_output_pct": (0.0, 100.0),
    "t_over_c": (0.0, 5.0),
    "lambda_correction": (0.0, 1.0),
    "min_mean_power_pct": (0.0, 100.0),
    "min_r2": (0.0, 0.95),
    "min_span_pct": (0.0, 100.0),
    "window_min": (5.0, 240.0),
    "obs_ki_pct_per_c_min": (0.0, 20.0),
    "obs_max_step_pct": (0.0, 50.0),
    "obs_deadband_c": (0.0, 2.0),
    "obs_window_min": (5.0, 240.0),
    "obs_max_dev_c": (0.0, 10.0),
    # Zero is the shipped default and the disabled state. The upper bound
    # of 4 %/°C is already a large correction: 10 °C below the reference
    # would already hit the ±15% clamp in ambient_feedforward.
    "amb_gain_pct_per_c": (0.0, 4.0),
}

_manifest_tuning_cache: Dict[str, float] = {}


def _manifest_tuning() -> Dict[str, float]:
    """Current MANIFEST tuning (cached copy; safe to mutate the result)."""
    if not _manifest_tuning_cache:
        return dict(MANIFEST_TUNING_DEFAULTS)
    return dict(_manifest_tuning_cache)


async def load_manifest_tuning_from_db() -> Dict[str, float]:
    """Load the singleton tuning row into the module cache. Same first-run
    safety as PLUS TIME: if the row is missing, seed it."""
    global _manifest_tuning_cache
    row = await db.fetchrow("SELECT * FROM brooder_manifest_tuning WHERE id = 1")
    if row is None:
        seed = ", ".join(f"{k}={v}" for k, v in MANIFEST_TUNING_DEFAULTS.items())
        try:
            await db.execute(
                f"INSERT INTO brooder_manifest_tuning (id, {seed}) "
                f"VALUES (1) ON CONFLICT (id) DO NOTHING"
            )
        except Exception as e:
            logger.warning("MANIFEST tuning seed INSERT failed (table missing?): %s", e)
            _manifest_tuning_cache = dict(MANIFEST_TUNING_DEFAULTS)
            return _manifest_tuning_cache
        row = await db.fetchrow("SELECT * FROM brooder_manifest_tuning WHERE id = 1")
    _manifest_tuning_cache = (
        {k: float(v) for k, v in dict(row).items()
         if k in MANIFEST_TUNING_DEFAULTS}
        if row is not None else dict(MANIFEST_TUNING_DEFAULTS)
    )
    logger.info(
        "MANIFEST tuning loaded: kp=%s (near) / %s (far) deadband=%s "
        "corr_band=%s slew=%s/%s (over %s°C) lambda=%s "
        "gates(r2=%s span=%s meanP=%s window=%smin)",
        *(_manifest_tuning_cache.get(k) for k in
          ("kp_manifest", "kp_far", "deadband_c", "corr_band_pct",
           "slow_step_pct", "fast_step_pct", "fast_err_c",
           "lambda_correction", "min_r2",
           "min_span_pct", "min_mean_power_pct", "window_min")),
    )
    return _manifest_tuning_cache


async def update_manifest_tuning(new_values: Dict[str, float],
                                 updated_by: str = "") -> Dict[str, float]:
    """Persist a partial tuning update and refresh the cache in place."""
    global _manifest_tuning_cache
    merged = (dict(_manifest_tuning_cache) if _manifest_tuning_cache
              else dict(MANIFEST_TUNING_DEFAULTS))
    for k, v in new_values.items():
        if k not in MANIFEST_TUNING_BOUNDS:
            raise ValueError(f"Unknown MANIFEST tuning field: {k}")
        lo, hi = MANIFEST_TUNING_BOUNDS[k]
        if not (lo <= float(v) <= hi):
            raise ValueError(f"{k}={v} out of range [{lo}, {hi}]")
        merged[k] = float(v)
    cols = list(merged.keys())
    placeholders = ", ".join(f"${i+1}" for i in range(len(cols)))
    update_set = ", ".join(f"{k}=EXCLUDED.{k}" for k in cols)
    await db.execute(
        f"INSERT INTO brooder_manifest_tuning "
        f"(id, {', '.join(cols)}, updated_at, updated_by) "
        f"VALUES (1, {placeholders}, NOW(), ${len(cols)+1}) "
        f"ON CONFLICT (id) DO UPDATE SET "
        f"{update_set}, updated_at=NOW(), updated_by=EXCLUDED.updated_by",
        *list(merged.values()), updated_by or "anonymous",
    )
    _manifest_tuning_cache = merged
    logger.info("MANIFEST tuning updated by %s: %s",
                updated_by or "anonymous",
                ", ".join(f"{k}={v}" for k, v in new_values.items()))
    return _manifest_tuning_cache


# Deadband — v1.4.1: 0.1°C → 0.5°C. Was too narrow — temp rounding caused
# output flip across setpoint. Holding ±0.5°C eliminates that bump while
# not adding meaningful static offset (chick comfort band is ±0.5-1°C).
DEADBAND_C = 0.5

# Approach band — 2026-09-28 (operator feedback from Zone 49): inside this
# band around setpoint, drop integral contribution and use proportional-only
# response. Prevents the "PID only knows how to increase, not decrease"
# behavior caused by integral windup holding output high after a long
# cold period — even when zone temp has crossed above setpoint. Slew-clamp
# (SLEW_PCT_PER_TICK) still smooths the transition; proportional-only
# naturally provides the gradient response the operator wants:
#   |err|=0.2°C → P≈1.2% (just inside band)
#   |err|=0.1°C → P≈0.6% (deep in band)
#   |err|<0.05°C → 0% (settles)
#   err<0 (above setpoint) → 0% (no heating)
# Tunable per zone if needed; 0.2°C matches operator's stated preference.
APPROACH_BAND_C = 0.2

# Slew-rate limit (v1.4.1) — max % change per publish tick. Telemetry
# cadence 5s; PID_HEARTBEAT_S=4s skip-gate → effective publish 5s. So
# 5%/5s = 1%/s ramp speed. Slowly reaches target on cold-start but
# eliminates bang-bang visible to user. Firmware-side failsafe mode
# uses MAX_SLEW_PER_SEC=8 (~3%/s) separately; this constant is for the
# NORMAL mode server-side clamp.
SLEW_PCT_PER_TICK = 5


# ============================================================
# ZONE-TEMP BLENDING (pure helper, no I/O)
# ============================================================
def blend_zone_temp(rows, now=None, stale_s: float = ZONE_TEMP_STALE_S):
    """Weighted-average zone temperature from reference sensors.

    `rows` is an iterable of dicts with keys:
        - temp:       float | None  (the latest reading)
        - weight:     float          (default 1.0)
        - last_seen:  datetime | None  (when the reading arrived)

    Returns (value, fresh_count) where value is the weighted average
    in °C, or None if no fresh readings contributed.

    Stale filter: any reading older than `stale_s` is dropped.
    Zero-weight filter: a sensor with weight=0 contributes nothing but
    does not crash the average.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    weighted_sum = 0.0
    weight_total = 0.0
    fresh_count = 0
    for r in rows:
        temp = r.get("temp")
        last_seen = r.get("last_seen")
        if temp is None or last_seen is None:
            continue
        age = (now - last_seen).total_seconds()
        if age > stale_s:
            continue
        w_raw = r.get("weight")
        # None / missing → 1.0; explicit 0.0 is preserved (operator disable).
        w = 1.0 if w_raw is None else float(w_raw)
        if w <= 0:
            continue
        weighted_sum += float(temp) * w
        weight_total += w
        fresh_count += 1
    if fresh_count == 0 or weight_total <= 0:
        return (None, 0)
    return (weighted_sum / weight_total, fresh_count)


# ============================================================
# PID TUNING (carbon fiber heater via phase-angle SSR)
# Conservative tuning per design v1.0.8: goal is ±0.5°C zone stability
# using zone-reference sensors (heater-zone SHT40 is NOT a control input).
# ============================================================


def calc_setpoint_for_day_age(day_age: int) -> float:
    """Return setpoint (°C) based on day_age (1-indexed)."""
    if day_age < 1:
        return SETPOINT_TABLE[0][2]
    for min_age, max_age, sp in SETPOINT_TABLE:
        if min_age <= day_age <= max_age:
            return sp
    return SETPOINT_TABLE[-1][2]


# ============================================================
# PROFILE CACHE (Phase 1 + 2)
# ============================================================
# A cached resolution of (cycle → profile → stage) computed once per periodic
# tick. Avoids N DB lookups inside current_setpoint() and lets the PID
# reference the resolved setpoint without hitting the DB on every telemetry
# arrival.
# ============================================================


@dataclass
class CachedProfile:
    profile_code:    str
    stage_id:        int
    setpoint_target: float
    heater_limit:    float
    night_boost:     float
    humidity_range:  Tuple[Optional[float], Optional[float]]


# ============================================================
# PER-NODE STATE
# ============================================================

@dataclass
class BrooderNode:
    device_code: str
    cycle_id: Optional[int] = None
    brooding_start_date: Optional[date] = None
    manual_setpoint: Optional[float] = None      # Dashboard override (None = auto)
    fallback_delta_c: float = 0.0                # Admin-tuned offset for Tier-2 fallback
    enabled: bool = True

    # Profile cache (Phase 1+2): filled by BrooderController._refresh_profile_caches.
    # When set, current_setpoint() returns profile_cache.setpoint_target (+night_boost)
    # instead of falling back to SETPOINT_TABLE day-age lookup.
    profile_cache: Optional["CachedProfile"]     = None
    profile_cache_cycle_date: Optional[date]     = None
    profile_cache_night_flag: Optional[bool]     = None

    # PID
    pid: Optional[PID] = None

    # Telemetry cache
    last_temp1: Optional[float] = None
    last_temp2: Optional[float] = None
    last_temp_min: Optional[float] = None
    last_hum_avg: Optional[float] = None
    last_telemetry_at: Optional[datetime] = None

    # Zone (reference sensor) cache
    last_zone_temp: Optional[float] = None       # weighted-avg of zone sensors
    last_zone_temp_at: Optional[datetime] = None # when we last computed it
    zone_sensors_count: int = 0                  # # configured reference sensors
    pid_source: Optional[str] = None             # "zone" | "local+delta" (echoed from ESP)

    # PID input cache — used to skip _tick_pid when the input hasn't actually
    # changed (telemetry arrives every 5s; zone_temp only changes every 20s).
    # Without this gate the simple_pid integral accumulates 4× the same error
    # per real measurement, causing windup + overshoot.
    last_pid_input: Optional[float] = None
    last_pid_input_at: Optional[datetime] = None

    # v1.3.0: zone_temp low-pass filter (α=0.3, τ≈2.5s with 5s tick).
    # Server-side smoothing for Tier-1 input. The zone_temp payload arrives
    # in 20s steps (large discrete jumps when sensor readings change), and
    # Kd=25 multiplied by a 20s step would cause D-term spikes. Filtering
    # the zone input before PID makes step changes gradual.
    zone_lpf: Optional[float] = None
    zone_lpf_init: bool = False

    # Sent state
    # 2026-09-27: default None (was 0) so the keepalive `is None` gate at
    # line 942 actually trips for nodes that have never run PID. With the
    # old int=0 default, a Split-Brain device (BrooderController node also
    # owned by HeaterController) would publish {power: 0} every 4s because
    # the is-None check passed. None trips the guard correctly.
    last_power_sent: Optional[int] = None
    last_power_sent_recorded: Optional[int] = None  # last value written to brooder_power_history
    last_setpoint_sent: Optional[float] = None
    last_setpoint_sent_at: Optional[datetime] = None
    # v1.5.4: set when firmware rejects /power with msg="heater_disabled".
    # Skips both keepalive + main PID publish until zone sensors recover.
    # Cleared in BrooderController._publish_zone_temps when sources > 0.
    power_publish_inhibited: bool = False

    # 2026-09-29: PLUS TIME mode controller (lazy-created). Independent of
    # the positional `pid` above. See Heater.plus_time_pid for full rationale.
    plus_time_pid: Optional["IncrementalInverterController"] = None
    _was_plus_time: bool = False

    # Status
    mode: str = "unknown"     # normal | failsafe | offline | stale
    last_error: Optional[str] = None

    def __post_init__(self):
        # 2026-09-29: re-introduce sample_time=PID_SAMPLE_TIME_S=2.0 after
        # telemetry cadence dropped from 5s -> 2s. PID tick is driven ONLY by
        # telemetry events (_tick_device_heaters -> mqtt_client.schedule_coroutine),
        # not by zone_temp payloads (those only update current_temp cache).
        # So dt is reliably 2.0 between calls; D-on-Measurement no longer sees
        # 10x jitter kick when zone_temp arrives between telemetry events.
        # Slew rate lifted from controller default 10%/s -> 25%/s (operator
        # feedback 2026-09-29: cold-start ramp too slow at 2s tick).
        # Min/max step (23/70) added: every direction change produces a real
        # swing instead of 2-5% crawl (operator feedback 2026-09-29: large
        # thermal oscillation because PID bù chậm).
        self.pid = PID(
            Kp=PID_KP, Ki=PID_KI, Kd=PID_KD,
            setpoint=self.current_setpoint(),
            output_limits=PID_OUTPUT_LIMITS,
            sample_time=PID_SAMPLE_TIME_S,
            slew_rate_per_sec=PID_SLEW_RATE_PER_SEC,
            min_step_pct=PID_MIN_STEP_PCT,
            max_step_pct=PID_MAX_STEP_PCT,
        )
        self.pid.auto_mode = True

    # --------------------------------------------------------

    def current_setpoint(self) -> float:
        if self.manual_setpoint is not None:
            return self.manual_setpoint
        # Profile cache (Phase 1+2): if cycle has an active profile assignment
        # AND we're inside [start_date, end_date], use the resolved stage.
        if self.profile_cache is not None:
            sp = self.profile_cache.setpoint_target
            if self.profile_cache_night_flag:
                sp += self.profile_cache.night_boost
            return min(sp, MAX_SAFE_TEMPERATURE)
        # Legacy day-age fallback (kept for backward compat with cycles
        # that have no brooder_profile_id assigned).
        if self.brooding_start_date is None:
            return DEFAULT_SETPOINT_C
        days = (date.today() - self.brooding_start_date).days + 1
        return calc_setpoint_for_day_age(days)

    def current_day_age(self) -> Optional[int]:
        if self.brooding_start_date is None:
            return None
        return (date.today() - self.brooding_start_date).days + 1

    def update_pid_setpoint(self) -> None:
        sp = self.current_setpoint()
        if abs(self.pid.setpoint - sp) > 0.01:
            self.pid.setpoint = sp
            logger.info(f"Brooder {self.device_code}: setpoint → {sp:.2f}°C")

    def compute_power(self, current_temp: float, *, skip_slew: bool = False) -> int:
        """Compute the brooder-node power output.

        skip_slew (v1.5.5, mirror of Heater.compute_power): bypass the
        slew-rate clamp so an override→PID transition snaps in one tick
        instead of slowly ramping. Not currently used by BrooderController
        (no boost/standby override there) but kept for API symmetry with
        Heater.compute_power.

        2026-09-29: pass actual wall-clock dt to InverterTempController so
        I/D terms use real elapsed time. sample_time=PID_SAMPLE_TIME_S=2.0
        is now just the "expected nominal cadence" used for D-term init
        only; the per-call dt comes from last_pid_input_at. This makes the
        controller work correctly BOTH before firmware reflash (5s cadence)
        AND after reflash (2s cadence) without code changes.
        """
        self.update_pid_setpoint()
        dt = None
        if self.last_pid_input_at is not None:
            dt = (datetime.now(timezone.utc) - self.last_pid_input_at).total_seconds()
            # Clamp dt to a sane range so a long pause doesn't blow up the
            # integral accumulator when telemetry resumes after a gap.
            dt = max(0.1, min(dt, 30.0))
        # v1.5.7: delegates to InverterTempController — handles P+I+D,
        # integral clamp [0,100], D-on-Measurement, soft-cutoff at
        # T_set + 0.5°C, and slew internally. Mirrors Heater.compute_power.
        raw = self.pid(current_temp, dt=dt, skip_slew=skip_slew)
        return int(round(raw))

    def compute_power_plus_time(self, current_temp: float) -> int:
        """Compute power via IncrementalInverterController (PLUS TIME mode).
        Mirror of Heater.compute_power_plus_time for BrooderNode — same
        lazy-create + seed-from-last_output + hot-reload semantics."""
        self.update_pid_setpoint()
        tuning = _plus_time_tuning()
        tuning_hash = _tuning_hash(tuning)
        if (self.plus_time_pid is None
                or getattr(self.plus_time_pid, "_init_tuning_hash", None) != tuning_hash):
            self.plus_time_pid = IncrementalInverterController(
                setpoint=self.current_setpoint(),
                Kp=tuning["kp"], Ki=tuning["ki"], Kd=tuning["kd"],
                deadband_c=tuning["deadband_c"],
                max_delta_per_cycle=tuning["max_delta_per_cycle"],
                min_output_pct=tuning["min_output_pct"],
                max_output_pct=tuning["max_output_pct"],
                t_band_c=tuning["t_band_c"],
                t_over_c=tuning["t_over_c"],
                ramp_rate_c_per_min=tuning["ramp_rate_c_per_min"],
                trim_rate_pct=tuning["trim_rate_pct"],
                descent_scale=tuning["descent_scale"],
            min_step_pct=tuning["min_step_pct"],
            )
            self.plus_time_pid._init_tuning_hash = tuning_hash
            if self.last_power_sent is not None:
                self.plus_time_pid._current_output = float(self.last_power_sent)
        target_sp = self.current_setpoint()
        if abs(self.plus_time_pid.setpoint - target_sp) > 0.001:
            self.plus_time_pid.set_setpoint(target_sp)
        dt = None
        if self.last_pid_input_at is not None:
            dt = (datetime.now(timezone.utc) - self.last_pid_input_at).total_seconds()
            dt = max(0.1, min(dt, 30.0))
        raw = self.plus_time_pid(current_temp, dt=dt)
        return int(round(raw))

    def reset_pid_bumpless(self, last_output_pct: Optional[int] = None) -> None:
        """Reset PID for clean handoff (cycle change, manual clear, etc.)."""
        if last_output_pct is not None:
            # simple-pid: set_auto_mode(True, last_output) → resume from this output
            self.pid.set_auto_mode(True, last_output_pct)
        else:
            self.pid.reset()

    def is_online(self) -> bool:
        if self.last_telemetry_at is None:
            return False
        age = (datetime.now(timezone.utc) - self.last_telemetry_at).total_seconds()
        return age < 30

    @staticmethod
    def _classify_node_error(
        current_error: Optional[str],
        sensor_state: Optional[str],
        reset_reason: Optional[str],
    ) -> Optional[str]:
        """Compute the new last_error string from firmware-reported state.

        Two inputs (sensor_state, reset_reason) drive three outcomes:
          - Priority 1: sensor is bad  → "sensor_<state>" (sensor wins over
            reset_reason because a dead sensor masks boot reason too — the
            operator needs to know the sensor is broken before chasing
            reset causes).
          - Priority 2: abnormal boot → "reset_<reason>" (e.g. "reset_wdt").
          - No anomaly  → clear the stale error (only if it matches the
            sensor_/reset_ prefix so unrelated errors aren't accidentally
            wiped).

        Returns the new error string (possibly None if cleared).
        """
        # Priority 1: sensor in a bad state. Both 'latched_dead' (5+
        # consecutive read failures) and 'unresponsive' (single transient
        # miss) deserve dashboard attention.
        if sensor_state in ("latched_dead", "unresponsive"):
            return f"sensor_{sensor_state}"

        # Priority 2: abnormal reset reason. EXPECTED_RESET_REASONS is the
        # shared allowlist (firmware doesn't bump a counter for these —
        # they're benign boot paths).
        if reset_reason and reset_reason not in EXPECTED_RESET_REASONS:
            return f"reset_{reset_reason}"

        # No current anomaly — clear any stale error we previously set, but
        # only if it matches one of our own prefixes so we don't accidentally
        # erase an error set by some other code path (e.g. compute_power
        # errors at line ~1111).
        if current_error and (
            current_error.startswith("sensor_")
            or current_error.startswith("reset_")
        ):
            return None
        return current_error

    def to_dict(self) -> dict:
        return {
            "device_code":        self.device_code,
            "cycle_id":           self.cycle_id,
            "day_age":            self.current_day_age(),
            "enabled":            self.enabled,
            "mode":               self.mode,
            "online":             self.is_online(),
            "setpoint":           self.current_setpoint(),
            "manual_setpoint":    self.manual_setpoint,
            "fallback_delta_c":   self.fallback_delta_c,
            "last_temp1":         self.last_temp1,
            "last_temp2":         self.last_temp2,
            "last_temp_min":      self.last_temp_min,
            "last_hum_avg":       self.last_hum_avg,
            "last_telemetry_at":  self.last_telemetry_at.isoformat() if self.last_telemetry_at else None,
            "last_power_sent":    self.last_power_sent,
            "last_setpoint_sent": self.last_setpoint_sent,
            "last_setpoint_sent_at": (
                self.last_setpoint_sent_at.isoformat()
                if self.last_setpoint_sent_at else None
            ),
            "last_zone_temp":       self.last_zone_temp,
            "last_zone_temp_at":    (
                self.last_zone_temp_at.isoformat()
                if self.last_zone_temp_at else None
            ),
            "zone_sensors_count":   self.zone_sensors_count,
            "pid_source":           self.pid_source,
            "last_error":         self.last_error,
            # UI-friendly: seconds since last telemetry (None if never).
            # Pair with `last_telemetry_at` so clients can format relative time.
            "last_seen_seconds":    _seconds_since(self.last_telemetry_at),
        }


# ============================================================
# CONTROLLER (singleton)
# ============================================================

class BrooderController:
    """Manages all brooder nodes. One process-wide singleton."""

    def __init__(self):
        self.nodes: Dict[str, BrooderNode] = {}
        self._running = False
        self._periodic_task: Optional[asyncio.Task] = None
        # Profile cache dirty flag — flipped by invalidate_profile_cache() or
        # by _reload_config when a node's cycle_id changes. Forces a refresh
        # on the next periodic tick.
        self._profile_cache_dirty: bool = False

    # ─── lifecycle ─────────────────────────────────────────

    async def start(self) -> None:
        """Load config, subscribe MQTT, start periodic task."""
        # v1.3.2 fix (2026-09-21): cancel leftover asyncio tasks from a prior
        # incarnation. BrooderController is a singleton on the FastAPI app —
        # when the server restarts (guardian recovers it), the process is
        # fresh but the SAME class instance is reused via lifespan. Without
        # this cleanup, each restart accumulates N keepalive loops alongside
        # the new one → exponential growth in /power publish rate (observed
        # live: 5 publishes in 7ms after a few restarts) and eventual OOM.
        for attr in ("_periodic_task", "_zone_task", "_keepalive_task"):
            t = getattr(self, attr, None)
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

        if self._running:
            return
        self._running = True
        await self._load_nodes()
        self._subscribe_mqtt()
        self._periodic_task = asyncio.create_task(self._periodic_loop())
        self._zone_task = asyncio.create_task(self._zone_temp_loop())
        # v1.3.0: keepalive watchdog — publishes current power every 6s
        # independent of telemetry. Keeps ESP in NORMAL when telemetry is
        # jittery but server is alive. Without this, server→ESP timeout
        # could trip from a single delayed telemetry packet.
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())
        logger.info(f"BrooderController started: {len(self.nodes)} nodes loaded")

    async def stop(self) -> None:
        self._running = False
        for t in (self._periodic_task,
                 getattr(self, "_zone_task", None),
                 getattr(self, "_keepalive_task", None)):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        logger.info("BrooderController stopped")

    async def _zone_temp_loop(self) -> None:
        """Independent 20s cadence for zone_temp publishing.

        Kept separate from the 60s _periodic_loop so we don't pay the
        config-reload cost 3× per minute.
        """
        while self._running:
            try:
                await asyncio.sleep(ZONE_TEMP_PUBLISH_S)
                await self._publish_zone_temps()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Brooder zone_temp loop error: {e}", exc_info=True)

    # ─── keepalive watchdog (v1.3.0) ────────────────────────
    #
    # Publishes a `power` message every 6s with the LAST power value the
    # server commanded — no PID recompute, no telemetry needed. This keeps
    # ESP in MODE_NORMAL across telemetry gaps/jitter even when no fresh
    # measurement has arrived. Cadence is 6s, just under the firmware
    # FAILSAFE_TIMEOUT_MS=8000 (was 5000; bumped to 8000 in v1.3.0), so
    # one missed keepalive window still has 2s of margin before failsafe.

    # v1.3.3 (2026-09-23): 6→4s. Fix spam-failsafe loop observed on barn-05
    # (esp32-2588 / esp-brooder-000000 flickered normal↔failsafe ~113× / 2h).
    # Doubles publish density → with FAILSAFE_TIMEOUT_MS=15s (firmware),
    # margin jumps from 9s to 11s. Firmware-side bump to 60s proposed in
    # firmware patch (separate flash).
    KEEPALIVE_INTERVAL_S = 4

    async def _keepalive_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self.KEEPALIVE_INTERVAL_S)
                await self._publish_keepalive_power()
            except asyncio.CancelledError:
                break
            except Exception as e:
                # log + immediately retry next iteration (don't swallow time)
                logger.error(f"Brooder keepalive loop error: {e}", exc_info=True)
                # Small backoff so a tight exception loop doesn't burn CPU,
                # but keep it short so we don't accumulate gaps.
                await asyncio.sleep(1)

    async def _publish_keepalive_power(self) -> None:
        for code, node in self.nodes.items():
            # 2026-09-27: Split-Brain guard. Mirror of _tick_pid gate at
            # line 1265 — if HeaterController owns this device, surrender
            # the keepalive path entirely. Without this, the legacy
            # BrooderController keepalive publishes {power: 0} every 4s
            # (BrooderNode.last_power_sent defaults to 0 and _tick_pid
            # never sets it because the gate skips it). The firmware then
            # applies 0% to both channels until the next HeaterController
            # PID tick overwrites it. HeaterController has its own keepalive
            # (every 6s, _publish_keepalive_power at line 3745) so the
            # firmware's FAILSAFE_TIMEOUT_MS=60000 is safely under-run.
            if code in heater_controller.heaters_by_device:
                continue
            if not node.enabled:
                continue
            # v1.5.4: skip when firmware has signaled heater_disabled via
            # cmd_ack (e.g. admin removed the last zone sensor mid-cycle).
            # Cleared in _publish_zone_temps when sensors come back.
            # (We deliberately do NOT gate on zone_sensors_count here —
            # in the heater-first model that count reflects zone-pool sensors
            # only, NOT heater-specific sensors, so it would incorrectly
            # block devices that heat from per-heater rows. The firmware
            # gate is authoritative for "is this device allowed to heat".)
            if node.power_publish_inhibited:
                continue
            # Skip if we never sent a power value yet (no PID has run).
            # First PID run is gated on telemetry arrival.
            if node.last_power_sent is None:
                continue
            topic = f"cfarm/brooder-{code}/power"
            payload = {
                "power":    node.last_power_sent,
                "setpoint": round(node.pid.setpoint, 2),
                "ts":       datetime.now(timezone.utc).isoformat(),
                "keepalive": True,
            }
            # Phase 1 (2026-09-27): attach cmd_id so Phase 2 firmware can
            # ack. Old firmware ignores unknown keys — no behavior change.
            payload["cmd_id"] = cmd_ack_tracker.register_send(
                device_code=code, channel=1,
                zone_id=None, heater_id=None,
                power_pct=node.last_power_sent,
                setpoint_c=node.pid.setpoint,
                pid_input_c=node.last_temp_min,
                source='keepalive',
            )
            try:
                mqtt_client.publish(topic, payload, qos=1)
            except Exception as e:
                logger.debug(f"Brooder {code}: keepalive publish failed: {e}")

    # ─── zone-reference (reference sensors) ────────────────
    #
    # Each brooder pulls its zone temperature from N ESP-sensor devices in the
    # same barn. Server blends their latest temperature readings (weighted avg)
    # and publishes the result to cfarm/brooder-{code}/zone_temp every 20s.
    # ESP uses the zone reading as the sole PID input in Tier 1 — NO blend
    # with its own SHT40 in that tier. Tier 2 falls back to filtered local
    # SHT40 minus an admin-tuned delta when zone_temp is stale (>3 min).
    # Local-only mode disables the heater entirely if even the SHT40 fails.

    async def _publish_zone_temps(self) -> None:
        """Run once per periodic tick: for each brooder with reference
        sensors attached, compute the weighted-avg zone temperature from
        sensor_latest and publish via MQTT.

        Reads from sensor_latest (snapshot, fast) — NOT sensor_data
        (hypertable). Joins devices for current barn context, but barn
        filtering is already enforced by what the admin attached.
        """
        now = datetime.now(timezone.utc)
        for code, node in self.nodes.items():
            if not node.enabled:
                continue
            try:
                rows = await db.fetch(
                    """
                    SELECT
                        bzs.sensor_device_code,
                        bzs.weight,
                        bzs.sub_sensor,
                        sl.value      AS temp,
                        sl.time       AS last_seen,
                        d.barn_id     AS sensor_barn_id,
                        d.name        AS sensor_name
                    FROM brooder_zone_sensors bzs
                    -- v2.0.0 fix: JOIN through brooder_zone_devices to find the
                    -- zone for this brooder, instead of filtering directly on
                    -- bzs.brooder_device_code (which is NULL for wizard-created
                    -- per-heater bindings). Works for BOTH legacy per-brooder
                    -- bindings (brooder_device_code set) AND wizard-created
                    -- bindings (brooder_device_code NULL but zone_id set).
                    JOIN brooder_zone_devices bzd
                         ON bzd.zone_id = bzs.zone_id
                    JOIN devices d
                         ON d.device_code = bzs.sensor_device_code
                    LEFT JOIN sensor_latest sl
                         ON sl.device_id = d.id
                        AND sl.sensor_type = $2
                        AND sl.sub_sensor  = bzs.sub_sensor
                    WHERE bzd.brooder_device_code = $1
                    ORDER BY bzs.id
                    """,
                    code, ZONE_TEMP_SENSOR_TYPE,
                )
            except Exception as e:
                logger.debug(f"Brooder {code}: zone-sensor query failed: {e}")
                continue

            node.zone_sensors_count = len(rows)
            if not rows:
                # No sensors configured → publish zero source count so ESP
                # can clear its stale zone_temp cache.
                node.last_zone_temp = None
                node.last_zone_temp_at = now
                self._send_zone_temp(code, None, 0)
                continue

            # Filter to fresh readings (≤ ZONE_TEMP_STALE_S old)
            weighted_sum = 0.0
            weight_total = 0.0
            fresh_count = 0
            for r in rows:
                if r["temp"] is None:
                    continue
                if r["last_seen"] is None:
                    continue
                age = (now - r["last_seen"]).total_seconds()
                if age > ZONE_TEMP_STALE_S:
                    continue
                w = float(r["weight"] or 1.0)
                weighted_sum += float(r["temp"]) * w
                weight_total += w
                fresh_count += 1

            if fresh_count == 0 or weight_total <= 0:
                # All sensors stale → don't override ESP's stale cache;
                # publish an explicit "no_fresh" sentinel so ESP knows.
                node.last_zone_temp = None
                node.last_zone_temp_at = now
                self._send_zone_temp(code, None, 0)
                continue

            zone_temp = weighted_sum / weight_total
            node.last_zone_temp = zone_temp
            node.last_zone_temp_at = now
            self._send_zone_temp(code, zone_temp, fresh_count)
            # v1.5.4: zone sensors recovered → un-inhibit /power publishes.
            # Without this, an admin who briefly removed the last sensor
            # would have the heater stay OFF forever even after re-attaching.
            if node.power_publish_inhibited:
                node.power_publish_inhibited = False
                logger.info(
                    f"Brooder {code}: zone sensors recovered ({fresh_count} "
                    f"fresh sources) → resuming /power publishes"
                )

    def _send_zone_temp(self, code: str,
                        value: Optional[float], source_count: int) -> None:
        """Publish zone_temp payload to MQTT.

        value=None with source_count=0  → ESP should drop its cache and
                                          fall back to local-only.
        value=N    → use 50/50 blend.
        """
        topic = f"cfarm/brooder-{code}/zone_temp"
        payload = {
            "temp":         value,            # None if no fresh sources
            "source_count": source_count,
            "stale_max_s":  ZONE_TEMP_STALE_S,
            "ts":           datetime.now(timezone.utc).isoformat(),
        }
        try:
            mqtt_client.publish(topic, payload, qos=0, retain=False)
        except Exception as e:
            logger.debug(f"Brooder {code}: zone_temp publish failed: {e}")

    # ─── DB loading ────────────────────────────────────────

    async def _load_nodes(self) -> None:
        """Load all enabled brooder_nodes from DB; join with cycles for start_date."""
        try:
            rows = await db.fetch("""
                SELECT device_code, cycle_id, manual_setpoint, fallback_delta_c, enabled
                FROM brooder_nodes
            """)
        except Exception as e:
            logger.error(f"Brooder: failed to load nodes (table missing?): {e}")
            return

        loaded_codes = set()
        for r in rows:
            code = r['device_code']
            loaded_codes.add(code)
            brooding_start = None
            if r['cycle_id']:
                try:
                    cycle = await db.fetchrow(
                        "SELECT start_date FROM cycles WHERE id = $1", r['cycle_id']
                    )
                    if cycle and cycle['start_date']:
                        brooding_start = cycle['start_date']
                except Exception as e:
                    logger.warning(f"Brooder: cycle lookup failed for {code}: {e}")

            if code in self.nodes:
                # Update existing in-place to preserve PID state
                node = self.nodes[code]
                node.cycle_id = r['cycle_id']
                node.brooding_start_date = brooding_start
                if node.manual_setpoint != r['manual_setpoint']:
                    node.manual_setpoint = r['manual_setpoint']
                    node.update_pid_setpoint()
                node.fallback_delta_c = float(r['fallback_delta_c'] or 0.0)
                node.enabled = r['enabled']
            else:
                self.nodes[code] = BrooderNode(
                    device_code=code,
                    cycle_id=r['cycle_id'],
                    brooding_start_date=brooding_start,
                    manual_setpoint=r['manual_setpoint'],
                    fallback_delta_c=float(r['fallback_delta_c'] or 0.0),
                    enabled=r['enabled'],
                )

    # ─── MQTT subscription ─────────────────────────────────

    def _subscribe_mqtt(self) -> None:
        """Subscribe to brooder telemetry/status/lwt topics.

        NOTE: MQTT spec [MQTT-4.7.3-1] requires '+' to be the ENTIRE
        level — patterns like 'cfarm/brooder-+/telemetry' are INVALID
        and will raise ValueError in paho-mqtt on reconnect, killing
        the MQTT listener thread. Use 'cfarm/+/telemetry' and filter
        by topic prefix in the handler.
        """
        mqtt_client.subscribe("cfarm/+/telemetry", self._on_telemetry)
        mqtt_client.subscribe("cfarm/+/status",    self._on_status)
        mqtt_client.subscribe("cfarm/+/lwt",       self._on_lwt)

    def _on_telemetry(self, topic: str, payload) -> None:
        """Handle telemetry from ESP32 (payload is already-parsed dict)."""
        if isinstance(payload, (bytes, bytearray)):
            try:
                payload = json.loads(payload.decode('utf-8'))
            except Exception as e:
                logger.warning(f"Brooder telemetry JSON decode error on {topic}: {e}")
                return
        if not isinstance(payload, dict):
            return

        device_code = extract_device_code(topic)
        if not device_code:
            return

        # Auto-register unknown nodes (zero-config onboarding).
        # Mirror to brooder_nodes (DB) so the UI candidate list and the
        # POST /zones/{id}/members endpoint see the new ESP32 without a
        # manual admin insert. Must schedule on the main asyncio loop —
        # this callback runs on paho-mqtt's IO thread (no running loop).
        # See mqtt_client.py set_main_loop / schedule_coroutine.
        if device_code not in self.nodes:
            logger.info(f"Brooder: auto-registering new node {device_code}")
            self.nodes[device_code] = BrooderNode(device_code=device_code)
            mqtt_client.schedule_coroutine(self.register_node(device_code))

        node = self.nodes[device_code]
        # Field-name compat: legacy firmware (single SHT40, e.g. esp32_brooder.ino)
        # sends `temp` / `hum` / `temp_pid`. Newer payloads (dual-sensor or
        # richer firmware) send `temp1` / `temp2` / `temp_min` / `hum_avg`.
        # Accept either so PID never silently stops because of a rename.
        temp1     = payload.get('temp1')
        temp2     = payload.get('temp2')
        temp_min  = payload.get('temp_min')
        hum_avg   = payload.get('hum_avg')
        if temp1 is None:
            temp1 = payload.get('temp')         # legacy single-sensor alias
        if temp2 is None:
            temp2 = temp1                       # single-sensor: temp1 == temp2
        if temp_min is None:
            # Prefer firmware's own temp_pid (post-filter) when present,
            # else min(temp1, temp2). temp_min is the PID input on the
            # server side and must be a single representative value.
            tpid = payload.get('temp_pid')
            if tpid is not None:
                temp_min = float(tpid)
            elif temp1 is not None and temp2 is not None:
                temp_min = min(float(temp1), float(temp2))
            elif temp1 is not None:
                temp_min = float(temp1)
        if hum_avg is None:
            hum_avg = payload.get('hum')        # legacy single-sensor alias
        node.last_temp1    = temp1
        node.last_temp2    = temp2
        node.last_temp_min = temp_min
        node.last_hum_avg  = hum_avg
        # Zone (reference sensor) contribution reported by ESP for diagnostics.
        # Firmware populates these when it has a fresh zone_temp payload.
        zt = payload.get('zone_temp')
        if zt is not None and zt != -999.0:
            node.last_zone_temp = float(zt)
        else:
            node.last_zone_temp = None
        # ESP also reports which tier is feeding PID + the cached delta
        node.pid_source    = payload.get('pid_source')
        # (fallback_delta_c is server-published; ESP just echoes it back)
        node.last_telemetry_at = datetime.now(timezone.utc)
        node.mode          = payload.get('mode', node.mode)

        # v1.4.6: surface firmware-reported sensor health + reset reason on
        # the brooder node so the dashboard can show "this device rebooted
        # abnormally" / "sensor is in degraded state" without a separate
        # DB query. We set last_error to a short human-readable string when
        # the device reports something abnormal — the existing to_dict()
        # already exposes last_error in the API response.
        sensor_state = payload.get('sensor_state')
        reset_reason = payload.get('reset_reason')
        # _classify_node_error is defined as a @staticmethod on BrooderNode,
        # not on BrooderController. The previous call site used
        # `self._classify_node_error(...)` which raised
        # AttributeError("'BrooderController' object has no attribute
        # '_classify_node_error'") on every telemetry message from a brooder
        # device — the exception was swallowed by the MQTT dispatcher and
        # the telemetry path silently no-op'd. Call it on BrooderNode
        # directly.
        node.last_error = BrooderNode._classify_node_error(
            node.last_error, sensor_state, reset_reason,
        )

        # Run PID if enabled and we have temperature
        # v1.4.2 (server bug 1): gate — if HeaterController is managing
        # this device (per-device Heater rows registered), skip the
        # legacy BrooderController PID path entirely. Without this gate,
        # both controllers compute independent PIDs for the SAME physical
        # heater channels (BrooderNode.compute_power uses its own
        # last_power_sent; Heater.compute_power uses its own
        # last_power_pct) → they publish conflicting power values within
        # the same telemetry cycle. The MQTT broker delivers whichever
        # was published last, so the user's reported "100% rồi tắt luôn"
        # oscillation is partly this race. Node state updates above still
        # run so ZoneController.member_nodes stays populated for Tier-2
        # fallback and dashboards keep showing live temperature.
        # v2.0.0 firmware: telemetry payload has no temp_min (pure actuator).
        # Allow tick when EITHER firmware local temp OR server-side zone_temp
        # is available — _tick_pid's Tier-1 (sensor_latest) path doesn't need
        # either, this gate is purely a "do we have any temperature signal"
        # check to avoid spinning the PID with no input.
        if (node.enabled
                and (node.last_temp_min is not None
                     or node.last_zone_temp is not None)
                and device_code not in heater_controller.heaters_by_device):
            # NOTE: must schedule on main asyncio loop, not via
            # asyncio.create_task — this handler is invoked from paho-mqtt's
            # IO thread which has no running event loop. See mqtt_client.py
            # set_main_loop / schedule_coroutine.
            mqtt_client.schedule_coroutine(self._tick_pid(node))

    def _on_status(self, topic: str, payload) -> None:
        if isinstance(payload, (bytes, bytearray)):
            try:
                payload = json.loads(payload.decode('utf-8'))
            except Exception:
                return
        if not isinstance(payload, dict):
            return
        device_code = extract_device_code(topic)
        if device_code and device_code in self.nodes:
            new_mode = payload.get('status', self.nodes[device_code].mode)
            self.nodes[device_code].mode = new_mode

    def _on_lwt(self, topic: str, payload) -> None:
        device_code = extract_device_code(topic)
        if device_code and device_code in self.nodes:
            self.nodes[device_code].mode = 'offline'
            logger.warning(f"Brooder {device_code}: LWT received → offline")

    # ─── PID tick + telemetry persistence ──────────────────

    async def _tick_pid(self, node: BrooderNode) -> None:
        """Compute new power, publish MQTT cmd, persist telemetry.

        Fix #5: PID input is NOT the heater-zone SHT40 reading — that's biased
        +1.5 to +3.0°C relative to the chick zone. We use the same Tier-1/Tier-2
        logic as the firmware:
          Tier 1: last_zone_temp alone (server-computed weighted avg of reference
                  sensors; firmware uses it directly without blending with local)
          Tier 2: last_temp_min − fallback_delta_c  (admin-tuned heater/zone bias)
        Plus: skip the tick when the input hasn't changed since the last PID
        update — otherwise we'd call compute_power() 4× per zone_temp update
        (telemetry cadence 5s, zone_temp cadence 20s) and the integral would
        accumulate 4× the stale error per real measurement.
        """
        try:
            # v1.5.4: skip when firmware signaled heater_disabled via cmd_ack.
            # Cleared in _publish_zone_temps when zone sensors recover.
            # (We do NOT gate on zone_sensors_count — same reasoning as in
            # _publish_keepalive_power above.)
            if node.power_publish_inhibited:
                return

            now = datetime.now(timezone.utc)
            # Tier 1: zone reference sensors alone (no 50/50 blend) when fresh
            zone_age_s = None
            if node.last_zone_temp is not None and node.last_zone_temp_at is not None:
                zone_age_s = (now - node.last_zone_temp_at).total_seconds()
            zone_fresh = (zone_age_s is not None
                          and zone_age_s <= ZONE_TEMP_STALE_S)

            if zone_fresh and node.last_zone_temp is not None:
                # v1.3.0: low-pass filter the zone input. zone_temp arrives in
                # 20s steps (large discrete jumps when sensor readings change),
                # and Kd=25 multiplied by a 20s step would cause D-term spikes.
                # α=0.3 with 5s tick → τ≈2.5s, smooths step into a gradual ramp.
                raw_zone = node.last_zone_temp
                if not node.zone_lpf_init:
                    node.zone_lpf = raw_zone
                    node.zone_lpf_init = True
                else:
                    node.zone_lpf = 0.3 * raw_zone + 0.7 * node.zone_lpf
                temp = node.zone_lpf
                pid_source = "zone"
            else:
                # Tier 2: estimate chick-zone by subtracting the admin-tuned
                # heater/zone bias from the local SHT40 reading.
                # (delta>0 → heater is hotter than zone; we want zone estimate.)
                if node.last_temp_min is None:
                    return
                # v1.4.1: sensor glitch filter. SHT40 I2C disconnect returns
                # 0°C or stale low values; running PID on that = huge positive
                # error = heater to 100% → bimetal trip at 38°C. Reject
                # implausible readings (<5°C or >50°C) instead of feeding the
                # PID. ESP32 firmware has the same SHT40 failsafe → heater=0
                # at the device level; this is the server-side mirror.
                if node.last_temp_min < 5.0 or node.last_temp_min > 50.0:
                    logger.warning(
                        f"Brooder {node.device_code}: rejecting implausible "
                        f"SHT40 reading {node.last_temp_min:.1f}°C (Tier-2 skipped)"
                    )
                    return
                temp = node.last_temp_min - node.fallback_delta_c
                pid_source = "local+delta"
                # Reset LPF state on tier transition — Tier-1 and Tier-2 use
                # different inputs, so accumulated LPF state is meaningless.
                node.zone_lpf_init = False

            # Skip when input hasn't changed AND recent enough — avoids integral
            # windup on repeated telemetry that carries the same zone_temp.
            # Window is PID_HEARTBEAT_S (4s) — just under firmware FAILSAFE_TIMEOUT
            # (5s) so the power topic still acts as a server-alive heartbeat even
            # when temp is dead-stable. Without this, ESP32 enters failsafe every
            # 20s (the old ZONE_TEMP_PUBLISH_S window).
            if (node.last_pid_input == temp
                    and node.last_pid_input_at is not None
                    and (now - node.last_pid_input_at).total_seconds() < PID_HEARTBEAT_S):
                return

            power_pct = node.compute_power(temp)
            node.last_pid_input = temp
            node.last_pid_input_at = now
            node.pid_source = pid_source
            sp = node.pid.setpoint

            topic = f"cfarm/brooder-{node.device_code}/power"
            payload = {
                "power":    power_pct,
                "setpoint": round(sp, 2),
                "ts":       datetime.now(timezone.utc).isoformat(),
            }
            # Phase 1 (2026-09-27): attach cmd_id for round-trip ack.
            payload["cmd_id"] = cmd_ack_tracker.register_send(
                device_code=node.device_code, channel=1,
                zone_id=None, heater_id=None,
                power_pct=power_pct,
                setpoint_c=sp,
                pid_input_c=node.last_temp_min,
                source='pid',
            )
            ok = mqtt_client.publish(topic, payload, qos=1)
            node.last_power_sent = power_pct

            # Audit trail — only record when power % actually changes. PID
            # ticks at 4-6s cadence; without this guard the audit table
            # would balloon to 36k rows/day/heater of duplicate zero-deltas.
            if power_pct != node.last_power_sent_recorded:
                node.last_power_sent_recorded = power_pct
                await _record_power_change(
                    heater_id=None,                  # single-ESP path: no Heater row
                    device_code=node.device_code,
                    channel=1,
                    power_pct=power_pct,
                    setpoint_c=sp,
                    pid_input_c=node.last_temp_min,
                    source='pid',
                )

            # Persist to sensor_data hypertable — two streams for the same tick:
            #   1. brooder_temp  → °C   (PID input, drives chart)
            #   2. brooder_power → %    (actuator output, drives correlation chart)
            # Both share the same metadata blob so a future JOIN can recover
            # the full (temp1, temp2, setpoint, mode) tuple per sample.
            metadata = json.dumps({
                "hum_avg":   node.last_hum_avg,
                "temp1":     node.last_temp1,
                "temp2":     node.last_temp2,
                "setpoint":  sp,
                "mode":      node.mode,
                "day_age":   node.current_day_age(),
            })
            try:
                # Look up device_id once for the per-tick writes
                device_id = await db.fetchval(
                    "SELECT id FROM devices WHERE device_code = $1",
                    node.device_code,
                )
                if device_id is None:
                    raise RuntimeError(f"device not found: {node.device_code}")
                async with db.transaction() as conn:
                    # Temperature row. sensor_data columns actually present:
                    #   time, device_id, sensor_type (varchar), value,
                    #   unit, barn_id, cycle_id, brooder_day_age, ...
                    # The older INSERT in this function used
                    # `sensor_type_id` + `recorded_at` + `metadata` which
                    # were removed during migration 021 (sensor_type → varchar,
                    # recorded_at → time, metadata dropped).
                    await conn.execute(
                        """
                        INSERT INTO sensor_data
                            (time, device_id, sensor_type, value, unit)
                        VALUES (NOW(), $1, $2, $3, NULL)
                        """,
                        device_id, SENSOR_TYPE_CODE, temp,
                    )
                    # Power row (same tick)
                    await conn.execute(
                        """
                        INSERT INTO sensor_data
                            (time, device_id, sensor_type, value, unit)
                        VALUES (NOW(), $1, $2, $3, '%')
                        """,
                        device_id, SENSOR_TYPE_POWER_CODE, float(power_pct),
                    )
                    # Snapshot for the dashboard polling endpoint
                    # (`/api/brooder/zones/{id}/heaters/power`). Single-ESP
                    # brooder controller writes ONE heater row per tick —
                    # zone controller writes N per zone.
                    await conn.execute(
                        """
                        INSERT INTO brooder_heater_latest_power
                            (heater_id, last_power_pct, last_setpoint,
                             last_published_at, source)
                        VALUES (
                            (SELECT id FROM brooder_heaters
                             WHERE device_code = $1 AND channel = 1),
                            $2, $3, NOW(), 'server')
                        ON CONFLICT (heater_id) DO UPDATE SET
                            last_power_pct    = EXCLUDED.last_power_pct,
                            last_setpoint     = EXCLUDED.last_setpoint,
                            last_published_at = EXCLUDED.last_published_at,
                            source            = EXCLUDED.source
                        """,
                        node.device_code, int(power_pct), float(sp),
                    )
            except Exception as e:
                # Telemetry persistence is best-effort; don't break control loop
                logger.warning(f"Brooder {node.device_code}: persist skipped: {e}")

            if not ok:
                logger.debug(f"Brooder {node.device_code}: MQTT publish queued/offline")

        except Exception as e:
            logger.error(f"Brooder {node.device_code} PID tick error: {e}")
            node.last_error = str(e)

    # ─── periodic tasks ────────────────────────────────────

    async def _periodic_loop(self) -> None:
        """Run every 60s: reload config, publish setpoint changes, mark stale."""
        while self._running:
            try:
                await asyncio.sleep(60)
                await self._reload_config()
                # Profile cache (Phase 1+2): sweep expired test assignments
                # BEFORE refreshing the cache so the sweeper's cleared rows
                # are visible to the resolver. Both run before publish so
                # the next setpoint payload reflects the fresh profile.
                await self._sweep_test_assignments()
                await self._refresh_profile_caches()
                await self._publish_setpoint_changes()
                await self._mark_stale_nodes()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Brooder periodic loop error: {e}", exc_info=True)

    async def _reload_config(self) -> None:
        """Pick up DB changes (manual override, cycle reassignment, new node)."""
        try:
            rows = await db.fetch("""
                SELECT device_code, cycle_id, manual_setpoint, fallback_delta_c, enabled
                FROM brooder_nodes
            """)
        except Exception as e:
            logger.error(f"Brooder: reload config failed: {e}")
            return

        for r in rows:
            code = r['device_code']
            if code not in self.nodes:
                # New node — load with cycle lookup
                brooding_start = None
                if r['cycle_id']:
                    cycle = await db.fetchrow(
                        "SELECT start_date FROM cycles WHERE id = $1", r['cycle_id']
                    )
                    if cycle and cycle['start_date']:
                        brooding_start = cycle['start_date']
                self.nodes[code] = BrooderNode(
                    device_code=code,
                    cycle_id=r['cycle_id'],
                    brooding_start_date=brooding_start,
                    manual_setpoint=r['manual_setpoint'],
                    fallback_delta_c=float(r['fallback_delta_c'] or 0.0),
                    enabled=r['enabled'],
                )
                logger.info(f"Brooder: picked up new node {code}")
            else:
                node = self.nodes[code]
                if node.manual_setpoint != r['manual_setpoint']:
                    logger.info(f"Brooder {code}: manual_setpoint "
                                f"{node.manual_setpoint} → {r['manual_setpoint']}")
                    node.manual_setpoint = r['manual_setpoint']
                    node.update_pid_setpoint()
                new_delta = float(r['fallback_delta_c'] or 0.0)
                if abs(node.fallback_delta_c - new_delta) > 0.01:
                    logger.info(f"Brooder {code}: fallback_delta_c "
                                f"{node.fallback_delta_c} → {new_delta}")
                    node.fallback_delta_c = new_delta
                if node.cycle_id != r['cycle_id']:
                    node.cycle_id = r['cycle_id']
                    if r['cycle_id']:
                        cycle = await db.fetchrow(
                            "SELECT start_date FROM cycles WHERE id = $1",
                            r['cycle_id'],
                        )
                        node.brooding_start_date = (
                            cycle['start_date'] if cycle and cycle['start_date']
                            else None
                        )
                    else:
                        node.brooding_start_date = None
                    # Profile cache depends on cycle — flip dirty so the next
                    # periodic tick re-resolves.
                    self._profile_cache_dirty = True
                    node.update_pid_setpoint()
                node.enabled = r['enabled']

    async def _publish_setpoint_changes(self) -> None:
        """Publish setpoint when day-age crosses a band boundary (1× per day)."""
        for code, node in self.nodes.items():
            if not node.enabled:
                continue
            new_sp = node.current_setpoint()
            if (node.last_setpoint_sent is None
                    or abs(new_sp - node.last_setpoint_sent) > 0.05):
                topic = f"cfarm/brooder-{code}/setpoint"
                payload = build_setpoint_payload(
                    new_sp,
                    manual_override=node.manual_setpoint is not None,
                    fallback_delta_c=node.fallback_delta_c,
                )
                # Phase 1+2: append profile_code (firmware ignores unknown
                # keys; this is an extension for the dashboard / audit log).
                if node.profile_cache is not None:
                    payload["profile_code"] = node.profile_cache.profile_code
                mqtt_client.publish(topic, payload, qos=1, retain=True)
                node.last_setpoint_sent = new_sp
                node.last_setpoint_sent_at = datetime.now(timezone.utc)
                logger.info(f"Brooder {code}: published setpoint {new_sp:.1f}°C "
                            f"(day_age={node.current_day_age()}, "
                            f"fallback_delta={node.fallback_delta_c:+.1f}°C, "
                            f"profile={node.profile_cache.profile_code if node.profile_cache else 'legacy'})")

    async def _mark_stale_nodes(self) -> None:
        now = datetime.now(timezone.utc)
        for code, node in self.nodes.items():
            if node.last_telemetry_at is None:
                continue
            age = (now - node.last_telemetry_at).total_seconds()
            if age > TELEMETRY_STALE_S and node.mode not in ('offline', 'stale'):
                old_mode = node.mode
                node.mode = 'stale'
                logger.warning(f"Brooder {code}: stale telemetry "
                               f"({age:.0f}s > {TELEMETRY_STALE_S}s)")
                # Audit — record the stale transition at current power.
                await _record_mode_change(
                    node, old_mode, 'stale',
                    note=f"telemetry stale {age:.0f}s",
                )

    # ─── profile cache (Phase 1+2) ────────────────────────────
    #
    # Profile state is computed once per periodic tick per node, NOT in the
    # hot path of _tick_pid. The PID tick reads node.profile_cache (a simple
    # attribute access). A flag + per-node date/night-bool gate means we
    # only re-query DB when the day rolled over, the night/day window
    # flipped, or _profile_cache_dirty was set by an external mutation
    # (profile CRUD, test apply/clear, cycle_id change).

    def invalidate_profile_cache(self) -> None:
        """Flip the dirty flag so the next periodic tick re-resolves
        every node's profile cache. Called by routes/brooder_profiles.py
        after mutations and by _reload_config when cycle_id changes.
        """
        self._profile_cache_dirty = True

    async def _resolve_profile_setpoint_async(self, node: BrooderNode) -> None:
        """One-shot DB lookup → fills node.profile_cache (or leaves None).

        Honors:
          - cycle.status = 'active'
          - today ∈ [cycle.start_date, cycle.end_date]
          - profile.is_active = TRUE
          - unexpired test assignment override (takes precedence over
            cycle.brooder_profile_id when present)
          - feature flag `brooder.profiles_enabled` in cameras.yaml
            (when false, leaves cache as None — legacy fallback always wins)

        Safe to call concurrently; sets/reads on node.profile_cache are
        non-atomic but only this method writes, and _refresh_profile_caches
        is single-threaded per tick.
        """
        # Feature flag: skip if disabled in config
        try:
            from src.services.storage.config_service import config_service
            cfg = config_service.load_config() or {}
            if not (cfg.get("brooder", {}) or {}).get("profiles_enabled", True):
                node.profile_cache = None
                return
        except Exception:
            # If config can't be read, default ON (fail-open)
            pass

        if node.cycle_id is None:
            node.profile_cache = None
            return

        today = date.today()
        try:
            from src.utils.timezone import now_hcm
            night_now = (now_hcm().hour >= 18) or (now_hcm().hour < 6)
        except Exception:
            night_now = False

        try:
            row = await db.fetchrow(
                """
                SELECT cp.id           AS cycle_id,
                       cp.status       AS cycle_status,
                       cp.start_date   AS cycle_start,
                       cp.expected_end_date AS cycle_end,
                       cp.brooder_profile_id AS cycle_pid,
                       p.code          AS cycle_pcode,
                       p.is_active     AS cycle_pactive,
                       tst.profile_id  AS test_pid,
                       tst.expires_at  AS test_expires_at
                FROM cycles cp
                LEFT JOIN brooder_profiles p
                       ON p.id = cp.brooder_profile_id
                LEFT JOIN brooder_profile_test_assignments tst
                       ON tst.cycle_id = cp.id
                      AND tst.cleared_at IS NULL
                WHERE cp.id = $1
                """,
                node.cycle_id,
            )
        except Exception as e:
            logger.debug(f"Brooder {node.device_code}: profile resolve query failed: {e}")
            node.profile_cache = None
            return

        if not row or not row["cycle_start"]:
            node.profile_cache = None
            return

        # Test assignment overrides permanent profile when active + unexpired
        eff_pid = None
        eff_pcode = None
        if (row["test_pid"]
                and row["test_expires_at"]
                and row["test_expires_at"] > datetime.now(timezone.utc)):
            eff_pid = row["test_pid"]
            # Need to look up the test profile's code
            try:
                tp = await db.fetchrow(
                    "SELECT code, is_active FROM brooder_profiles WHERE id = $1",
                    row["test_pid"],
                )
                if tp and tp["is_active"]:
                    eff_pcode = tp["code"]
                else:
                    eff_pid = None  # test profile inactive — fall through
            except Exception as e:
                logger.debug(f"Brooder {node.device_code}: test profile lookup failed: {e}")
                eff_pid = None
        if eff_pid is None:
            eff_pid = row["cycle_pid"]
            eff_pcode = row["cycle_pcode"]
            if eff_pcode is None or not row["cycle_pactive"]:
                node.profile_cache = None
                return

        # Cycle must be active
        if row["cycle_status"] != "active":
            node.profile_cache = None
            return

        # Today must be inside [start, end]
        end_date = row["cycle_end"] or date.max
        if not (row["cycle_start"] <= today <= end_date):
            node.profile_cache = None
            return

        day_age = (today - row["cycle_start"]).days + 1
        try:
            stage = await db.fetchrow(
                """
                SELECT id, setpoint_target, heater_zone_limit,
                       night_boost_offset, humidity_min_pct, humidity_max_pct
                FROM brooder_profile_schedules
                WHERE profile_id = $1
                  AND day_range_start <= $2
                  AND day_range_end   >= $2
                LIMIT 1
                """,
                eff_pid, day_age,
            )
        except Exception as e:
            logger.debug(f"Brooder {node.device_code}: stage resolve query failed: {e}")
            node.profile_cache = None
            return

        if not stage:
            node.profile_cache = None
            return

        node.profile_cache = CachedProfile(
            profile_code=eff_pcode or "(unknown)",
            stage_id=int(stage["id"]),
            setpoint_target=float(stage["setpoint_target"]),
            heater_limit=float(stage["heater_zone_limit"]),
            night_boost=float(stage["night_boost_offset"] or 0.0),
            humidity_range=(stage["humidity_min_pct"], stage["humidity_max_pct"]),
        )
        node.profile_cache_cycle_date = today
        node.profile_cache_night_flag = night_now

    async def _refresh_profile_caches(self) -> None:
        """Walk every node; resolve only the stale ones. Cheap when nothing
        changed: a single DATE / bool compare per node."""
        try:
            from src.utils.timezone import now_hcm
            today = date.today()
            night_now = (now_hcm().hour >= 18) or (now_hcm().hour < 6)
        except Exception:
            today = date.today()
            night_now = False

        for node in self.nodes.values():
            if not self._profile_cache_dirty \
                    and node.profile_cache_cycle_date == today \
                    and node.profile_cache_night_flag == night_now \
                    and node.profile_cache is not None:
                continue
            try:
                await self._resolve_profile_setpoint_async(node)
            except Exception as e:
                logger.warning(f"Brooder {node.device_code}: profile refresh failed: {e}")
        self._profile_cache_dirty = False

    async def _sweep_test_assignments(self) -> None:
        """Auto-clear test assignments whose expires_at ≤ NOW(). Called once
        per periodic tick (before _refresh_profile_caches so the sweeper's
        rows are visible to the resolver)."""
        try:
            rows = await db.fetch(
                """
                UPDATE brooder_profile_test_assignments
                SET cleared_at = NOW(), cleared_reason = 'auto_expired'
                WHERE cleared_at IS NULL AND expires_at <= NOW()
                RETURNING id, cycle_id, profile_id
                """
            )
        except Exception as e:
            logger.debug(f"Brooder test sweeper query failed: {e}")
            return
        if rows:
            self._profile_cache_dirty = True
            logger.info(
                f"Brooder test sweeper: auto-expired {len(rows)} assignment(s)"
            )

    async def apply_test_profile(self, cycle_id: int, profile_id: int,
                                 hours: int, note: Optional[str] = None) -> dict:
        """Public entrypoint used by routes/brooder_profiles.apply_test.
        Marks any existing active test on the cycle as 'replaced', inserts
        a fresh one, and flips the dirty flag.

        Returns the new row as a dict. Raises ValueError on bad inputs
        (cycle or profile missing) — caller maps to HTTPException.
        """
        cyc = await db.fetchrow("SELECT id FROM cycles WHERE id = $1", cycle_id)
        if not cyc:
            raise ValueError(f"Cycle {cycle_id} not found")
        prof = await db.fetchrow(
            "SELECT id, code FROM brooder_profiles WHERE id = $1 AND is_active = TRUE",
            profile_id,
        )
        if not prof:
            raise ValueError(f"Profile {profile_id} not found or inactive")
        expires_at = datetime.now(timezone.utc) + timedelta(hours=hours)
        async with db.transaction() as tx:
            await tx.execute(
                """
                UPDATE brooder_profile_test_assignments
                SET cleared_at = NOW(), cleared_reason = 'replaced'
                WHERE cycle_id = $1 AND cleared_at IS NULL
                """,
                cycle_id,
            )
            row = await tx.fetchrow(
                """
                INSERT INTO brooder_profile_test_assignments
                    (cycle_id, profile_id, expires_at, note)
                VALUES ($1, $2, $3, $4)
                RETURNING *
                """,
                cycle_id, profile_id, expires_at, note,
            )
        self._profile_cache_dirty = True
        out = dict(row)
        out["profile_code"] = prof["code"]
        return out

    async def clear_test_profile(self, cycle_id: int) -> bool:
        """Manual clear. Returns True if any row was cleared."""
        row = await db.fetchrow(
            """
            UPDATE brooder_profile_test_assignments
            SET cleared_at = NOW(), cleared_reason = 'manual_clear'
            WHERE cycle_id = $1 AND cleared_at IS NULL
            RETURNING id
            """,
            cycle_id,
        )
        if row:
            self._profile_cache_dirty = True
            return True
        return False

    # ─── public API (for routes / dashboard) ───────────────

    async def set_manual_setpoint(self, device_code: str,
                                  setpoint: Optional[float]) -> dict:
        """Dashboard override. None = clear manual override (back to auto)."""
        if device_code not in self.nodes:
            # Ensure node exists in DB before override
            row = await db.fetchrow(
                "SELECT 1 FROM brooder_nodes WHERE device_code = $1", device_code
            )
            if not row:
                raise ValueError(f"Unknown brooder node: {device_code}")
            await self._load_nodes()

        node = self.nodes[device_code]
        node.manual_setpoint = setpoint
        node.update_pid_setpoint()

        # Persist
        await db.execute(
            "UPDATE brooder_nodes SET manual_setpoint = $1, "
            "updated_at = NOW() WHERE device_code = $2",
            setpoint, device_code,
        )

        # Publish immediately (retain so ESP32 gets it after restart)
        topic = f"cfarm/brooder-{device_code}/setpoint"
        payload = build_setpoint_payload(
            node.pid.setpoint,
            manual_override=setpoint is not None,
            fallback_delta_c=node.fallback_delta_c,
        )
        if node.profile_cache is not None:
            payload["profile_code"] = node.profile_cache.profile_code
        mqtt_client.publish(topic, payload, qos=1, retain=True)
        node.last_setpoint_sent = node.pid.setpoint
        node.last_setpoint_sent_at = datetime.now(timezone.utc)

        # Audit trail — manual setpoint change is an explicit operator
        # action. Record at the current power so the chart can show
        # "setpoint → power" correlation. Reset the dedup gate so the
        # next PID tick (which will recompute power against the new
        # setpoint) also gets recorded.
        node.last_power_sent_recorded = None
        await _record_power_change(
            device_code=device_code, channel=1,
            power_pct=node.last_power_sent or 0,
            setpoint_c=setpoint,
            pid_input_c=node.last_temp_min,
            source='setpoint_change',
            note=f"manual override → {setpoint if setpoint is not None else 'auto'}",
        )

        logger.info(f"Brooder {device_code}: manual override → "
                    f"{setpoint if setpoint is not None else 'auto'} "
                    f"(effective {node.pid.setpoint:.2f}°C)")
        return node.to_dict()

    async def register_node(self, device_code: str,
                            cycle_id: Optional[int] = None,
                            manual_setpoint: Optional[float] = None) -> dict:
        """Register or update a brooder node in DB and in-memory."""
        await db.execute(
            """
            INSERT INTO brooder_nodes (device_code, cycle_id, manual_setpoint, enabled)
            VALUES ($1, $2, $3, TRUE)
            ON CONFLICT (device_code) DO UPDATE
              SET cycle_id = EXCLUDED.cycle_id,
                  manual_setpoint = EXCLUDED.manual_setpoint,
                  enabled = TRUE,
                  updated_at = NOW()
            """,
            device_code, cycle_id, manual_setpoint,
        )
        await self._load_nodes()
        return self.nodes[device_code].to_dict()

    async def unregister_node(self, device_code: str) -> None:
        await db.execute(
            "UPDATE brooder_nodes SET enabled = FALSE, "
            "updated_at = NOW() WHERE device_code = $1",
            device_code,
        )
        if device_code in self.nodes:
            self.nodes[device_code].enabled = False

    def get_status(self, device_code: Optional[str] = None):
        if device_code:
            node = self.nodes.get(device_code)
            return node.to_dict() if node else None
        return [n.to_dict() for n in self.nodes.values()]


# ============================================================
# Module-level singleton
# ============================================================

brooder_controller = BrooderController()


# ============================================================
# ZONE MODEL (Phase B — Brooder Zone Refactor)
# ============================================================
#
# A Zone is a thermal control unit: 1 PID + N heaters (across N ESP32
# nodes, each ESP32 contributes 1-2 heaters via its 2 DAC channels)
# + M reference sensors. The zone is the new unit of control — ESP32
# brooder_nodes are now just dumb actuators (member devices) inside
# a zone, and they receive a per-channel power command from the server.
#
# Phase B runs ZoneController PARALLEL with BrooderController — if the
# zone path breaks, legacy per-zone still keeps the farm warm.
# ============================================================


@dataclass
class Heater:
    """1 ESP32 + 1 channel + max wattage + INDEPENDENT PID. Heater-first refactor
    2026-09-21: each heater runs its own PID with its own setpoint. Zone is just
    a logical grouping for UI/management — no more shared PID, no more
    max-power weighting.
    """
    id: int
    zone_id: int
    device_code: str
    channel: int                    # 1 hoặc 2 (matches DAC1 / DAC2)
    label: Optional[str]
    max_power_w: float
    enabled: bool
    manual_setpoint: Optional[float] = None      # NEW: per-heater override
    fallback_delta_c: float = 0.0                # NEW: per-heater Tier-2 bias
    pid: Optional[PID] = field(default=None, init=False)  # NEW: own PID
    last_power_pct: int = 0         # cached from last MQTT publish
    last_power_pct_recorded: Optional[int] = None  # last value written to brooder_power_history
    last_heartbeat_at: Optional[datetime] = None  # last pid_heartbeat audit write (2026-09-28)
    last_published_at: Optional[datetime] = None
    last_pid_input: Optional[float] = None       # NEW: Tier-1 cache (skip-gate)
    last_pid_input_at: Optional[datetime] = None # NEW: skip-gate timestamp
    last_pid_input_lpf: Optional[float] = None  # NEW: Tier-1 low-pass filter (α=0.3)
    last_pid_input_lpf_init: bool = False       # NEW: LPF init flag
    # v1.5.4: set when firmware rejects /power with msg="heater_disabled".
    # Skips per-heater PID publish until zone sensors recover for the zone.
    power_publish_inhibited: bool = False
    # v1.5.5 (operator feedback boost→PID ramp-down): track previous-tick
    # boost/standby override state. When boost (or standby) just ended, the
    # next tick MUST snap last_power_pct to the PID-computed target instead
    # of slewing slowly down from boost_pct — operator: "PID chỉ biết tăng
    # mà không biết giảm" because the slew from 80% → 5% took ~16 ticks.
    # Set by _force_boost_publish / _force_standby_publish on activation,
    # updated each tick by _tick_device_heaters. Volatile (not persisted,
    # not part of _load_heaters reload).
    _was_boosting: bool = field(default=False, init=False)
    _was_standby: bool = field(default=False, init=False)
    # 2026-09-29: PLUS TIME mode (operator-toggleable "super smooth PID").
    # Lazy-created on first PLUS TIME tick for this heater. Independent
    # from `pid` (positional) so the two algorithms don't share state —
    # switching between modes resets cleanly without stale-error carry-over.
    # Volatile — not persisted in _load_heaters reload.
    plus_time_pid: Optional["IncrementalInverterController"] = field(default=None, init=False)
    # Track previous-tick PLUS TIME state — when PLUS TIME just ended, the
    # next tick MUST snap last_power_pct to the positional PID raw target
    # instead of slewing from plus_time_pid's last value. Mirrors the
    # _was_boosting/_was_standby pattern.
    _was_plus_time: bool = field(default=False, init=False)
    # 2026-10-01: MANIFEST mode (feedforward around the balanced-power
    # anchor). Separate from plus_time_pid so the two algorithms share no
    # state — enabling and disabling MANIFEST never disturbs the PLUS TIME
    # controller that resumes underneath it.
    manifest_pid: Optional["ManifestController"] = field(default=None, init=False)
    _was_manifest: bool = field(default=False, init=False)

    # Profile cache (Phase 1+2): mirrored from zone (or first member cycle).
    # Per-heater profile override is a future enhancement — for now each
    # heater inherits its zone's profile so 2 heaters in the same zone get
    # the same setpoint unless one has manual_setpoint set.
    profile_cache: Optional["CachedProfile"] = None
    profile_cache_cycle_date: Optional[date] = None
    profile_cache_night_flag: Optional[bool] = None

    # Populated by HeaterController._refresh_heater_caches from zone member_nodes.
    # Used as last-resort fallback in current_setpoint() when neither
    # manual_setpoint nor profile_cache is set. Default empty list — first
    # refresh fills it.
    _zone_member_nodes: List["BrooderNode"] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self):
        # Mirrors BrooderNode.__post_init__: own PID with Kp/Ki/Kd that
        # match firmware local-PID so server and failsafe behave identically.
        # 2026-09-29: re-introduce sample_time=PID_SAMPLE_TIME_S=2.0 to match
        # the new telemetry cadence (firmware esp32_brooder.ino dropped 5s -> 2s).
        # Slew 25%/s + min_step=23/max_step=70 for decisive PID response
        # (operator feedback: 2-5%/tick crawl caused large thermal oscillation
        # in hot weather).
        self.pid = PID(
            Kp=PID_KP, Ki=PID_KI, Kd=PID_KD,
            setpoint=self.current_setpoint(),
            output_limits=PID_OUTPUT_LIMITS,
            sample_time=PID_SAMPLE_TIME_S,
            slew_rate_per_sec=PID_SLEW_RATE_PER_SEC,
            min_step_pct=PID_MIN_STEP_PCT,
            max_step_pct=PID_MAX_STEP_PCT,
        )
        self.pid.auto_mode = True

    # ─── setpoint resolution (mirrors Zone.current_setpoint cascade) ───

    def current_setpoint(self) -> float:
        if self.manual_setpoint is not None:
            return self.manual_setpoint
        # Profile cache (mirrored from zone or first member cycle)
        if self.profile_cache is not None:
            sp = self.profile_cache.setpoint_target
            if self.profile_cache_night_flag:
                sp += self.profile_cache.night_boost
            return min(sp, MAX_SAFE_TEMPERATURE)
        # Legacy day-age fallback — look up any zone member's brooding_start_date
        # (set by HeaterController._refresh_heater_caches from zone member_nodes).
        # Populated by HeaterController._refresh_heater_caches; falls back to
        # DEFAULT_SETPOINT_C when no member has a cycle.
        for n in self._zone_member_nodes:
            if n.brooding_start_date is not None:
                days = (date.today() - n.brooding_start_date).days + 1
                return calc_setpoint_for_day_age(days)
        return DEFAULT_SETPOINT_C

    def update_pid_setpoint(self) -> None:
        sp = self.current_setpoint()
        if abs(self.pid.setpoint - sp) > 0.01:
            self.pid.setpoint = sp
            logger.info(f"Heater {self.id} ({self.device_code}/ch{self.channel}): setpoint → {sp:.2f}°C")

    # v1.5.4: Mirror of BrooderNode.reset_pid_bumpless — used by
    # CmdAckTracker._handle_firmware_heater_disabled when firmware rejects
    # /power (so the PID integral doesn't wind up against an absent actuator).
    def reset_pid_bumpless(self, last_output_pct: Optional[int] = None) -> None:
        if last_output_pct is not None and self.pid is not None:
            self.pid.set_auto_mode(True, last_output_pct)
        elif self.pid is not None:
            self.pid.reset()

    # ─── PID compute (v1.5.7 inverter-style) ──────────────────────

    def compute_power(self, current_temp: float, *, skip_slew: bool = False) -> int:
        """Compute the per-heater power output.

        v1.5.7: delegates to InverterTempController — handles P+I+D,
        integral clamp [0,100], D-on-Measurement, soft-cutoff at
        T_set + 0.5°C, and slew internally. This wrapper just
        keeps setpoint in sync and rounds to int.

        skip_slew (v1.5.5): when True, bypass InverterTempController's
        internal slew clamp. Used by _tick_device_heaters when boost or
        standby just ended — last_power_pct was overwritten to boost_pct /
        standby_pct during the override, so without skip_slew the first
        post-override tick would slowly slew from boost_pct toward PID
        target. With skip_slew, the snap happens in a single tick so
        PID "biết giảm" right away.

        2026-09-29: pass actual wall-clock dt so I/D terms use real elapsed
        time. Operator feedback: at 2s sample_time + 5s telemetry, I was
        accumulating 2.5x too slowly → output climbed only ~2%/tick. With
        wall-clock dt, I grows correctly at the configured Ki rate and the
        PID can demand jumps up to whatever the slew ceiling allows.
        """
        self.update_pid_setpoint()
        dt = None
        if self.last_pid_input_at is not None:
            dt = (datetime.now(timezone.utc) - self.last_pid_input_at).total_seconds()
            dt = max(0.1, min(dt, 30.0))
        raw = self.pid(current_temp, dt=dt, skip_slew=skip_slew)
        return int(round(raw))

    def compute_power_plus_time(self, current_temp: float) -> int:
        """Compute power using IncrementalInverterController (PLUS TIME mode).

        Used only when operator has activated PLUS TIME for the heater's
        zone. Lazy-creates `self.plus_time_pid` on first call, seeding it
        with the current `last_power_pct` so the controller doesn't snap
        to an arbitrary bootstrap value mid-stream. Setpoint stays in
        sync with current_setpoint() (same logic as positional PID).

        2026-09-30: hot-reloadable tuning. Reads weights from the
        _plus_time_tuning() cache on every call; if the cache hash differs
        from the controller's stored hash, recreate the controller (seeded
        from last_power_pct for bumpless transfer). No server restart or
        zone toggle required when the operator edits a weight.

        Wall-clock dt comes from last_pid_input_at (same as compute_power).
        When called for the first time after a long gap, dt is large but
        IncrementalInverterController clamps internally to [0.1, 30.0].
        """
        self.update_pid_setpoint()
        tuning = _plus_time_tuning()
        tuning_hash = _tuning_hash(tuning)
        # Recreate controller if it's missing OR tuning weights changed
        if (self.plus_time_pid is None
                or getattr(self.plus_time_pid, "_init_tuning_hash", None) != tuning_hash):
            old_hash = getattr(self.plus_time_pid, "_init_tuning_hash", None) if self.plus_time_pid else None
            self.plus_time_pid = IncrementalInverterController(
                setpoint=self.current_setpoint(),
                Kp=tuning["kp"],
                Ki=tuning["ki"],
                Kd=tuning["kd"],
                deadband_c=tuning["deadband_c"],
                max_delta_per_cycle=tuning["max_delta_per_cycle"],
                min_output_pct=tuning["min_output_pct"],
                max_output_pct=tuning["max_output_pct"],
                t_band_c=tuning["t_band_c"],
                t_over_c=tuning["t_over_c"],
                ramp_rate_c_per_min=tuning["ramp_rate_c_per_min"],
                trim_rate_pct=tuning["trim_rate_pct"],
                descent_scale=tuning["descent_scale"],
            min_step_pct=tuning["min_step_pct"],
            )
            self.plus_time_pid._init_tuning_hash = tuning_hash
            # Seed _current_output from last published value so first call
            # doesn't snap to 47.5% (midpoint bootstrap) or max/min based
            # on error sign. This is the "bumpless transfer" from whatever
            # the positional PID was doing right before PLUS TIME engaged.
            if self.last_power_pct is not None:
                self.plus_time_pid._current_output = float(self.last_power_pct)
            if old_hash is not None:
                logger.info(
                    "Heater %s zone %s: PLUS TIME tuning changed, "
                    "recreated controller (old hash=%s new hash=%s)",
                    self.id, self.zone_id, old_hash[:24], tuning_hash[:24],
                )
        # Sync setpoint — operator may have changed zone setpoint while
        # PLUS TIME was active. The internal SP will ramp on next call.
        target_sp = self.current_setpoint()
        if abs(self.plus_time_pid.setpoint - target_sp) > 0.001:
            self.plus_time_pid.set_setpoint(target_sp)
        dt = None
        if self.last_pid_input_at is not None:
            dt = (datetime.now(timezone.utc) - self.last_pid_input_at).total_seconds()
            dt = max(0.1, min(dt, 30.0))
        raw = self.plus_time_pid(current_temp, dt=dt)
        return int(round(raw))

    def compute_power_manifest(self, current_temp: float,
                               p_star_pct: float) -> int:
        """Compute power via ManifestController (MANIFEST mode).

        The anchor `p_star_pct` is passed in per call rather than baked into
        the controller: it lives in brooder_zone_anchor and the operator can
        change it at any time, and a controller holding a copy would keep
        running the old power level.

        Recreated when the tuning weights change (same hash check as
        compute_power_plus_time), seeded from last_power_pct for a bumpless
        entry. Disabling MANIFEST leaves this controller intact so the zone
        returns to PLUS TIME without a cold start next time.
        """
        self.update_pid_setpoint()
        tuning = _manifest_tuning()
        tuning_hash = _tuning_hash(tuning)
        if (self.manifest_pid is None
                or getattr(self.manifest_pid, "_init_tuning_hash", None) != tuning_hash):
            self.manifest_pid = ManifestController(
                setpoint=self.current_setpoint(),
                p_star_pct=p_star_pct,
                kp_manifest=tuning["kp_manifest"],
                kp_far=tuning["kp_far"],
                deadband_c=tuning["deadband_c"],
                corr_band_pct=tuning["corr_band_pct"],
                fast_err_c=tuning["fast_err_c"],
                fast_step_pct=tuning["fast_step_pct"],
                slow_step_pct=tuning["slow_step_pct"],
                min_output_pct=tuning["min_output_pct"],
                max_output_pct=tuning["max_output_pct"],
                t_over_c=tuning["t_over_c"],
            )
            self.manifest_pid._init_tuning_hash = tuning_hash
            if self.last_power_pct is not None:
                self.manifest_pid._current_output = float(self.last_power_pct)
        target_sp = self.current_setpoint()
        if abs(self.manifest_pid.setpoint - target_sp) > 0.001:
            self.manifest_pid.set_setpoint(target_sp)
        return int(round(self.manifest_pid(current_temp, p_star_pct)))

    def to_dict(self) -> dict:
        return {
            "id":              self.id,
            "zone_id":         self.zone_id,
            "device_code":     self.device_code,
            "channel":         self.channel,
            "label":           self.label,
            "max_power_w":     self.max_power_w,
            "enabled":         self.enabled,
            "manual_setpoint": self.manual_setpoint,
            "effective_setpoint": self.current_setpoint(),
            "fallback_delta_c": self.fallback_delta_c,
            "last_power_pct":  self.last_power_pct,
            "last_published_at": (self.last_published_at.isoformat()
                                  if self.last_published_at else None),
            "profile_code":    (self.profile_cache.profile_code
                                  if self.profile_cache else None),
        }


@dataclass
class Zone:
    """A logical thermal-control grouping — N heaters, M sensors.

    Heater-first refactor 2026-09-21: a Zone is NO LONGER a control unit.
    Each Heater owns its own PID; the Zone just collects members for UI
    grouping, MQTT fan-out of /setpoint, and zone-temp publishing.

    The PID field, current_setpoint(), distribute_power(), and
    update_pid_setpoint() are removed. manual_setpoint / fallback_delta_c
    are retained as LEGACY read-only state — zone-level setpoint changes
    fan out to per-heater manual_setpoint overrides (see set_zone_setpoint
    + HeaterController.set_heater_setpoint).
    """
    id: int
    barn_id: Optional[int]
    name: str
    manual_setpoint: Optional[float] = None  # LEGACY — read-only mirror
    fallback_delta_c: float = 0.0             # LEGACY — read-only mirror
    enabled: bool = True
    max_total_w: Optional[float] = None

    # Profile cache (Phase 1+2) — mirrored from the first member node with
    # a cycle_id set. Used by _publish_setpoint_changes to publish the
    # retained /setpoint payload (single value = average across heaters).
    # No PID reads this — each Heater has its own profile_cache now.
    profile_cache: Optional["CachedProfile"]     = None
    profile_cache_cycle_date: Optional[date]     = None
    profile_cache_night_flag: Optional[bool]     = None

    # Filled by ZoneController._load_zones()
    member_device_codes: List[str] = field(default_factory=list, init=False)
    member_nodes: Dict[str, "BrooderNode"] = field(default_factory=dict, init=False)
    heaters: Dict[int, Heater] = field(default_factory=dict, init=False)

    # Live overlay (read-only diagnostics for UI)
    last_zone_temp: Optional[float] = None
    last_zone_temp_at: Optional[datetime] = None
    zone_sensors_count: int = 0
    last_setpoint_sent: Optional[float] = None
    last_setpoint_sent_at: Optional[datetime] = None
    mode: str = "unknown"           # normal | failsafe | offline | stale | startup

    # ─── legacy helpers used by ZoneController (still needed) ────

    def current_setpoint(self) -> float:
        """Legacy cascade — manual → profile → day-age → default. Kept so
        the /zones/{id} response can echo effective_setpoint. The PID
        does NOT read this — each Heater has its own cascade."""
        if self.manual_setpoint is not None:
            return self.manual_setpoint
        if self.profile_cache is not None:
            sp = self.profile_cache.setpoint_target
            if self.profile_cache_night_flag:
                sp += self.profile_cache.night_boost
            return min(sp, MAX_SAFE_TEMPERATURE)
        for n in self.member_nodes.values():
            if n.brooding_start_date is not None:
                days = (date.today() - n.brooding_start_date).days + 1
                return calc_setpoint_for_day_age(days)
        return DEFAULT_SETPOINT_C

    # ─── online / status ──────────────────────────────────────

    def is_online(self) -> bool:
        # Zone is "online" if any member has fresh telemetry
        for n in self.member_nodes.values():
            if n.is_online():
                return True
        return False

    def to_dict(self) -> dict:
        return {
            "id":                    self.id,
            "barn_id":               self.barn_id,
            "name":                  self.name,
            "manual_setpoint":       self.manual_setpoint,
            "effective_setpoint":    self.current_setpoint(),
            "fallback_delta_c":      self.fallback_delta_c,
            "enabled":               self.enabled,
            "max_total_w":           self.max_total_w,
            "online":                self.is_online(),
            "mode":                  self.mode,
            "setpoint_sent":         self.last_setpoint_sent,
            "setpoint_sent_at":      (self.last_setpoint_sent_at.isoformat()
                                       if self.last_setpoint_sent_at else None),
            "last_zone_temp":        self.last_zone_temp,
            "last_zone_temp_at":     (self.last_zone_temp_at.isoformat()
                                       if self.last_zone_temp_at else None),
            "zone_sensors_count":    self.zone_sensors_count,
            "member_count":          len(self.member_device_codes),
            "heater_count":          len([h for h in self.heaters.values()
                                          if h.enabled]),
            # UI-friendly freshness: take the freshest member's telemetry so the
            # zone reflects real recent activity, not the most-stale member.
            "last_seen_seconds":    _max_member_last_seen(self),
        }


# ============================================================
# ZONE CONTROLLER — singleton
# ============================================================

class ZoneController:
    """Parallel to BrooderController but acts at the zone level.

    Subscribes to the same MQTT topics (`cfarm/+/telemetry`, etc.) and
    filters by `brooder-` prefix. For each zone with a member node's
    telemetry, runs the PID and distributes output across the zone's
    heaters via per-ESP32 MQTT publish.

    Backward compatibility: legacy BrooderController keeps running so
    the legacy `/api/brooder/nodes/{code}/...` endpoints still work and
    the firmware receives a single `power` payload it can interpret
    (firmware v1.0.x) OR a per-channel `ch1`/`ch2` payload it can
    interpret (firmware v1.1.0+).
    """

    def __init__(self):
        self.zones: Dict[int, Zone] = {}
        self._running = False
        self._periodic_task: Optional[asyncio.Task] = None
        self._zone_temp_task: Optional[asyncio.Task] = None
        # Profile cache dirty flag (Phase 1+2). Mirrors BrooderController.
        self._profile_cache_dirty: bool = False

    # ─── lifecycle ─────────────────────────────────────────

    async def start(self) -> None:
        # v1.3.2 fix (2026-09-21): cancel leftover asyncio tasks from a prior
        # incarnation. Same pattern as BrooderController.start() — without this,
        # server restarts accumulate zone_temp + periodic loops alongside new ones.
        for attr in ("_zone_temp_task", "_periodic_task"):
            t = getattr(self, attr, None)
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

        if self._running:
            return
        self._running = True
        try:
            await self._load_zones()
        except Exception as e:
            logger.error(f"ZoneController: _load_zones failed: {e}")
        self._subscribe_mqtt()
        self._zone_temp_task = asyncio.create_task(self._zone_temp_loop())
        self._periodic_task = asyncio.create_task(self._periodic_loop())
        logger.info(f"ZoneController started: {len(self.zones)} zones loaded")

    async def stop(self) -> None:
        self._running = False
        for t in (self._periodic_task, self._zone_temp_task):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        logger.info("ZoneController stopped")

    # ─── DB loading ────────────────────────────────────────

    async def _load_zones(self) -> None:
        """Build Zone objects from DB: zones + zone_devices + heaters."""
        # Load zones
        try:
            zone_rows = await db.fetch("""
                SELECT id, barn_id, name, manual_setpoint, fallback_delta_c,
                       enabled, is_active, max_total_w
                FROM brooder_zones
                WHERE is_active = TRUE
                ORDER BY id
            """)
        except Exception as e:
            logger.error(f"ZoneController: load_zones failed: {e}")
            return

        for r in zone_rows:
            zid = r["id"]
            if zid in self.zones:
                # In-place update — preserves PID state
                z = self.zones[zid]
                z.barn_id          = r["barn_id"]
                z.name             = r["name"]
                z.manual_setpoint  = r["manual_setpoint"]
                z.fallback_delta_c = float(r["fallback_delta_c"] or 0.0)
                z.enabled          = r["enabled"]
                z.max_total_w      = r["max_total_w"]
                # NOTE: zone-level manual_setpoint is now LEGACY read-only
                # state. Per-heater manual_setpoint is the source of truth
                # for the PID. Fan-out happens in set_zone_setpoint on
                # operator action; on periodic reload, no cascade needed.
            else:
                self.zones[zid] = Zone(
                    id=zid,
                    barn_id=r["barn_id"],
                    name=r["name"],
                    manual_setpoint=r["manual_setpoint"],
                    fallback_delta_c=float(r["fallback_delta_c"] or 0.0),
                    enabled=r["enabled"],
                    max_total_w=r["max_total_w"],
                )

        # Load zone→device mapping
        try:
            zd_rows = await db.fetch("""
                SELECT zone_id, brooder_device_code
                FROM brooder_zone_devices
            """)
        except Exception as e:
            logger.warning(f"ZoneController: zone_devices load failed: {e}")
            zd_rows = []

        # Reset member lists then refill (cheap — N zones × N devices)
        for z in self.zones.values():
            z.member_device_codes = []
            z.member_nodes = {}

        for r in zd_rows:
            z = self.zones.get(r["zone_id"])
            if z is None:
                continue
            code = r["brooder_device_code"]
            z.member_device_codes.append(code)
            # Reuse the BrooderNode instance if it exists (shared cache)
            node = brooder_controller.nodes.get(code)
            if node is None:
                # Auto-register a stub so we can read telemetry as it arrives
                node = BrooderNode(device_code=code)
                brooder_controller.nodes[code] = node
            z.member_nodes[code] = node

        # Load heaters
        try:
            heater_rows = await db.fetch("""
                SELECT id, zone_id, device_code, channel, label, max_power_w,
                       enabled, is_active
                FROM brooder_heaters
                WHERE is_active = TRUE
            """)
        except Exception as e:
            logger.warning(f"ZoneController: heaters load failed: {e}")
            heater_rows = []

        # Reset heater maps then refill
        for z in self.zones.values():
            z.heaters = {}

        # Heater objects are owned by HeaterController. ZoneController just
        # adopts references via _adopt_heater_refs() at the end of _load_zones
        # AND after HeaterController.start() in main.py. This is Fix B —
        # eliminates the dual-Heater-instance bug where set_zone_setpoint()
        # updated ZoneController's copy but HeaterController's PID kept the
        # stale setpoint until the next 60s reload.
        self._adopt_heater_refs()

    # ─── MQTT subscription ─────────────────────────────────
    #
    # Subscribes to the SAME topics as BrooderController — that's fine
    # because paho-mqtt allows multiple subscribers on a topic; both
    # controllers just observe the same messages. ZoneController filters
    # for `cfarm/brooder-*/telemetry` etc.

    def _adopt_heater_refs(self) -> None:
        """Sync z.heaters[hid] references from heater_controller.heaters.

        Pure ref-binding — never creates or modifies Heater instances.
        HeaterController is the source of truth (Fix B 2026-09-28).
        Called from:
          - end of _load_zones() (60s periodic reload)
          - main.py after heater_controller.start() (initial bootstrap)
          - end of heater_controller._load_heaters() (lifecycle sync when
            heaters are added/removed)

        Idempotent: safe to call multiple times per cycle. Replaces all
        z.heaters with fresh references from heater_controller — stale
        references are dropped because ZoneController's _load_zones()
        already clears z.heaters to {} at the top.
        """
        # Drop stale refs first. _load_zones cleared z.heaters to {} so
        # this is a no-op there, but if called from heater_controller
        # mid-cycle we want a clean rebind.
        for z in self.zones.values():
            z.heaters = {}
        for hid, h in heater_controller.heaters.items():
            z = self.zones.get(h.zone_id)
            if z is None:
                # Heater's zone isn't active (e.g. zone just disabled, or
                # heater created before its zone was loaded). Skip — the
                # heater stays in heater_controller.heaters and will be
                # adopted on the next _load_zones cycle.
                continue
            z.heaters[hid] = h

    def _subscribe_mqtt(self) -> None:
        mqtt_client.subscribe("cfarm/+/telemetry", self._on_telemetry)
        mqtt_client.subscribe("cfarm/+/status",    self._on_status)
        mqtt_client.subscribe("cfarm/+/lwt",       self._on_lwt)

    def _zone_for_device(self, device_code: str) -> Optional[Zone]:
        for z in self.zones.values():
            if device_code in z.member_nodes:
                return z
        return None

    def _on_telemetry(self, topic: str, payload) -> None:
        """Mirror BrooderController._on_telemetry but resolve the zone and
        run the zone-level PID tick."""
        if isinstance(payload, (bytes, bytearray)):
            try:
                payload = json.loads(payload.decode('utf-8'))
            except Exception as e:
                logger.warning(f"Zone telemetry JSON decode error on {topic}: {e}")
                return
        if not isinstance(payload, dict):
            return
        device_code = extract_device_code(topic)
        if not device_code:
            return

        zone = self._zone_for_device(device_code)
        if zone is None:
            return  # Not in any zone — legacy BrooderController handles it

        # Sync to in-memory BrooderNode (shared with BrooderController)
        node = zone.member_nodes[device_code]
        # Field-name compat — see BrooderController._on_telemetry. Accept
        # legacy single-sensor fields (temp/hum/temp_pid) alongside the
        # newer temp1/temp2/temp_min/hum_avg names.
        temp1     = payload.get('temp1')
        temp2     = payload.get('temp2')
        temp_min  = payload.get('temp_min')
        hum_avg   = payload.get('hum_avg')
        if temp1 is None:
            temp1 = payload.get('temp')
        if temp2 is None:
            temp2 = temp1
        if temp_min is None:
            tpid = payload.get('temp_pid')
            if tpid is not None:
                temp_min = float(tpid)
            elif temp1 is not None and temp2 is not None:
                temp_min = min(float(temp1), float(temp2))
            elif temp1 is not None:
                temp_min = float(temp1)
        if hum_avg is None:
            hum_avg = payload.get('hum')
        node.last_temp1    = temp1
        node.last_temp2    = temp2
        node.last_temp_min = temp_min
        node.last_hum_avg  = hum_avg
        zt = payload.get('zone_temp')
        if zt is not None and zt != -999.0:
            node.last_zone_temp = float(zt)
        else:
            node.last_zone_temp = None
        node.pid_source = payload.get('pid_source')
        node.last_telemetry_at = datetime.now(timezone.utc)
        old_mode = node.mode
        new_mode = payload.get('mode', node.mode)
        node.mode = new_mode
        # zone.mode is an AGGREGATE — never mirror a single member's status.
        # One member reporting 'offline' or 'failsafe' must not flip the
        # whole zone into offline (bug 2026-09-27: caused recurring
        # 'zone startup→offline' alerts whenever any member transiently
        # flipped modes). Only transition zone.mode when ALL members agree
        # — same rule as _on_lwt() and _mark_stale_zones().
        self._recompute_zone_mode(zone)
        # Audit — record only when telemetry reports a mode transition.
        # Sync MQTT handler — schedule coroutine on the captured asyncio loop.
        if new_mode != old_mode:
            mqtt_client.schedule_coroutine(
                _record_mode_change(node, old_mode, new_mode)
            )

        if zone.enabled and node.last_temp_min is not None:
            # NOTE: PID tick has moved to HeaterController (per-heater
            # independent PID). ZoneController._on_telemetry only maintains
            # the member_nodes cache + zone.mode. HeaterController subscribes
            # to the same MQTT topics and runs PID for each heater in
            # heaters_by_device[device_code].
            pass

    def _on_status(self, topic: str, payload) -> None:
        if isinstance(payload, (bytes, bytearray)):
            try:
                payload = json.loads(payload.decode('utf-8'))
            except Exception:
                return
        if not isinstance(payload, dict):
            return
        device_code = extract_device_code(topic)
        if not device_code:
            return
        zone = self._zone_for_device(device_code)
        if zone is None:
            return
        node = zone.member_nodes.get(device_code)
        if node is None:
            return
        old_mode = node.mode
        new_mode = payload.get('status', node.mode)
        node.mode = new_mode
        # zone.mode is an AGGREGATE — see _on_telemetry for the rationale.
        self._recompute_zone_mode(zone)
        # Audit — record only on actual mode change (sync handler).
        if new_mode != old_mode:
            mqtt_client.schedule_coroutine(
                _record_mode_change(node, old_mode, new_mode)
            )

    def _recompute_zone_mode(self, zone: "Zone") -> None:
        """Aggregate zone.mode from member node states.

        Rule (single source of truth, called from _on_telemetry, _on_status,
        and _on_lwt):
          - If ALL members are offline/unknown AND zone.mode != 'offline':
              → flip zone.mode = 'offline', record one audit row per heater.
          - Otherwise: leave zone.mode unchanged. A single member reporting
            'offline', 'failsafe', or 'normal' must NOT flip the whole zone.

        Why not transition AWAY from 'offline' automatically? — The stale
        detector (_mark_stale_zones) already handles zone.mode='stale', and
        members coming back online report via telemetry which now flows
        through this helper. If all members are alive, the 'all offline'
        branch is False → zone.mode stays at whatever it was. Operators
        who need to force-clear a sticky 'offline' zone can restart the
        server or use a future manual override endpoint.
        """
        if not zone.member_nodes:
            return
        all_offline = all(
            (n.mode in ('offline', 'unknown') or n.last_telemetry_at is None)
            for n in zone.member_nodes.values()
        )
        if not all_offline:
            return
        if zone.mode == 'offline':
            return
        old_zone_mode = zone.mode
        zone.mode = 'offline'
        # Record one audit row per heater in the zone so the offline
        # transition is visible per heater (not just per zone).
        setpoint_repr = zone.current_setpoint()
        for h in zone.heaters.values():
            mqtt_client.schedule_coroutine(_record_power_change(
                zone_id=zone.id, heater_id=h.id,
                device_code=h.device_code, channel=h.channel,
                power_pct=h.last_power_pct or 0,
                setpoint_c=setpoint_repr,
                pid_input_c=None,
                source='mode_change',
                note=f"zone {old_zone_mode}→offline (all members offline)",
            ))

    def _on_lwt(self, topic: str, payload) -> None:
        device_code = extract_device_code(topic)
        if not device_code:
            return
        zone = self._zone_for_device(device_code)
        if zone is None:
            return
        node = zone.member_nodes.get(device_code)
        if node is not None:
            old_mode = node.mode
            node.mode = 'offline'
            # Audit — record only on actual transition into offline.
            # Sync MQTT handler — schedule coroutine on the captured loop.
            if old_mode != 'offline':
                mqtt_client.schedule_coroutine(
                    _record_mode_change(node, old_mode, 'offline', note="LWT")
                )
        # Zone mode aggregate — see _recompute_zone_mode for the rule.
        self._recompute_zone_mode(zone)

    # ─── zone_temp publishing (one per zone) ───────────────

    async def _zone_temp_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(ZONE_TEMP_PUBLISH_S)
                await self._publish_zone_temps()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"ZoneController zone_temp loop error: {e}", exc_info=True)

    async def _publish_zone_temps(self) -> None:
        """Compute weighted-avg of each zone's attached sensors, publish to
        cfarm/brooder-{code}/zone_temp for EVERY member ESP.

        With the heater-first PID refactor (2026-09-21), sensors may be:
          - heater-specific (heater_id=<one>)  → feeds that heater's PID
          - shared zone-level (is_shared=TRUE)  → feeds ALL heaters in zone
          - legacy zone-pool (heater_id=NULL AND is_shared=FALSE) → unused

        Zone-temp MQTT publish keeps its original semantics: only zone-level
        sensors (heater_id IS NULL) feed the published average. This avoids
        double-counting when shared sensors are also bound per-heater.
        """
        now = datetime.now(timezone.utc)
        for z in self.zones.values():
            if not z.enabled:
                continue
            try:
                rows = await db.fetch(
                    """
                    SELECT
                        bzs.sensor_device_code,
                        bzs.weight,
                        bzs.sub_sensor,
                        sl.value      AS temp,
                        sl.time       AS last_seen
                    FROM brooder_zone_sensors bzs
                    LEFT JOIN devices d
                         ON d.device_code = bzs.sensor_device_code
                    LEFT JOIN sensor_latest sl
                         ON sl.device_id = d.id
                        AND sl.sensor_type = $2
                        AND sl.sub_sensor  = bzs.sub_sensor
                    WHERE bzs.zone_id = $1 AND bzs.heater_id IS NULL
                    ORDER BY bzs.id
                    """,
                    z.id, ZONE_TEMP_SENSOR_TYPE,
                )
            except Exception as e:
                logger.debug(f"Zone {z.id}: zone-sensor query failed: {e}")
                continue

            z.zone_sensors_count = len(rows)
            # Plain dict() before passing — asyncpg.Record is immutable
            # (see MEMORY.md asyncpg-pitfalls).
            payload = [dict(r) for r in rows]
            value, fresh_count = blend_zone_temp(payload, now=now)

            # v1.5.4: zone sensors recovered → un-inhibit heaters + brooder node.
            # Mirrors BrooderController._publish_zone_temps. Only fires when
            # we have at least 1 fresh source (not just configured sensors).
            if fresh_count > 0:
                any_was_inhibited = False
                for hid, h in z.heaters.items():
                    if h.power_publish_inhibited:
                        h.power_publish_inhibited = False
                        any_was_inhibited = True
                if any_was_inhibited:
                    logger.info(
                        f"Zone {z.id} ({z.name}): zone sensors recovered "
                        f"({fresh_count} fresh sources) → resuming /power "
                        f"publishes for {len(z.heaters)} heater(s)"
                    )

            if value is None:
                z.last_zone_temp = None
                z.last_zone_temp_at = now
            else:
                z.last_zone_temp = value
                z.last_zone_temp_at = now

            # Publish to every member ESP
            for code in z.member_device_codes:
                topic = f"cfarm/brooder-{code}/zone_temp"
                payload = {
                    "temp":         value,
                    "source_count": fresh_count,
                    "stale_max_s":  ZONE_TEMP_STALE_S,
                    "ts":           now.isoformat(),
                }
                try:
                    mqtt_client.publish(topic, payload, qos=0, retain=False)
                except Exception as e:
                    logger.debug(f"Zone {z.id}/{code}: zone_temp publish failed: {e}")

    # ─── periodic tasks ────────────────────────────────────

    async def _periodic_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(60)
                await self._reload_config()
                # Profile cache (Phase 1+2): sweep expired tests, then refresh
                # the per-zone cache. Runs BEFORE publish so the next setpoint
                # payload reflects the fresh profile.
                await self._sweep_test_assignments()
                await self._refresh_profile_caches()
                await self._publish_setpoint_changes()
                await self._mark_stale_zones()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"ZoneController periodic loop error: {e}", exc_info=True)

    async def _reload_config(self) -> None:
        """Pick up DB changes (manual override, new zone, new heater)."""
        try:
            await self._load_zones()
        except Exception as e:
            logger.error(f"ZoneController: reload failed: {e}")

    async def _publish_setpoint_changes(self) -> None:
        """Publish setpoint retained to ALL member ESPs when day-age changes
        or manual override is set/cleared."""
        for z in self.zones.values():
            if not z.enabled:
                continue
            new_sp = z.current_setpoint()
            if (z.last_setpoint_sent is None
                    or abs(new_sp - z.last_setpoint_sent) > 0.05):
                payload = build_setpoint_payload(
                    new_sp,
                    manual_override=z.manual_setpoint is not None,
                    fallback_delta_c=z.fallback_delta_c,
                )
                # Phase 1+2: append profile_code (firmware ignores unknown
                # keys). Same extension as BrooderController.
                if z.profile_cache is not None:
                    payload["profile_code"] = z.profile_cache.profile_code
                for code in z.member_device_codes:
                    topic = f"cfarm/brooder-{code}/setpoint"
                    mqtt_client.publish(topic, payload, qos=1, retain=True)
                z.last_setpoint_sent = new_sp
                z.last_setpoint_sent_at = datetime.now(timezone.utc)
                logger.info(f"Zone {z.id} ({z.name}): published setpoint "
                            f"{new_sp:.1f}°C to {len(z.member_device_codes)} member(s) "
                            f"(profile={z.profile_cache.profile_code if z.profile_cache else 'legacy'})")

    async def _mark_stale_zones(self) -> None:
        now = datetime.now(timezone.utc)
        for z in self.zones.values():
            # Zone is stale if NO member has fresh telemetry
            any_fresh = False
            for n in z.member_nodes.values():
                if n.last_telemetry_at is None:
                    continue
                age = (now - n.last_telemetry_at).total_seconds()
                if age <= TELEMETRY_STALE_S:
                    any_fresh = True
                    break
            if not any_fresh and z.mode not in ('offline', 'stale'):
                if z.member_nodes:
                    z.mode = 'stale'

    # ─── profile cache (Phase 1+2) ────────────────────────────
    #
    # Mirrors BrooderController. Zones typically share one cycle, so the
    # resolver looks up via the first member node with cycle_id set and
    # mirrors the result into the Zone cache (one DB hit per zone per tick,
    # not per member).

    def invalidate_profile_cache(self) -> None:
        """Flip the dirty flag so the next periodic tick re-resolves."""
        self._profile_cache_dirty = True

    async def _resolve_profile_setpoint_async(self, zone: "Zone") -> None:
        """Look up the cycle (via first member node with cycle_id) and
        mirror the resolved CachedProfile into the Zone. Mirrors
        BrooderController._resolve_profile_setpoint_async."""
        # Feature flag
        try:
            from src.services.storage.config_service import config_service
            cfg = config_service.load_config() or {}
            if not (cfg.get("brooder", {}) or {}).get("profiles_enabled", True):
                zone.profile_cache = None
                return
        except Exception:
            pass

        cycle_id = None
        for n in zone.member_nodes.values():
            if n.cycle_id is not None:
                cycle_id = n.cycle_id
                break
        if cycle_id is None:
            zone.profile_cache = None
            return

        today = date.today()
        try:
            from src.utils.timezone import now_hcm
            night_now = (now_hcm().hour >= 18) or (now_hcm().hour < 6)
        except Exception:
            night_now = False

        try:
            row = await db.fetchrow(
                """
                SELECT cp.status       AS cycle_status,
                       cp.start_date   AS cycle_start,
                       cp.expected_end_date AS cycle_end,
                       cp.brooder_profile_id AS cycle_pid,
                       p.code          AS cycle_pcode,
                       p.is_active     AS cycle_pactive,
                       tst.profile_id  AS test_pid,
                       tst.expires_at  AS test_expires_at
                FROM cycles cp
                LEFT JOIN brooder_profiles p
                       ON p.id = cp.brooder_profile_id
                LEFT JOIN brooder_profile_test_assignments tst
                       ON tst.cycle_id = cp.id
                      AND tst.cleared_at IS NULL
                WHERE cp.id = $1
                """,
                cycle_id,
            )
        except Exception as e:
            logger.debug(f"Zone {zone.id}: profile resolve query failed: {e}")
            zone.profile_cache = None
            return

        if not row or not row["cycle_start"]:
            zone.profile_cache = None
            return

        eff_pid = None
        eff_pcode = None
        if (row["test_pid"]
                and row["test_expires_at"]
                and row["test_expires_at"] > datetime.now(timezone.utc)):
            eff_pid = row["test_pid"]
            try:
                tp = await db.fetchrow(
                    "SELECT code, is_active FROM brooder_profiles WHERE id = $1",
                    row["test_pid"],
                )
                if tp and tp["is_active"]:
                    eff_pcode = tp["code"]
                else:
                    eff_pid = None
            except Exception:
                eff_pid = None
        if eff_pid is None:
            eff_pid = row["cycle_pid"]
            eff_pcode = row["cycle_pcode"]
            if eff_pcode is None or not row["cycle_pactive"]:
                zone.profile_cache = None
                return

        if row["cycle_status"] != "active":
            zone.profile_cache = None
            return

        end_date = row["cycle_end"] or date.max
        if not (row["cycle_start"] <= today <= end_date):
            zone.profile_cache = None
            return

        day_age = (today - row["cycle_start"]).days + 1
        try:
            stage = await db.fetchrow(
                """
                SELECT id, setpoint_target, heater_zone_limit,
                       night_boost_offset, humidity_min_pct, humidity_max_pct
                FROM brooder_profile_schedules
                WHERE profile_id = $1
                  AND day_range_start <= $2
                  AND day_range_end   >= $2
                LIMIT 1
                """,
                eff_pid, day_age,
            )
        except Exception as e:
            logger.debug(f"Zone {zone.id}: stage resolve query failed: {e}")
            zone.profile_cache = None
            return

        if not stage:
            zone.profile_cache = None
            return

        zone.profile_cache = CachedProfile(
            profile_code=eff_pcode or "(unknown)",
            stage_id=int(stage["id"]),
            setpoint_target=float(stage["setpoint_target"]),
            heater_limit=float(stage["heater_zone_limit"]),
            night_boost=float(stage["night_boost_offset"] or 0.0),
            humidity_range=(stage["humidity_min_pct"], stage["humidity_max_pct"]),
        )
        zone.profile_cache_cycle_date = today
        zone.profile_cache_night_flag = night_now

    async def _refresh_profile_caches(self) -> None:
        try:
            from src.utils.timezone import now_hcm
            today = date.today()
            night_now = (now_hcm().hour >= 18) or (now_hcm().hour < 6)
        except Exception:
            today = date.today()
            night_now = False

        for z in self.zones.values():
            if not self._profile_cache_dirty \
                    and z.profile_cache_cycle_date == today \
                    and z.profile_cache_night_flag == night_now \
                    and z.profile_cache is not None:
                continue
            try:
                await self._resolve_profile_setpoint_async(z)
            except Exception as e:
                logger.warning(f"Zone {z.id}: profile refresh failed: {e}")
        self._profile_cache_dirty = False

    async def _sweep_test_assignments(self) -> None:
        """Mirror of BrooderController._sweep_test_assignments — same DB
        rows, same auto-expire semantics. Idempotent (the WHERE clause
        only matches cleared_at IS NULL rows)."""
        try:
            rows = await db.fetch(
                """
                UPDATE brooder_profile_test_assignments
                SET cleared_at = NOW(), cleared_reason = 'auto_expired'
                WHERE cleared_at IS NULL AND expires_at <= NOW()
                RETURNING id, cycle_id, profile_id
                """
            )
        except Exception as e:
            logger.debug(f"ZoneController test sweeper query failed: {e}")
            return
        if rows:
            self._profile_cache_dirty = True
            logger.info(
                f"ZoneController test sweeper: auto-expired {len(rows)} assignment(s)"
            )

    async def apply_test_profile(self, cycle_id: int, profile_id: int,
                                 hours: int, note: Optional[str] = None) -> dict:
        """Mirror of BrooderController.apply_test_profile. Both controllers
        call this from routes/brooder_profiles.apply_test — one DB row is
        the source of truth."""
        cyc = await db.fetchrow("SELECT id FROM cycles WHERE id = $1", cycle_id)
        if not cyc:
            raise ValueError(f"Cycle {cycle_id} not found")
        prof = await db.fetchrow(
            "SELECT id, code FROM brooder_profiles WHERE id = $1 AND is_active = TRUE",
            profile_id,
        )
        if not prof:
            raise ValueError(f"Profile {profile_id} not found or inactive")
        expires_at = datetime.now(timezone.utc) + timedelta(hours=hours)
        async with db.transaction() as tx:
            await tx.execute(
                """
                UPDATE brooder_profile_test_assignments
                SET cleared_at = NOW(), cleared_reason = 'replaced'
                WHERE cycle_id = $1 AND cleared_at IS NULL
                """,
                cycle_id,
            )
            row = await tx.fetchrow(
                """
                INSERT INTO brooder_profile_test_assignments
                    (cycle_id, profile_id, expires_at, note)
                VALUES ($1, $2, $3, $4)
                RETURNING *
                """,
                cycle_id, profile_id, expires_at, note,
            )
        self._profile_cache_dirty = True
        out = dict(row)
        out["profile_code"] = prof["code"]
        return out

    async def clear_test_profile(self, cycle_id: int) -> bool:
        row = await db.fetchrow(
            """
            UPDATE brooder_profile_test_assignments
            SET cleared_at = NOW(), cleared_reason = 'manual_clear'
            WHERE cycle_id = $1 AND cleared_at IS NULL
            RETURNING id
            """,
            cycle_id,
        )
        if row:
            self._profile_cache_dirty = True
            return True
        return False

    # ─── public API (for routes / dashboard) ───────────────

    async def set_zone_setpoint(self, zone_id: int,
                                setpoint: Optional[float],
                                note: Optional[str] = None) -> dict:
        """Set or clear manual setpoint override on a zone.

        setpoint=None → clear override (back to day-age auto).
        Re-publishes /setpoint retained to every member ESP.
        """
        z = self.zones.get(zone_id)
        if z is None:
            raise ValueError(f"Unknown zone: {zone_id}")
        z.manual_setpoint = setpoint
        # Heater-first refactor: zone-level manual_setpoint fans out to per-
        # heater manual_setpoint overrides. We persist both rows so the zone
        # column stays accurate for legacy endpoints, but the per-heater
        # override is the source of truth for the PID.
        effective = z.current_setpoint()

        await db.execute(
            "UPDATE brooder_zones SET manual_setpoint = $1, "
            "updated_at = NOW() WHERE id = $2",
            setpoint, zone_id,
        )

        # Fan-out: set manual_setpoint on EVERY heater in the zone.
        # HeaterController picks up the change on the next periodic reload.
        for h in z.heaters.values():
            await db.execute(
                "UPDATE brooder_heaters SET manual_setpoint = $1, "
                "updated_at = NOW() WHERE id = $2",
                setpoint, h.id,
            )
            # Live update in-memory so the next PID tick sees the override
            # without waiting for the 60s periodic reload.
            if h.manual_setpoint != setpoint:
                h.manual_setpoint = setpoint
                h.update_pid_setpoint()

        # Publish retained setpoint to all member ESPs.
        # Single value = zone effective setpoint (firmware only knows one
        # retained setpoint; per-channel PIDs are server-side only).
        payload = build_setpoint_payload(
            effective,
            manual_override=setpoint is not None,
            fallback_delta_c=z.fallback_delta_c,
        )
        if z.profile_cache is not None:
            payload["profile_code"] = z.profile_cache.profile_code
        for code in z.member_device_codes:
            topic = f"cfarm/brooder-{code}/setpoint"
            mqtt_client.publish(topic, payload, qos=1, retain=True)
        z.last_setpoint_sent = effective
        z.last_setpoint_sent_at = datetime.now(timezone.utc)

        # Audit
        try:
            await db.execute(
                """
                INSERT INTO zone_setpoint_history
                    (zone_id, manual_setpoint, effective_setpoint, source, note)
                VALUES ($1, $2, $3, 'manual', $4)
                """,
                zone_id, setpoint, effective, note,
            )
        except Exception as e:
            logger.debug(f"Zone {zone_id}: audit write failed: {e}")

        # Per-heater audit + power-history. One row per heater so the
        # heater-first refactor is visible in the audit trail.
        for h in z.heaters.values():
            await _record_power_change(
                zone_id=zone_id, heater_id=h.id,
                device_code=h.device_code, channel=h.channel,
                power_pct=h.last_power_pct or 0,
                setpoint_c=setpoint,
                pid_input_c=None,
                source='heater_setpoint_change',
                note=f"zone override → heater {h.id} (ch{h.channel}) "
                     f"manual_setpoint={setpoint if setpoint is not None else 'auto'}",
            )

        logger.info(f"Zone {zone_id}: manual override → "
                    f"{setpoint if setpoint is not None else 'auto'} "
                    f"(effective {effective:.2f}°C, fanned out to "
                    f"{len(z.heaters)} heater(s))")
        return z.to_dict()

    async def set_zone_fallback_delta(self, zone_id: int, delta: float) -> dict:
        """Update Tier-2 fallback delta (admin-tuned offset for the local
        SHT40 path). Re-publishes setpoint retained.

        Heater-first refactor: zone-level fallback_delta_c is now LEGACY
        read-only. New per-heater fallback_delta_c is the source of truth.
        This setter still updates the zone row (for legacy dashboards) AND
        fans the delta out to all heaters so each heater's Tier-2 fallback
        uses the new offset.
        """
        z = self.zones.get(zone_id)
        if z is None:
            raise ValueError(f"Unknown zone: {zone_id}")
        z.fallback_delta_c = float(delta)
        await db.execute(
            "UPDATE brooder_zones SET fallback_delta_c = $1, "
            "updated_at = NOW() WHERE id = $2",
            float(delta), zone_id,
        )
        # Fan-out: write the delta to all heaters in the zone.
        for h in z.heaters.values():
            await db.execute(
                "UPDATE brooder_heaters SET fallback_delta_c = $1, "
                "updated_at = NOW() WHERE id = $2",
                float(delta), h.id,
            )
            h.fallback_delta_c = float(delta)
        # Republish retained /setpoint (single value = zone effective setpoint).
        effective = z.current_setpoint()
        payload = build_setpoint_payload(
            effective,
            manual_override=z.manual_setpoint is not None,
            fallback_delta_c=z.fallback_delta_c,
        )
        if z.profile_cache is not None:
            payload["profile_code"] = z.profile_cache.profile_code
        for code in z.member_device_codes:
            topic = f"cfarm/brooder-{code}/setpoint"
            mqtt_client.publish(topic, payload, qos=1, retain=True)
        return z.to_dict()

    def get_zone(self, zone_id: int) -> Optional[dict]:
        z = self.zones.get(zone_id)
        return z.to_dict() if z else None

    def list_zones(self) -> List[dict]:
        return [z.to_dict() for z in self.zones.values()]

    def get_zone_heaters(self, zone_id: int) -> List[dict]:
        z = self.zones.get(zone_id)
        if z is None:
            return []
        out = []
        for h in z.heaters.values():
            out.append({
                "id":              h.id,
                "zone_id":         h.zone_id,
                "device_code":     h.device_code,
                "channel":         h.channel,
                "label":           h.label,
                "max_power_w":     h.max_power_w,
                "enabled":         h.enabled,
                "last_power_pct":  h.last_power_pct,
                "last_published_at": (h.last_published_at.isoformat()
                                       if h.last_published_at else None),
            })
        return out

    def get_zone_members(self, zone_id: int) -> List[dict]:
        z = self.zones.get(zone_id)
        if z is None:
            return []
        return [n.to_dict() for n in z.member_nodes.values()]


# ============================================================
# Module-level singleton (ZoneController)
# ============================================================

zone_controller = ZoneController()


# ============================================================
# HEATER CONTROLLER — singleton (Heater-first refactor 2026-09-21)
# ============================================================
#
# Each Heater runs its own PID with its own setpoint. The HeaterController
# owns the per-heater control loop and replaces the zone-level PID that
# ZoneController used to run.
#
# Architecture:
#   * Loads all heaters from brooder_heaters at start().
#   * Subscribes to cfarm/+/telemetry (filter cfarm/brooder-*) like the
#     other controllers. Paho allows multiple subscribers on the same topic.
#   * On each telemetry event for a device with N heaters:
#       - compute weighted-avg of sensors assigned to THIS heater (Tier 1)
#       - or freshest member SHT40 minus this heater's fallback_delta_c (Tier 2)
#       - run Heater.compute_power()
#   * When ALL heaters for a device have ticked, build per-ESP payload
#     {ch1: pct1, ch2: pct2, ...} and publish cfarm/brooder-{code}/power.
#   * The retained /setpoint topic stays single-value (zone-avg) so the
#     firmware v1.0.x NVS-cached setpoint keeps working.
# ============================================================


class HeaterController:
    """Per-heater PID controller. Heater-first refactor 2026-09-21.

    One PID per Heater, weighted-avg Tier-1 input from sensors with
    heater_id=X, freshest-member Tier-2 fallback for zones with no
    sensor assignment. Publishes per-ESP power payload; retained
    setpoint is published by ZoneController (single value for firmware
    compat).
    """

    def __init__(self):
        self.heaters: Dict[int, Heater] = {}
        # For per-ESP power-payload grouping when multiple heaters live
        # on the same device (channel 1 + channel 2).
        self.heaters_by_device: Dict[str, List[Heater]] = {}
        # Mirror of ZoneController member_nodes (for Tier-2 fallback).
        # Populated by _refresh_member_nodes() called from _load_heaters
        # and periodically on reload.
        self._member_nodes_by_zone: Dict[int, Dict[str, "BrooderNode"]] = {}
        # Zone-level profile cache mirror (so per-heater setpoints fall
        # back to the zone's resolved profile when manual_setpoint is None).
        self._zone_profile_cache: Dict[int, "CachedProfile"] = {}
        self._zone_profile_cache_date: Dict[int, date] = {}
        self._zone_profile_cache_night: Dict[int, bool] = {}
        self._running = False
        self._periodic_task: Optional[asyncio.Task] = None
        # Per-heater profile cache dirty flag — flipped when a profile test
        # assignment is applied/cleared or when cycle_id changes.
        self._profile_cache_dirty: bool = False
        # One-shot preheat boost state (per zone): activate_boost() sets
        # zone_id → {until, power_pct}; both _tick_device_heaters and
        # _publish_keepalive_power read this dict to force the override
        # output for the duration. Auto-clears when now() >= until. In-memory
        # only — if the server restarts mid-boost, the boost is lost (which
        # is safe: heaters fall back to PID, not to 95% forever).
        self._boost: Dict[int, Dict] = {}
        # Persistent low-power standby state (per zone): "chờ gà" mode.
        # activate_standby() sets zone_id → {since, power_pct}; stays active
        # indefinitely until cancelled or boost takes over. Unlike boost,
        # there's no auto-expiry — the operator's intent is "hold low until
        # I switch back to normal". Priority: boost > standby > PID.
        # In-memory only; restart = standby lost (heaters fall back to PID,
        # which is the safe direction — they'll reheat if cold).
        self._standby: Dict[int, Dict] = {}
        # MANIFEST state (per zone): activate_manifest() sets zone_id →
        # {since, p_star_pct}. Unlike boost and standby the anchor itself
        # lives in the DB (brooder_zone_anchor) because it is tuned over
        # days, not seconds; this dict only records that the mode is ON for
        # the zone, plus a cache of the anchor so the 4s tick does not
        # re-read the table on every heater. It is never auto-cleared: the
        # operator turns it on and it stays on.
        #
        # Priority chain: boost > standby > MANIFEST > PLUS TIME.
        # In-memory only; a restart drops the mode and the zone returns to
        # PLUS TIME, which is the safe direction (it is a working
        # controller) and is why the toggle is never restored silently.
        self._manifest: Dict[int, Dict] = {}
        # Latest outdoor reading, pushed in by the ambient_loop task in
        # main.py every 120 s. The 4 s tick cannot fetch it: the feedforward
        # bias is a plain synchronous add inside a non-awaitable
        # per-heater read, and making the tick await a DB query to get one
        # number would put database latency in the control path. The value
        # only has to be fresh to the scale of the weather — minutes, not
        # milliseconds — so a 2-minute poll is ample.
        self._ambient: Optional[Dict] = None
        # PLUS TIME used to be a per-zone in-memory toggle here, which meant a
        # server restart silently dropped every zone back to the positional
        # PID. As of 2026-09-30 it is the always-on default controller, so
        # there is no toggle and no state to keep — the dict is gone with it.

    # ─── lifecycle ─────────────────────────────────────────

    async def start(self) -> None:
        # Cancel leftover tasks from a prior incarnation (same pattern
        # as BrooderController / ZoneController).
        for attr in ("_periodic_task", "_keepalive_task"):
            t = getattr(self, attr, None)
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

        if self._running:
            return
        self._running = True
        try:
            await self._load_heaters()
            await self._refresh_member_nodes()
            # v1.4.2 (server bug 5): seed PID setpoints ONLY after
            # _refresh_member_nodes populated _zone_member_nodes. Previously
            # update_pid_setpoint() was called inside _load_heaters while
            # _zone_member_nodes was still empty — fell through to
            # DEFAULT_SETPOINT_C=33.5 even for 25-day-old chicks (who need 25°C).
            # First-boot-only race window of ~10ms, but the wrong setpoint
            # would persist until the next telemetry event triggered a PID
            # call. Defer the seed here so the very first PID tick uses the
            # right profile_cache / brooding_start_date fallback.
            for h in self.heaters.values():
                h.update_pid_setpoint()
        except Exception as e:
            logger.error(f"HeaterController: initial load failed: {e}")
        self._subscribe_mqtt()
        self._periodic_task = asyncio.create_task(self._periodic_loop())
        # v1.4.2 (server bug 3): mirror BrooderController's keepalive loop
        # for HeaterController — devices with Heater rows registered have
        # ZERO keepalive coverage today. Telemetry cadence is 5s but PID
        # publishes also gate on skip window (PID_HEARTBEAT_S=4), so a
        # ~10s stall in either pipeline would let FAILSAFE_TIMEOUT_MS=8000
        # on firmware expire and the heater drop into FAILSAFE for ~15s
        # before the next publish resumes control. The keepalive loop is
        # the same idea as BrooderController's: every 4s, publish the last
        # commanded power value (no PID recompute, no DB hit) so the
        # firmware sees fresh /power packets and stays in MODE_NORMAL.
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())
        logger.info(
            f"HeaterController started: {len(self.heaters)} heaters loaded "
            f"across {len(self.heaters_by_device)} device(s)"
        )

    async def stop(self) -> None:
        self._running = False
        for attr in ("_periodic_task",):
            t = getattr(self, attr, None)
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        logger.info("HeaterController stopped")

    # ─── DB loading ────────────────────────────────────────

    async def _load_heaters(self) -> None:
        """Load all enabled heaters from DB. Mutate existing Heater
        instances in place — never replace the object or re-construct
        the simple_pid.PID (Fix B 2026-09-28, see docs/...spec.md §8.1).

        Only DB-derived config fields are touched. Volatile state
        (PID integral/last_error/last_output, last_pid_input*,
        last_power_pct, last_power_pct_recorded, last_heartbeat_at,
        profile_cache*, _zone_member_nodes, power_publish_inhibited,
        _was_boosting, _was_standby)
        is preserved.

        After mutation, calls zone_controller._adopt_heater_refs() so
        z.heaters references stay in sync with heater_controller.heaters
        (Lifecycle Sync §8.2).
        """
        try:
            rows = await db.fetch(
                """
                SELECT id, zone_id, device_code, channel, label, max_power_w,
                       enabled, manual_setpoint, fallback_delta_c
                FROM brooder_heaters
                WHERE is_active = TRUE
                ORDER BY zone_id, device_code, channel
                """
            )
        except Exception as e:
            logger.error(f"HeaterController: load heaters failed: {e}")
            return

        seen: set[int] = set()
        for r in rows:
            hid = r["id"]
            seen.add(hid)
            h = self.heaters.get(hid)
            if h is None:
                # New heater (first time we see it). Create with __post_init__
                # wiring up the PID. After this, NEVER replace h.
                h = Heater(
                    id=hid,
                    zone_id=r["zone_id"],
                    device_code=r["device_code"],
                    channel=r["channel"],
                    label=r["label"],
                    max_power_w=float(r["max_power_w"] or 1500.0),
                    enabled=r["enabled"],
                    manual_setpoint=r["manual_setpoint"],
                    fallback_delta_c=float(r["fallback_delta_c"] or 0.0),
                )
                self.heaters[hid] = h
                continue
            # Existing heater — mutate DB-derived config in place. Do NOT
            # touch: pid (carries integral/last_error/last_output/d_state),
            # last_pid_input*, last_pid_input_lpf*, last_power_pct,
            # last_power_pct_recorded, last_heartbeat_at, last_published_at,
            # profile_cache*, _zone_member_nodes, power_publish_inhibited,
            # _was_boosting, _was_standby.
            old_manual_setpoint = h.manual_setpoint
            h.zone_id          = r["zone_id"]
            h.device_code      = r["device_code"]
            h.channel          = r["channel"]
            h.label            = r["label"]
            h.max_power_w      = float(r["max_power_w"] or 1500.0)
            h.enabled          = r["enabled"]
            h.manual_setpoint  = r["manual_setpoint"]
            h.fallback_delta_c = float(r["fallback_delta_c"] or 0.0)
            # Only re-seed PID setpoint when manual_setpoint actually
            # changed in DB. update_pid_setpoint() reads current_setpoint()
            # which falls through manual → profile → day-age. This is the
            # ONLY legitimate reason to touch h.pid from _load_heaters().
            if h.manual_setpoint != old_manual_setpoint:
                h.update_pid_setpoint()

        # Drop heaters that no longer exist / were soft-deleted
        for hid in list(self.heaters.keys()):
            if hid not in seen:
                del self.heaters[hid]

        # Rebuild heaters_by_device (cheap, single pass)
        self.heaters_by_device = {}
        for h in self.heaters.values():
            self.heaters_by_device.setdefault(h.device_code, []).append(h)

        # Lifecycle Sync §8.2: tell ZoneController to re-adopt references
        # so any newly-created/removed heaters show up in z.heaters.
        zone_controller._adopt_heater_refs()

    async def _refresh_member_nodes(self) -> None:
        """Mirror ZoneController's member_nodes per zone. Used by Heater
        controllers to compute Tier-2 fallback (freshest member SHT40)
        and brooding_start_date fallback for setpoint resolution.

        Cheaper to read directly from ZoneController (same process) than
        to issue a DB query.
        """
        self._member_nodes_by_zone = {}
        for zid, z in zone_controller.zones.items():
            self._member_nodes_by_zone[zid] = dict(z.member_nodes)
        # Update each heater's _zone_member_nodes reference
        for h in self.heaters.values():
            h._zone_member_nodes = list(
                self._member_nodes_by_zone.get(h.zone_id, {}).values()
            )

    # ─── MQTT subscription ─────────────────────────────────
    #
    # Mirrors BrooderController and ZoneController — paho-mqtt allows
    # multiple subscribers on the same topic. We filter for the
    # cfarm/brooder- prefix and skip everything else.

    def _subscribe_mqtt(self) -> None:
        mqtt_client.subscribe("cfarm/+/telemetry", self._on_telemetry)
        mqtt_client.subscribe("cfarm/+/status",    self._on_status)
        mqtt_client.subscribe("cfarm/+/lwt",       self._on_lwt)

    def _on_telemetry(self, topic: str, payload) -> None:
        if isinstance(payload, (bytes, bytearray)):
            try:
                payload = json.loads(payload.decode('utf-8'))
            except Exception as e:
                logger.warning(f"Heater telemetry JSON decode error on {topic}: {e}")
                return
        if not isinstance(payload, dict):
            return

        device_code = extract_device_code(topic)
        if not device_code:
            return

        heaters = self.heaters_by_device.get(device_code)
        if not heaters:
            return  # Not in our heater registry — ZoneController/BrooderController
                    # may handle this device via legacy paths

        # Schedule the per-heater tick on the main event loop (this
        # handler runs on paho-mqtt's IO thread).
        mqtt_client.schedule_coroutine(self._tick_device_heaters(device_code, payload))

    def _on_status(self, topic: str, payload) -> None:
        # Heater status mirror is delegated to ZoneController._on_status
        # (which already records mode transitions in brooder_power_history).
        # HeaterController only needs per-heater power accounting, not
        # status bookkeeping.
        pass

    def _on_lwt(self, topic: str, payload) -> None:
        device_code = extract_device_code(topic)
        if not device_code:
            return
        # Mark all heaters for this device as offline (record audit row).
        for h in self.heaters_by_device.get(device_code, []):
            mqtt_client.schedule_coroutine(_record_power_change(
                zone_id=h.zone_id, heater_id=h.id,
                device_code=h.device_code, channel=h.channel,
                power_pct=h.last_power_pct or 0,
                setpoint_c=h.current_setpoint(),
                pid_input_c=None,
                source='heater_mode_change',
                note=f"LWT (device offline)",
            ))

    # ─── per-heater PID tick ────────────────────────────────

    async def _tick_device_heaters(self, device_code: str, payload: dict) -> None:
        """Run PID for every heater on `device_code` and publish a single
        per-ESP MQTT payload at the end.

        The Tier-1/Tier-2 logic mirrors BrooderController._tick_pid /
        ZoneController._tick_zone_pid but operates per-heater instead of
        per-zone.
        """
        try:
            # v1.5.4: skip when firmware has signaled heater_disabled via
            # cmd_ack on ANY heater for this device (cmd_ack handler sets
            # power_publish_inhibited on the matching Heater). Cleared in
            # ZoneController._publish_zone_temps when fresh sensors return.
            # We do NOT gate on zone.zone_sensors_count — that count reflects
            # zone-pool sensors only; in the heater-first model per-heater
            # sensors are linked via bzs.heater_id and don't increment the
            # zone-pool count, so the gate would incorrectly suppress
            # healthy per-heater heating.
            zone_heaters = self.heaters_by_device.get(device_code) or []
            if not zone_heaters:
                return
            if any(h.power_publish_inhibited for h in zone_heaters):
                return
            now = datetime.now(timezone.utc)
            temp1 = payload.get('temp1')
            temp2 = payload.get('temp2')
            temp_min = payload.get('temp_min')
            if temp1 is None:
                temp1 = payload.get('temp')
            if temp2 is None:
                temp2 = temp1
            if temp_min is None:
                tpid = payload.get('temp_pid')
                if tpid is not None:
                    temp_min = float(tpid)
                elif temp1 is not None and temp2 is not None:
                    temp_min = min(float(temp1), float(temp2))
                elif temp1 is not None:
                    temp_min = float(temp1)
            # v2.0.0 firmware: telemetry payload carries NO temperature fields
            # (pure actuator, no SHT40). Don't gate the PID tick on temp_min —
            # _compute_pid_input Tier-1 (sensor_latest table) and Tier-2
            # (zone.member_nodes) work without it. If both tiers fail to
            # produce a reading, _compute_pid_input returns (None, "no-input")
            # and the per-heater loop below naturally skips the tick.

            # Zone this device belongs to (for Tier-2 fallback + profile cache)
            # Note: zone_heaters was already fetched above for the v1.5.4 gate.
            zone_id = zone_heaters[0].zone_id if zone_heaters else None

            per_heater_output: Dict[int, int] = {}
            per_heater_input: Dict[int, float] = {}
            per_heater_sp: Dict[int, float] = {}

            for h in zone_heaters:
                if not h.enabled:
                    continue
                # Tier-1: weighted-avg of sensors assigned to this heater.
                # Tier-2: freshest member SHT40 minus this heater's
                # fallback_delta_c.
                temp, pid_source = await self._compute_pid_input(
                    h, temp_min, now,
                )
                if temp is None:
                    continue

                # v1.5.5 (operator feedback): capture override state BEFORE
                # deciding skip-vs-compute. was_boosting/was_standby reflect
                # last tick's override state — used to detect transition
                # (boost/standby just ended) and snap last_power_pct to the
                # raw PID target via compute_power(skip_slew=True) instead of
                # slowly slewing down from boost_pct/standby_pct.
                boost_pct = self._boost_active_for_heater(h)
                standby_pct = self._standby_active_for_heater(h) if boost_pct is None else None
                # 2026-10-01: MANIFEST holds power around the measured
                # balanced-power anchor instead of hunting for a setpoint.
                # It sits BELOW boost and standby in the chain and ABOVE
                # PLUS TIME, so turning it on really does take PLUS TIME out
                # of the loop for that zone — the operator asked for one
                # controller issuing commands, not two.
                #
                # Priority chain: boost > standby > MANIFEST > PLUS TIME.
                #
                # Heater.compute_power() / InverterTempController still exist
                # for BrooderNode (member-node actuator path, ~line 1670) —
                # that is a separate code path and is not affected here.
                manifest_pct = (self._manifest_active_for_heater(h)
                                if boost_pct is None and standby_pct is None
                                else None)
                plus_time_active = (
                    boost_pct is None and standby_pct is None
                    and manifest_pct is None
                )
                is_boosting = boost_pct is not None
                is_standby = standby_pct is not None
                is_manifest = manifest_pct is not None
                is_plus_time = plus_time_active
                was_boosting = h._was_boosting
                was_standby = h._was_standby
                was_plus_time = h._was_plus_time
                was_manifest = h._was_manifest
                # No override can "just end" into a different controller any
                # more — every non-override tick has exactly one owner, and
                # both override paths sync it before releasing. Kept as a
                # named flag so the skip-gate below reads clearly.
                override_just_ended = False

                # Boost end transition: was active last tick, now None.
                # When PLUS TIME is also active, reset PLUS TIME PID errors so it starts
                # clean (no stale error memory accumulated while Boost was dominating).
                # _sp_internal stays at current_temp (last synced during boost), so PID
                # will naturally ramp from "currently here" toward setpoint via the
                # internal setpoint smoother (ramp_rate_c_per_min).
                boost_just_ended = (
                    h._was_boosting and boost_pct is None
                )
                if boost_just_ended and h.plus_time_pid is not None and is_plus_time:
                    h.plus_time_pid._reset_errors(temp)
                    # _sp_internal already = current_temp from last sync_state_to_dispatched

                # Skip-gate: don't re-run PID when input hasn't changed.
                # EXCEPT when override just ended — we MUST recompute to snap
                # last_power_pct from the override value to the PID target.
                if (h.last_pid_input == temp
                        and h.last_pid_input_at is not None
                        and (now - h.last_pid_input_at).total_seconds() < PID_HEARTBEAT_S
                        and not override_just_ended):
                    # If zone has active boost/standby, override last_power_pct
                    # so the published value reflects the override even when
                    # input hasn't ticked. Keeps it visible during long
                    # telemetry gaps without re-running PID compute.
                    if boost_pct is not None and h.last_power_pct != boost_pct:
                        h.last_power_pct = boost_pct
                        h.last_published_at = now
                    elif standby_pct is not None and h.last_power_pct != standby_pct:
                        h.last_power_pct = standby_pct
                        h.last_published_at = now
                    per_heater_output[h.id] = h.last_power_pct
                    per_heater_input[h.id] = temp
                    per_heater_sp[h.id] = h.pid.setpoint
                    # Heartbeat — audit row even when output stable, so the
                    # operator can see the controller is reading temp vs
                    # setpoint during long steady-state stretches
                    # (PID_HEARTBEAT_AUDIT_S throttle inside helper).
                    # `source` reflects whoever owns the output right now:
                    # on the skip path `source` is not computed yet, so derive
                    # it from the same priority chain the compute path uses.
                    if boost_pct is not None:
                        hb_source = 'boost'
                    elif standby_pct is not None:
                        hb_source = 'standby'
                    elif is_manifest:
                        hb_source = 'manifest'
                    else:
                        hb_source = 'plus_time'
                    await _maybe_record_pid_heartbeat(
                        h, temp=temp, out_pct=h.last_power_pct,
                        source_label='skip', source=hb_source,
                    )
                    # Update tracking flags for next tick
                    h._was_boosting = is_boosting
                    h._was_standby = is_standby
                    h._was_plus_time = is_plus_time
                    h._was_manifest = is_manifest
                    continue

                # Dispatch — priority chain with Boost+PLUS TIME+MANIFEST:
                #   - Boost + Standby: priority chain (Boost > Standby > ...). Standby unchanged.
                #   - Boost + controller: max-arbitration. Compute both,
                #     dispatch = max(boost_pct, controller_out). Sync the
                #     controller state to the dispatched level so when Boost
                #     ends it continues smoothly.
                #   - Standby + controller: standby wins, controller state
                #     still advanced and synced.
                #   - MANIFEST: direct ManifestController around the anchor.
                #   - PLUS TIME only: unchanged — direct Incremental PID.
                #
                # During boost/standby, the OPPOSITE controller still gets state-advanced
                # so exit is a clean snap. For PLUS TIME specifically: state sync happens
                # every tick (sync_state_to_dispatched) so error accumulator stays valid.
                #
                # `controller` is whichever of MANIFEST / PLUS TIME currently owns
                # the zone. Both are advanced under an override, so switching a
                # zone between them is a bookkeeping change, not a control
                # transient.
                controller = 'manifest' if is_manifest else 'plus_time'

                def _compute_controller(t: float) -> int:
                    if is_manifest:
                        return h.compute_power_manifest(t, manifest_pct)
                    return h.compute_power_plus_time(t)

                def _sync_controller(dispatched: float, t: float) -> None:
                    if is_manifest:
                        if h.manifest_pid is not None:
                            h.manifest_pid.sync_state_to_dispatched(dispatched, t)
                    elif h.plus_time_pid is not None:
                        h.plus_time_pid.sync_state_to_dispatched(dispatched, t)

                if boost_pct is not None:
                    # Boost + controller coordination: both compute, dispatch =
                    # max(boost, controller). Sync the controller's state to the
                    # dispatched level so the Boost exit is not a snap.
                    ctrl_out = _compute_controller(temp)
                    out_pct = max(boost_pct, ctrl_out)
                    _sync_controller(out_pct, temp)
                    # Source label: whichever contributed the dispatched value
                    if out_pct == boost_pct:
                        source = 'boost'
                        note = f'boost coordinated with {controller} PID'
                    else:
                        source = controller
                        note = f'{controller} above boost level'
                elif standby_pct is not None:
                    # Chờ gà — low-power override. Advance and sync the
                    # controller state so that when standby ends it resumes
                    # from the standby level rather than snapping.
                    _compute_controller(temp)
                    _sync_controller(standby_pct, temp)
                    out_pct = standby_pct
                    source = 'standby'
                    note = 'chờ gà - low-power standby'
                elif is_manifest:
                    out_pct = _compute_controller(temp)
                    source = 'manifest'
                    # The anchor, not the anchor-plus-bias. `manifest_pct`
                    # is what the controller dispatched from; quoting it
                    # here would write a feedforward-corrected number into
                    # the audit trail under a heading that says P*, and
                    # with the shipped gain of 0 they happen to be equal —
                    # which is exactly why the difference has to be pinned
                    # down now, before the gain is ever raised.
                    anchor_pct = self._manifest_anchor_for_heater(h)
                    shown = anchor_pct if anchor_pct is not None else manifest_pct
                    note = f'MANIFEST — giữ quanh P*={shown:.0f}%'
                else:
                    out_pct = _compute_controller(temp)
                    source = 'plus_time'
                    note = 'plus_time mode active'
                # Update tracking flags for next tick
                h._was_boosting = is_boosting
                h._was_standby = is_standby
                h._was_plus_time = is_plus_time
                h._was_manifest = is_manifest
                h.last_pid_input = temp
                h.last_pid_input_at = now
                h.last_power_pct = out_pct
                h.last_published_at = now
                per_heater_output[h.id] = out_pct
                per_heater_input[h.id] = temp
                per_heater_sp[h.id] = h.pid.setpoint

                # Audit — only when power % actually changes
                if out_pct != h.last_power_pct_recorded:
                    h.last_power_pct_recorded = out_pct
                    await _record_power_change(
                        zone_id=h.zone_id, heater_id=h.id,
                        device_code=h.device_code, channel=h.channel,
                        power_pct=out_pct,
                        setpoint_c=h.pid.setpoint,
                        pid_input_c=temp,
                        source=source,
                        note=note,
                    )
                else:
                    # Controller ran but output unchanged (e.g. clamped to the
                    # same %). Still record a heartbeat so the operator can see
                    # it is reading SP/input even when no action is taken.
                    await _maybe_record_pid_heartbeat(
                        h, temp=temp, out_pct=out_pct,
                        source_label='compute', source=source,
                    )

            if not per_heater_output:
                return

            # Build per-ESP payload {ch1: pct1, ch2: pct2, ...}
            channels: Dict[str, int] = {}
            for hid, pct in per_heater_output.items():
                h = self.heaters.get(hid)
                if h is None:
                    continue
                channels[f"ch{h.channel}"] = pct
            avg = int(sum(channels.values()) / max(len(channels), 1))
            # v1.4.2 (server bug 6): firmware uses the payload's setpoint as
            # the retained NVS reference for FAILSAFE_SETPOINT_C fallback
            # when server connectivity drops. If we AVERAGE setpoints and one
            # heater is on manual_setpoint=24°C while the other runs the
            # profile at 31°C, firmware sees 27.5°C and converges there →
            # wrong profile for the zone's *primary* heater (the one
            # following brooding_start_date). Use MAX instead so the
            # warmest required setpoint governs the firmware reference,
            # and the per-channel server-side PID can still override below.
            avg_sp = (max(per_heater_sp.values())
                      if per_heater_sp else DEFAULT_SETPOINT_C)
            payload_out = {
                **channels,
                "power":    avg,
                "setpoint": round(avg_sp, 2),
                "ts":       now.isoformat(),
            }
            # Phase 1 (2026-09-27): cmd_id for ack round-trip.
            payload_out["cmd_id"] = cmd_ack_tracker.register_send(
                device_code=device_code, channel=0,  # multi-heater: 0 = all channels
                zone_id=zone_id, heater_id=None,
                power_pct=int(avg),
                setpoint_c=avg_sp,
                pid_input_c=next(iter(per_heater_input.values()), None),
                source='pid',
            )
            topic = f"cfarm/brooder-{device_code}/power"
            mqtt_client.publish(topic, payload_out, qos=1)

            # Persist to hypertable (same as BrooderController._tick_pid)
            try:
                device_id = await db.fetchval(
                    "SELECT id FROM devices WHERE device_code = $1",
                    device_code,
                )
                if device_id is None:
                    raise RuntimeError(f"device not found: {device_code}")
                # Use first heater's input as the temp sample
                first_input = next(iter(per_heater_input.values()), None)
                async with db.transaction() as conn:
                    if first_input is not None:
                        await conn.execute(
                            """
                            INSERT INTO sensor_data
                                (time, device_id, sensor_type, value, unit)
                            VALUES (NOW(), $1, $2, $3, NULL)
                            """,
                            device_id, SENSOR_TYPE_CODE, float(first_input),
                        )
                    await conn.execute(
                        """
                        INSERT INTO sensor_data
                            (time, device_id, sensor_type, value, unit)
                        VALUES (NOW(), $1, $2, $3, '%')
                        """,
                        device_id, SENSOR_TYPE_POWER_CODE, float(avg),
                    )
                    # Snapshot per-heater latest power (one UPSERT per heater).
                    for hid, pct in per_heater_output.items():
                        h = self.heaters.get(hid)
                        if h is None:
                            continue
                        await conn.execute(
                            """
                            INSERT INTO brooder_heater_latest_power
                                (heater_id, last_power_pct, last_setpoint,
                                 last_published_at, source)
                            VALUES ($1, $2, $3, NOW(), 'server')
                            ON CONFLICT (heater_id) DO UPDATE SET
                                last_power_pct    = EXCLUDED.last_power_pct,
                                last_setpoint     = EXCLUDED.last_setpoint,
                                last_published_at = EXCLUDED.last_published_at,
                                source            = EXCLUDED.source
                            """,
                            hid, int(pct), float(per_heater_sp[hid]),
                        )
            except Exception as e:
                logger.warning(f"Heater {device_code}: persist skipped: {e}")

        except Exception as e:
            logger.error(f"HeaterController tick error for {device_code}: {e}")

    async def _compute_pid_input(self, h: Heater, source_temp_min: float,
                                 now: datetime) -> Tuple[Optional[float], str]:
        """Compute the PID input for heater `h`.

        Returns (temp, source_label):
          - Tier 1: weighted-avg of sensors EITHER bound to this heater
                    (heater_id = h.id) OR shared zone-level rows
                    (is_shared = TRUE, heater_id IS NULL). The shared
                    branch restores the docstring semantics at
                    src/server/routes/brooder.py:953-957 — a zone-level
                    sensor with is_shared=TRUE feeds every heater in the
                    zone without N-row duplication. When fresh → use directly.
          - Tier 2: freshest member node's SHT40 (last_temp_min) minus
                    h.fallback_delta_c. Each heater has its own delta
                    so ch1 and ch2 can be calibrated independently.

        Returns (None, ...) when no usable input is available.
        """
        # Tier 1: heaters with at least 1 sensor assigned OR shared zone-level
        # sensors (is_shared=TRUE). Shared rows (heater_id=NULL) feed ALL
        # heaters in the zone via this query — see scripts/083_zone_shared_sensor_flag.sql.
        try:
            sensor_rows = await db.fetch(
                """
                SELECT
                    bzs.sensor_device_code,
                    bzs.weight,
                    bzs.sub_sensor,
                    sl.value      AS temp,
                    sl.time       AS last_seen,
                    bzs.is_shared
                FROM brooder_zone_sensors bzs
                LEFT JOIN devices d
                       ON d.device_code = bzs.sensor_device_code
                LEFT JOIN sensor_latest sl
                       ON sl.device_id = d.id
                      AND sl.sensor_type = $3
                      -- v1.4.2 (server bug 7): PostgreSQL `=` returns NULL
                      -- when either side is NULL → NULL is treated as FALSE
                      -- in WHERE/ON, so a bzs row with sub_sensor IS NULL
                      -- (zone-level shared sensor) never matched a sensor_latest
                      -- row whose sub_sensor is NULL. IS NOT DISTINCT FROM
                      -- treats NULL as a comparable value so the JOIN actually
                      -- returns rows for shared null-tagged sensors.
                      AND sl.sub_sensor  IS NOT DISTINCT FROM bzs.sub_sensor
                WHERE bzs.zone_id = $1 AND (
                    bzs.heater_id = $2
                    OR (bzs.is_shared = TRUE AND bzs.heater_id IS NULL)
                )
                ORDER BY bzs.id
                """,
                h.zone_id, h.id, ZONE_TEMP_SENSOR_TYPE,
            )
        except Exception as e:
            logger.debug(f"Heater {h.id}: sensor query failed: {e}")
            sensor_rows = []

        if sensor_rows:
            payload = [dict(r) for r in sensor_rows]
            value, fresh_count = blend_zone_temp(payload, now=now)
            if value is not None:
                # v1.3.0: low-pass filter (α=0.3) — mirrors BrooderNode
                # zone_lpf logic. Tier-1 sensor payloads arrive in 20s steps;
                # α=0.3 with 5s tick → τ≈2.5s smooths the discrete jumps
                # before the D-term sees them.
                if not h.last_pid_input_lpf_init:
                    h.last_pid_input_lpf = value
                    h.last_pid_input_lpf_init = True
                else:
                    h.last_pid_input_lpf = 0.3 * value + 0.7 * h.last_pid_input_lpf
                return h.last_pid_input_lpf, "heater-zone"

        # Tier 2: freshest member SHT40 minus this heater's fallback_delta_c.
        # Use ZoneController's member_nodes (same process, no extra DB hit).
        zone = zone_controller.zones.get(h.zone_id)
        if zone is not None:
            freshest: Optional[BrooderNode] = None
            freshest_age: Optional[float] = None
            for n in zone.member_nodes.values():
                if n.last_temp_min is None or n.last_telemetry_at is None:
                    continue
                age = (now - n.last_telemetry_at).total_seconds()
                if freshest_age is None or age < freshest_age:
                    freshest = n
                    freshest_age = age
            if freshest is not None and freshest_age is not None \
                    and freshest_age <= ZONE_TEMP_STALE_S:
                # v1.4.2 (server bug 4): Tier-2 sensor glitch filter — mirror
                # of the Tier-1 logic BrooderController._tick_pid applies.
                # SHT40 I2C hang returns -40°C (or 0°C on some variants) and
                # would otherwise drive the heater to 100% for as long as
                # the stale reading persists (≤ ZONE_TEMP_STALE_S = 180s).
                raw = freshest.last_temp_min
                if raw < 5.0 or raw > 50.0:
                    logger.debug(
                        f"Heater {h.id} Tier-2: rejected member "
                        f"{freshest.device_code} reading {raw:.1f}°C "
                        f"(glitch filter)"
                    )
                    return None, "local+delta-glitch"
                # Reset LPF state on tier transition (different inputs).
                h.last_pid_input_lpf_init = False
                return raw - h.fallback_delta_c, "local+delta"

        return None, "no-input"

    # ─── keepalive watchdog (v1.4.2 / server bug 3) ─────────
    #
    # Mirror BrooderController's keepalive loop for devices that have
    # Heater rows. Same 4s cadence (matches BrooderController's
    # KEEPALIVE_INTERVAL_S), same no-PID-recompute semantics — just
    # publish the LAST commanded per-channel power + setpoint so the
    # firmware sees fresh /power packets and stays in MODE_NORMAL.
    # Without this, HeaterController devices had ZERO keepalive: their
    # /power publishes were gated on telemetry arrival + the
    # PID_HEARTBEAT_S=4 skip window, so any stall in either would let
    # firmware's FAILSAFE_TIMEOUT_MS expire.

    KEEPALIVE_INTERVAL_S = 4

    async def _keepalive_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self.KEEPALIVE_INTERVAL_S)
                await self._publish_keepalive_power()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(
                    f"Heater keepalive loop error: {e}", exc_info=True
                )
                # Small backoff so a tight exception loop doesn't burn CPU.
                await asyncio.sleep(1)

    async def _publish_keepalive_power(self) -> None:
        """Publish the last commanded per-channel power for every device
        that has at least one Heater row. Uses Heater.last_power_pct
        (the same field Heater.compute_power writes) so the firmware's
        retained value never drifts from what the server PID last
        commanded. Each device gets a single /power message with all
        channels (ch1, ch2, …) plus the max-setpoint reference (v1.4.2
        server bug 6 — same logic as _tick_device_heaters uses).
        """
        for code, hs in self.heaters_by_device.items():
            if not hs:
                continue
            # v1.5.4: skip when firmware has signaled heater_disabled via
            # cmd_ack (any heater on this device). Mirrors the gate in
            # _tick_device_heaters — without this, keepalive would keep
            # publishing forever and wind up the PID integral against
            # an absent actuator.
            if any(h.power_publish_inhibited for h in hs):
                continue
            # Skip if no PID has run yet on any heater — first publish is
            # gated on telemetry arrival and there'd be no payload to keep
            # alive.
            if any(h.last_power_pct is None for h in hs):
                continue
            # Build per-channel payload + max-setpoint (mirrors the
            # _tick_device_heaters payload shape so the firmware doesn't
            # have to learn two formats).
            channels: Dict[str, int] = {}
            setpoints: List[float] = []
            any_boost = False
            any_standby = False
            any_manifest = False
            for h in hs:
                # Priority: boost > standby > last_power_pct (the owning
                # controller — MANIFEST or PLUS TIME). The keepalive must
                # know about every override that can change what the
                # controller last published, or it will fight the dispatch
                # every 4 seconds.
                boost_pct = self._boost_active_for_heater(h)
                standby_pct = self._standby_active_for_heater(h) if boost_pct is None else None
                if boost_pct is not None:
                    channels[f"ch{h.channel}"] = boost_pct
                    any_boost = True
                elif standby_pct is not None:
                    channels[f"ch{h.channel}"] = standby_pct
                    any_standby = True
                else:
                    channels[f"ch{h.channel}"] = int(h.last_power_pct)
                    if h.zone_id in self._manifest:
                        any_manifest = True
                if h.pid is not None:
                    setpoints.append(h.pid.setpoint)
            max_sp = max(setpoints) if setpoints else DEFAULT_SETPOINT_C
            payload_out = {
                **channels,
                "power":    int(sum(channels.values()) / max(len(channels), 1)),
                "setpoint": round(max_sp, 2),
                "ts":       datetime.now(timezone.utc).isoformat(),
                "keepalive": True,
            }
            if any_boost:
                payload_out["boost"] = True
            elif any_standby:
                payload_out["standby"] = True
            elif any_manifest:
                payload_out["manifest"] = True
            # Phase 1 (2026-09-27): cmd_id for ack round-trip.
            payload_out["cmd_id"] = cmd_ack_tracker.register_send(
                device_code=code, channel=0,
                zone_id=hs[0].zone_id if hs else None,
                heater_id=None,
                power_pct=int(sum(channels.values()) / max(len(channels), 1)),
                setpoint_c=max_sp,
                pid_input_c=None,
                source='keepalive',
            )
            topic = f"cfarm/brooder-{code}/power"
            try:
                mqtt_client.publish(topic, payload_out, qos=1)
            except Exception as e:
                logger.debug(f"Heater {code}: keepalive publish failed: {e}")

    # ─── periodic reload (60s) ─────────────────────────────

    async def _periodic_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(60)
                await self._load_heaters()
                await self._refresh_member_nodes()
                # Sweep expired test assignments + refresh profile caches
                await self._sweep_test_assignments()
                await self._refresh_heater_profile_caches()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"HeaterController periodic loop error: {e}",
                             exc_info=True)

    def invalidate_profile_cache(self) -> None:
        """Flip the dirty flag so the next periodic tick re-resolves
        every heater's profile cache. Called by routes/brooder_profiles.py
        after mutations.
        """
        self._profile_cache_dirty = True

    # ─── one-shot preheat boost ─────────────────────────────
    #
    # Forces all enabled heaters in a zone to a fixed power_pct for a
    # bounded duration (≤60s), bypassing PID and slew clamp. Designed
    # for pre-chick preheat (sấy trấu). The PID integral keeps tracking
    # under the hood (we still call Heater.compute_power to advance
    # _last_time + _integral), but the published output is the boost
    # value. After expiry, the next PID tick resumes normal control.
    # ESP32 firmware's built-in 60s no-/power failsafe (FAILSAFE_POWER_PCT=40)
    # is the failsafe for the worst case (server crash mid-boost).

    async def activate_boost(self, zone_id: int, duration_s: int,
                              power_pct: int) -> Dict:
        """Set or clear a zone-level boost.

        duration_s == 0 → cancel immediately.
        duration_s ∈ [1, 60] → override all enabled heaters in zone to
                                 power_pct for that duration.
        Activating a boost implicitly cancels any active standby (boost
        is the operator's "ignore the standby, preheat now" intent).
        """
        if duration_s < 0 or duration_s > 60:
            raise ValueError("duration_s must be 0..60")
        if power_pct < 1 or power_pct > 100:
            raise ValueError("power_pct must be 1..100")
        if duration_s == 0:
            self._boost.pop(zone_id, None)
            return {
                "zone_id":         zone_id,
                "boost_active":    False,
                "boost_until":     None,
                "boost_power_pct": None,
                "seconds_remaining": 0,
            }
        # boost supersedes standby
        self._standby.pop(zone_id, None)
        until = datetime.now(timezone.utc) + timedelta(seconds=duration_s)
        self._boost[zone_id] = {
            "until":     until,
            "power_pct": int(power_pct),
        }
        logger.info(
            f"HeaterController boost: zone={zone_id} until={until.isoformat()} "
            f"power={power_pct}% duration={duration_s}s"
        )
        return {
            "zone_id":         zone_id,
            "boost_active":    True,
            "boost_until":     until.isoformat(),
            "boost_power_pct": int(power_pct),
            "seconds_remaining": duration_s,
        }

    def get_boost_state(self, zone_id: int) -> Dict:
        """Returns current boost state; auto-cleans expired entries."""
        info = self._boost.get(zone_id)
        if info is None:
            return {
                "zone_id":          zone_id,
                "boost_active":     False,
                "boost_until":      None,
                "boost_power_pct":  None,
                "seconds_remaining": 0,
            }
        now = datetime.now(timezone.utc)
        if info["until"] <= now:
            self._boost.pop(zone_id, None)
            return {
                "zone_id":          zone_id,
                "boost_active":     False,
                "boost_until":      None,
                "boost_power_pct":  None,
                "seconds_remaining": 0,
            }
        return {
            "zone_id":          zone_id,
            "boost_active":     True,
            "boost_until":      info["until"].isoformat(),
            "boost_power_pct":  int(info["power_pct"]),
            "seconds_remaining": int((info["until"] - now).total_seconds()),
        }

    def _boost_active_for_heater(self, h: Heater) -> Optional[int]:
        """If zone h.zone_id has an active boost, returns the override pct;
        else None. Auto-cleans expired entries. Pure helper — never mutates
        heater state.
        """
        info = self._boost.get(h.zone_id)
        if info is None:
            return None
        if info["until"] <= datetime.now(timezone.utc):
            self._boost.pop(h.zone_id, None)
            return None
        return int(info["power_pct"])

    async def _force_boost_publish(self, zone_id: int) -> None:
        """Push the boost power to ESP32 immediately, without waiting for
        the next telemetry-driven tick (which can be up to 5s away). Also
        updates each heater's last_power_pct so the 4s keepalive loop
        doesn't snap back to the pre-boost PID value.
        """
        info = self._boost.get(zone_id)
        if info is None:
            return
        now = datetime.now(timezone.utc)
        boost_pct = int(info["power_pct"])
        # Group by device so we publish one MQTT message per ESP32
        by_device: Dict[str, List[Heater]] = {}
        for h in self.heaters.values():
            if h.zone_id != zone_id or not h.enabled:
                continue
            by_device.setdefault(h.device_code, []).append(h)
        for code, hs in by_device.items():
            channels = {f"ch{h.channel}": boost_pct for h in hs}
            avg = int(sum(channels.values()) / max(len(channels), 1))
            max_sp = max(
                (h.pid.setpoint for h in hs if h.pid),
                default=DEFAULT_SETPOINT_C,
            )
            payload_out = {
                **channels,
                "power":    avg,
                "setpoint": round(max_sp, 2),
                "ts":       now.isoformat(),
                "boost":    True,
            }
            payload_out["cmd_id"] = cmd_ack_tracker.register_send(
                device_code=code, channel=0,
                zone_id=zone_id, heater_id=None,
                power_pct=avg, setpoint_c=max_sp,
                pid_input_c=None, source='boost',
            )
            topic = f"cfarm/brooder-{code}/power"
            try:
                mqtt_client.publish(topic, payload_out, qos=1)
            except Exception as e:
                logger.debug(f"HeaterController boost publish {code} failed: {e}")
            # Mirror last_power_pct so keepalive doesn't snap back; record
            # audit row so the operator sees source='boost' in the timeline.
            # v1.5.5: also mark _was_boosting so the next tick detects the
            # boost→PID transition and snaps (no slew ramp-down).
            for h in hs:
                h.last_power_pct = boost_pct
                h.last_published_at = now
                h._was_boosting = True
                h._was_standby = False
                h._was_manifest = False
                try:
                    await _record_power_change(
                        zone_id=h.zone_id, heater_id=h.id,
                        device_code=h.device_code, channel=h.channel,
                        power_pct=boost_pct,
                        setpoint_c=h.pid.setpoint if h.pid else None,
                        pid_input_c=None,
                        source='boost',
                        note='one-shot preheat boost',
                    )
                    h.last_power_pct_recorded = boost_pct
                except Exception as e:
                    logger.debug(f"boost audit insert failed: {e}")

    # ─── persistent low-power standby (chờ gà) ────────────────
    # Mirror of boost without auto-expiry. Default power 10% keeps the
    # heater-zone warm enough to prevent equipment freeze / condensation
    # but well below the brooding setpoint. Priority: boost > standby >
    # PID — when both standby and boost are set, boost wins; activating
    # one implicitly cancels the other.

    async def activate_standby(self, zone_id: int, enabled: bool,
                               power_pct: int) -> Dict:
        """Set or clear a zone-level standby.

        enabled=True  → override all enabled heaters in zone to power_pct
                        until cancelled or boost takes over.
        enabled=False → cancel standby; PID resumes on next tick.
        """
        if power_pct < 1 or power_pct > 100:
            raise ValueError("power_pct must be 1..100")
        if not enabled:
            was_active = self._standby.pop(zone_id, None) is not None
            if was_active:
                logger.info(f"HeaterController standby: zone={zone_id} cancelled")
            return {
                "zone_id":            zone_id,
                "standby_active":     False,
                "since":              None,
                "standby_power_pct":  None,
            }
        # standby supersedes boost (mutual exclusion)
        self._boost.pop(zone_id, None)
        now = datetime.now(timezone.utc)
        self._standby[zone_id] = {
            "since":     now,
            "power_pct": int(power_pct),
        }
        logger.info(
            f"HeaterController standby: zone={zone_id} power={power_pct}% "
            f"(cancelled any active boost)"
        )
        return {
            "zone_id":            zone_id,
            "standby_active":     True,
            "since":              now.isoformat(),
            "standby_power_pct":  int(power_pct),
        }

    def get_standby_state(self, zone_id: int) -> Dict:
        info = self._standby.get(zone_id)
        if info is None:
            return {
                "zone_id":            zone_id,
                "standby_active":     False,
                "since":              None,
                "standby_power_pct":  None,
            }
        return {
            "zone_id":            zone_id,
            "standby_active":     True,
            "since":              info["since"].isoformat(),
            "standby_power_pct":  int(info["power_pct"]),
        }

    def _standby_active_for_heater(self, h: Heater) -> Optional[int]:
        """If zone h.zone_id has an active standby, returns the override pct;
        else None. Pure helper — never mutates heater state.
        """
        info = self._standby.get(h.zone_id)
        if info is None:
            return None
        return int(info["power_pct"])

    # ── MANIFEST ─────────────────────────────────────────────────────
    #
    # Unlike boost and standby, activating MANIFEST does NOT cancel
    # anything and no other mode cancels it. The chain is
    #     boost > standby > MANIFEST > PLUS TIME
    # so boost and standby still win while they run, and MANIFEST resumes
    # on the tick after they release — with its state synced, so the
    # handover is not a snap.

    async def activate_manifest(self, zone_id: int, enabled: bool,
                                p_star_pct: Optional[float] = None,
                                *, updated_by: str = "operator") -> Dict:
        """Enable or disable MANIFEST for a zone.

        Enabling requires an anchor. If the caller supplies `p_star_pct`,
        that becomes the anchor (source='manual'). Otherwise the existing
        DB row is used, and if there is none this raises ValueError — the
        API turns that into a 400 with the reason spelled out. Running
        without a known balance point is exactly the failure MANIFEST was
        built to remove, so it is not a state the mode is allowed to enter.

        Disabling leaves the anchor row in place; re-enabling picks it back
        up rather than making the operator re-enter a number.
        """
        if not enabled:
            self._manifest.pop(zone_id, None)
            logger.info("MANIFEST disabled for zone %s", zone_id)
            return await self.get_manifest_state(zone_id)

        from src.iot import manifest_estimator as me

        setpoint = await me.zone_setpoint(zone_id)
        if p_star_pct is not None:
            p_star_pct = float(p_star_pct)
            if not (0.0 <= p_star_pct <= 100.0):
                raise ValueError("p_star_pct phải nằm trong khoảng 0-100")
            await me.set_anchor_manual(
                zone_id, p_star_pct, setpoint, by=updated_by,
                notes="đặt tay khi bật chế độ",
            )
        else:
            anchor = await me.get_anchor(zone_id)
            if anchor is None:
                raise ValueError(
                    "Zone chưa có điểm công suất cân bằng (P*). "
                    "Hãy nhập P* khi bật chế độ, hoặc đặt trước trong tab "
                    "MANIFEST — không có P* thì không bật được."
                )
            p_star_pct = float(anchor["p_star_pct"])
            # An anchor carried over from a different setpoint is a prior,
            # not a measurement. Say so in the notes rather than silently
            # controlling on it.
            if await me.is_stale(anchor, setpoint):
                logger.warning(
                    "MANIFEST: zone %s anchor was set at %s°C but the zone is "
                    "now at %s°C — P* is temperature-dependent, treat this "
                    "value as a starting point, not a measurement",
                    zone_id, anchor.get("setpoint_at_anchor"), setpoint,
                )

        self._manifest[zone_id] = {
            "since":       datetime.now(timezone.utc),
            "p_star_pct":  p_star_pct,
        }
        logger.info("MANIFEST enabled for zone %s at P*=%.1f%% by %s",
                    zone_id, p_star_pct, updated_by)
        return await self.get_manifest_state(zone_id)

    async def get_manifest_state(self, zone_id: int) -> Dict:
        """Full MANIFEST state for the zone: mode, anchor, and what the
        observer currently sees.

        `observed` is the temperature rate the observer last measured. It
        replaces the estimator's regression output, which read ~27 points
        high on zone 49 and drove the zone 1 °C above setpoint. The rate is
        the evidence behind the anchor rather than a rival number for it:
        ~0 °C/min means the anchor is holding, a persistent climb means it
        is too low and the observer is walking it up.
        """
        from src.iot import manifest_estimator as me

        info = self._manifest.get(zone_id)
        anchor = await me.get_anchor(zone_id)
        setpoint = await me.zone_setpoint(zone_id)
        stale = await me.is_stale(anchor, setpoint)
        observed = None
        if anchor is not None:
            rate = anchor.get("d_rate_c_min")
            if rate is not None:
                observed = {
                    "rate_c_min":  float(rate),
                    "measured_at": anchor["measured_at"],
                    "holding":     abs(float(rate)) < 0.02,
                }
        return {
            "zone_id":          zone_id,
            "manifest_active":  info is not None,
            "since":            info["since"].isoformat() if info else None,
            "p_star_pct":       float(anchor["p_star_pct"]) if anchor else None,
            "source":           anchor["source"] if anchor else None,
            "setpoint_at_anchor": anchor.get("setpoint_at_anchor") if anchor else None,
            "current_setpoint_c": setpoint,
            "stale_setpoint":   stale,
            "observed":         observed,
            "observer_owned":   bool(anchor) and anchor["source"] != "manual",
            "updated_at":       anchor.get("updated_at") if anchor else None,
            "notes":            anchor.get("notes") if anchor else None,
            "ambient":          self.ambient_state(),
        }

    def _manifest_active_for_heater(self, h: Heater) -> Optional[float]:
        """If zone h.zone_id has MANIFEST on, returns the anchor pct plus
        the ambient bias; else None. Pure helper — never mutates heater
        state.

        The anchor and the bias are kept apart by `_manifest_anchor_for_
        heater` because they answer different questions. This one answers
        "what does the controller dispatch from", which includes the
        feedforward; the other answers "what did the operator set", which
        does not. Mixing them is how an audit row ends up quoting a number
        the operator never chose and cannot recognise.
        """
        info = self._manifest.get(h.zone_id)
        if info is None:
            return None
        return float(info["p_star_pct"]) + self._ambient_bias_pct()

    def _manifest_anchor_for_heater(self, h: Heater) -> Optional[float]:
        """The anchor alone, with no ambient bias — the number the operator
        actually set. Used for audit notes so the timeline never quotes a
        feedforward-corrected value as though it were the anchor.
        """
        info = self._manifest.get(h.zone_id)
        if info is None:
            return None
        return float(info["p_star_pct"])

    def set_ambient(self, ambient: Optional[Dict]) -> None:
        """Publish the latest outdoor reading to the control loop.

        `None` is a normal value, not an error: the EV node may be dead,
        missing, or not yet installed. It means "no correction", which is
        the safe direction — the zone simply runs on its anchor alone.
        """
        self._ambient = ambient

    def _ambient_bias_pct(self) -> float:
        """Percent to add to every anchor this tick, or 0.0.

        Synchronous and database-free on purpose — it is called once per
        heater on the 4 s tick, and the 7-day reference average lives in
        the dict published by `set_ambient` rather than being queried
        here. The reference itself is only computed when the gain is
        non-zero; with the shipped gain of 0.0 the whole term collapses to
        zero before it looks at anything, and `P*_eff == P*_anchor`.
        """
        from src.iot.ambient_feedforward import compute_bias

        gain = float(_manifest_tuning().get("amb_gain_pct_per_c", 0.0))
        if not gain:
            return 0.0
        a = self._ambient
        if not a:
            return 0.0
        return compute_bias(
            a.get("temperature_c"), a.get("t_ref_c"), gain,
        )

    def ambient_state(self) -> Dict:
        """What the feedforward currently sees, for the UI. Carries the
        ambient reading even when the gain is 0, because the whole point
        of the disabled state is that the operator can watch what it would
        be acting on before switching it on.
        """
        a = self._ambient or {}
        return {
            "t_ambient_c":  a.get("temperature_c"),
            "stale":        bool(a.get("stale")),
            "age_seconds":  a.get("age_seconds"),
            "gain":         float(_manifest_tuning().get("amb_gain_pct_per_c", 0.0)),
            "offset_pct":   self._ambient_bias_pct(),
        }

    async def restore_manifest_from_db(self) -> None:
        """Re-arm MANIFEST for every zone that has an anchor, after restart.

        The anchor itself is durable — it is tuned over days and lives in
        `brooder_zone_anchor`. The flag saying "this zone is on MANIFEST"
        was not, so a server restart silently dropped every zone to PLUS
        TIME. That was deliberate at the time: the toggle was restored by
        nothing, and re-enabling silently would mean a restart could change
        dispatch without anyone asking.

        It is no longer a risk, and the reason is that P* is now a stored,
        operator-owned number rather than a fitted one. Restoring reproduces
        exactly what the operator configured before the restart; it cannot
        invent a control decision.

        `since` comes from the anchor's `updated_at`, NOT from now(). The
        field is shown in the UI as when the mode was turned on, and
        stamping it with the restart time would tell the operator the zone
        was enabled a moment ago when it has been holding for a week. That
        is why this does not simply call `activate_manifest()` — that
        function sets `since = now()` by construction, which is right when
        an operator presses the button and wrong here.
        """
        if not db.pool:
            return
        rows = await db.fetch(
            "SELECT zone_id, p_star_pct, updated_at "
            "FROM brooder_zone_anchor ORDER BY zone_id"
        )
        for r in rows:
            zid = int(r["zone_id"])
            since = r["updated_at"]
            if not isinstance(since, datetime):
                since = datetime.now(timezone.utc)
            elif since.tzinfo is None:
                since = since.replace(tzinfo=timezone.utc)
            self._manifest[zid] = {
                "since": since,
                "p_star_pct": float(r["p_star_pct"]),
            }
            logger.info("MANIFEST restored for zone %s at P*=%.1f%% "
                        "(since %s)", zid, float(r["p_star_pct"]),
                        since.isoformat())
        if rows:
            logger.info("MANIFEST restored for %d zone(s) from "
                        "brooder_zone_anchor", len(rows))

    def manifest_active_for_zone(self, zone_id: int) -> bool:
        """Whether MANIFEST is currently on for a zone.

        Used by the observer, which tunes the anchor only while MANIFEST
        actually owns the zone — otherwise it would walk a number that
        nothing is acting on, chasing a temperature that the anchor is not
        responsible for.
        """
        return zone_id in self._manifest

    def set_manifest_anchor(self, zone_id: int, p_star_pct: float) -> None:
        """Push a newly tuned anchor into the live controller state.

        Without this the observer tunes the row in brooder_zone_anchor, the UI
        shows the number moving, and the control loop keeps dispatching the
        value captured when MANIFEST was switched on — forever. The anchor is
        read per call from `_manifest_active_for_heater`, which reads this
        dict, so a row edit alone is invisible to the loop.
        """
        info = self._manifest.get(zone_id)
        if info is None:
            return
        old = info.get("p_star_pct")
        info["p_star_pct"] = float(p_star_pct)
        if old is not None and abs(float(old) - float(p_star_pct)) > 1e-9:
            logger.info("MANIFEST zone %s: anchor %.1f%% -> %.1f%% (observer)",
                        zone_id, float(old), float(p_star_pct))

    async def _force_standby_publish(self, zone_id: int) -> None:
        """Push the standby power to ESP32 immediately. Also updates each
        heater's last_power_pct so the 4s keepalive loop doesn't snap back
        to the pre-standby PID value.
        """
        info = self._standby.get(zone_id)
        if info is None:
            return
        now = datetime.now(timezone.utc)
        standby_pct = int(info["power_pct"])
        by_device: Dict[str, List[Heater]] = {}
        for h in self.heaters.values():
            if h.zone_id != zone_id or not h.enabled:
                continue
            by_device.setdefault(h.device_code, []).append(h)
        for code, hs in by_device.items():
            channels = {f"ch{h.channel}": standby_pct for h in hs}
            avg = int(sum(channels.values()) / max(len(channels), 1))
            max_sp = max(
                (h.pid.setpoint for h in hs if h.pid),
                default=DEFAULT_SETPOINT_C,
            )
            payload_out = {
                **channels,
                "power":    avg,
                "setpoint": round(max_sp, 2),
                "ts":       now.isoformat(),
                "standby":  True,
            }
            payload_out["cmd_id"] = cmd_ack_tracker.register_send(
                device_code=code, channel=0,
                zone_id=zone_id, heater_id=None,
                power_pct=avg, setpoint_c=max_sp,
                pid_input_c=None, source='standby',
            )
            topic = f"cfarm/brooder-{code}/power"
            try:
                mqtt_client.publish(topic, payload_out, qos=1)
            except Exception as e:
                logger.debug(f"HeaterController standby publish {code} failed: {e}")
            for h in hs:
                h.last_power_pct = standby_pct
                h.last_published_at = now
                # v1.5.5: mark so the next tick detects standby→PID transition
                # and snaps (no slew ramp-up from standby_pct to PID target).
                h._was_standby = True
                h._was_boosting = False
                h._was_manifest = False
                try:
                    await _record_power_change(
                        zone_id=h.zone_id, heater_id=h.id,
                        device_code=h.device_code, channel=h.channel,
                        power_pct=standby_pct,
                        setpoint_c=h.pid.setpoint if h.pid else None,
                        pid_input_c=None,
                        source='standby',
                        note='chờ gà - low-power standby',
                    )
                    h.last_power_pct_recorded = standby_pct
                except Exception as e:
                    logger.debug(f"standby audit insert failed: {e}")

    # ── PLUS TIME — always on (2026-09-30) ──────────────────────────
    # Operator decision: PLUS TIME (IncrementalInverterController) is the
    # ONLY temperature controller for zone heaters. The positional PID that
    # used to be the default was removed from _tick_device_heaters — it saw-
    # toothed ±23%/tick because of PID_MIN_STEP_PCT=23, which on zone 49
    # drove 6%↔29% every 5s and never settled.
    #
    # Boost (preheat) and standby (chờ gà) remain as overrides on top of it.
    #
    # activate_plus_time() is kept as a no-op for API compatibility: the
    # detail page still POSTs the toggle, and the old endpoint is referenced
    # from static/js/api.js. It now just reports the fixed always-on state.
    async def activate_plus_time(self, zone_id: int, enabled: bool) -> Dict:
        """No-op retained for API compatibility.

        `enabled` is ignored. PLUS TIME is always active for zone heaters, so
        there is nothing to toggle and no state that a server restart can
        lose. Returns the fixed state so existing callers keep working.
        """
        if not enabled:
            logger.info(
                f"HeaterController plus_time: zone={zone_id} disable request "
                f"ignored — PLUS TIME is the default controller (2026-09-30)"
            )
        t = _plus_time_tuning()
        return {
            "zone_id":        zone_id,
            "plus_time_active": True,
            "since":          None,
            "note":           "PLUS TIME is always on; boost and chờ gà override it",
            "tuning": {
                "kp": t["kp"], "ki": t["ki"], "kd": t["kd"],
                "t_band_c": t["t_band_c"], "t_over_c": t["t_over_c"],
                "descent_scale": t["descent_scale"],
            },
        }

    def get_plus_time_state(self, zone_id: int) -> Dict:
        t = _plus_time_tuning()
        return {
            "zone_id":        zone_id,
            "plus_time_active": True,
            "since":          None,
            "note":           "PLUS TIME is always on; boost and chờ gà override it",
            "tuning": {
                "kp": t["kp"], "ki": t["ki"], "kd": t["kd"],
                "t_band_c": t["t_band_c"], "t_over_c": t["t_over_c"],
                "descent_scale": t["descent_scale"],
            },
        }

    def _plus_time_active_for_heater(self, h: Heater) -> bool:
        """Always True — PLUS TIME owns every non-override tick. Kept as a
        method so call sites read clearly and so a future per-zone opt-out
        has an obvious home. Pure helper, never mutates heater state.
        """
        return True

    async def _sweep_test_assignments(self) -> None:
        """Mirror BrooderController._sweep_test_assignments — auto-expire
        stale test assignments so the next profile resolve sees the cleared
        state.
        """
        try:
            rows = await db.fetch(
                """
                UPDATE brooder_profile_test_assignments
                SET cleared_at = NOW(), cleared_reason = 'auto_expired'
                WHERE cleared_at IS NULL AND expires_at <= NOW()
                RETURNING id
                """
            )
        except Exception as e:
            logger.debug(f"HeaterController test sweeper query failed: {e}")
            return
        if rows:
            self._profile_cache_dirty = True
            logger.info(
                f"HeaterController test sweeper: auto-expired {len(rows)} assignment(s)"
            )

    async def _refresh_heater_profile_caches(self) -> None:
        """Resolve the zone-level profile once per periodic tick (the
        zone's primary cycle resolution is already done by ZoneController
        in _refresh_profile_caches; we just mirror it). Then mirror it
        into each heater's profile_cache.
        """
        try:
            await self._refresh_member_nodes()
            # Mirror zone profile_cache into heater profile_cache. Cheaper
            # to reuse ZoneController's existing resolution than to redo
            # the same DB lookup per heater.
            for zid, z in zone_controller.zones.items():
                self._zone_profile_cache[zid] = z.profile_cache
                self._zone_profile_cache_date[zid] = z.profile_cache_cycle_date
                self._zone_profile_cache_night[zid] = z.profile_cache_night_flag
            for h in self.heaters.values():
                # Only mirror when our heater doesn't have a manual override
                # — manual_setpoint always wins.
                if h.manual_setpoint is not None:
                    continue
                cache = self._zone_profile_cache.get(h.zone_id)
                if cache is None:
                    h.profile_cache = None
                    h.profile_cache_cycle_date = None
                    h.profile_cache_night_flag = None
                    continue
                # Skip when the zone's cache hasn't moved (date/night bool)
                if (h.profile_cache is not None
                        and h.profile_cache is cache
                        and h.profile_cache_cycle_date == self._zone_profile_cache_date.get(h.zone_id)
                        and h.profile_cache_night_flag == self._zone_profile_cache_night.get(h.zone_id)
                        and not self._profile_cache_dirty):
                    continue
                h.profile_cache = cache
                h.profile_cache_cycle_date = self._zone_profile_cache_date.get(h.zone_id)
                h.profile_cache_night_flag = self._zone_profile_cache_night.get(h.zone_id)
                h.update_pid_setpoint()
            self._profile_cache_dirty = False
        except Exception as e:
            logger.warning(f"HeaterController: profile refresh failed: {e}")

    # ─── public API (for routes / dashboard) ───────────────

    def get_heater(self, heater_id: int) -> Optional[dict]:
        h = self.heaters.get(heater_id)
        return h.to_dict() if h else None

    def list_heaters(self, zone_id: Optional[int] = None) -> List[dict]:
        out = []
        for h in self.heaters.values():
            if zone_id is not None and h.zone_id != zone_id:
                continue
            out.append(h.to_dict())
        return out

    async def set_heater_setpoint(self, heater_id: int,
                                   setpoint: Optional[float],
                                   note: Optional[str] = None) -> dict:
        """Set/clear manual_setpoint override on a single heater.

        None → clear override (back to auto day-age / profile).
        Float → lock to that °C.

        Audit logged to heater_setpoint_history + brooder_power_history.
        Retained /setpoint topic re-published (single value = average
        across the device's heaters for firmware compat).
        """
        h = self.heaters.get(heater_id)
        if h is None:
            raise ValueError(f"Unknown heater: {heater_id}")
        old_setpoint = h.manual_setpoint
        h.manual_setpoint = setpoint
        h.update_pid_setpoint()
        effective = h.pid.setpoint

        await db.execute(
            "UPDATE brooder_heaters SET manual_setpoint = $1, "
            "updated_at = NOW() WHERE id = $2",
            setpoint, heater_id,
        )

        # Audit — heater_setpoint_history
        try:
            await db.execute(
                """
                INSERT INTO heater_setpoint_history
                    (heater_id, manual_setpoint, effective_setpoint, source, note)
                VALUES ($1, $2, $3, 'manual', $4)
                """,
                heater_id, setpoint, effective, note,
            )
        except Exception as e:
            logger.debug(f"Heater {heater_id}: audit write failed: {e}")

        # Republish retained /setpoint to the device (average across this
        # device's heaters, so the firmware's NVS-cached setpoint stays
        # representative for the failsafe path).
        try:
            await self._republish_setpoint_for_device(h.device_code)
        except Exception as e:
            logger.warning(f"Heater {heater_id}: setpoint republish failed: {e}")

        # Power-history audit
        await _record_power_change(
            zone_id=h.zone_id, heater_id=h.id,
            device_code=h.device_code, channel=h.channel,
            power_pct=h.last_power_pct or 0,
            setpoint_c=setpoint,
            pid_input_c=None,
            source='heater_setpoint_change',
            note=f"heater override: {old_setpoint} → {setpoint}"
                 + (f" ({note})" if note else ""),
        )
        logger.info(f"Heater {heater_id} ({h.device_code}/ch{h.channel}): "
                    f"manual override → {setpoint if setpoint is not None else 'auto'} "
                    f"(effective {effective:.2f}°C)")
        return h.to_dict()

    async def set_heater_fallback_delta(self, heater_id: int,
                                          delta: float) -> dict:
        """Update Tier-2 fallback delta for a single heater."""
        h = self.heaters.get(heater_id)
        if h is None:
            raise ValueError(f"Unknown heater: {heater_id}")
        h.fallback_delta_c = float(delta)
        await db.execute(
            "UPDATE brooder_heaters SET fallback_delta_c = $1, "
            "updated_at = NOW() WHERE id = $2",
            float(delta), heater_id,
        )
        # Republish retained setpoint so firmware's NVS-cached delta updates
        try:
            await self._republish_setpoint_for_device(h.device_code)
        except Exception as e:
            logger.warning(f"Heater {heater_id}: delta republish failed: {e}")
        return h.to_dict()

    async def get_heater_setpoint_history(self, heater_id: int,
                                            limit: int = 50) -> List[dict]:
        """Recent manual override changes for this heater (audit + UI)."""
        rows = await db.fetch(
            """
            SELECT id, manual_setpoint, effective_setpoint, source, note, created_at
            FROM heater_setpoint_history
            WHERE heater_id = $1
            ORDER BY created_at DESC
            LIMIT $2
            """,
            heater_id, limit,
        )
        out = []
        for r in rows:
            d = dict(r)
            d["created_at"] = d["created_at"].isoformat() if d.get("created_at") else None
            out.append(d)
        return out

    async def _republish_setpoint_for_device(self, device_code: str) -> None:
        """Republish the retained /setpoint for one ESP. Computes the
        MAX setpoint across all heaters on the device (not average) so
        the firmware's NVS reference governs the warmest profile target
        — v1.4.2 (server bug 6) correction; previously a per-heater
        manual_setpoint at 24°C dragging the device average down to
        27.5°C made the firmware failsafe converge to the wrong floor.
        """
        heaters = self.heaters_by_device.get(device_code) or []
        if not heaters:
            return
        setpoints = [h.pid.setpoint for h in heaters if h.pid is not None]
        avg_sp = max(setpoints) if setpoints else DEFAULT_SETPOINT_C
        # Use the zone's profile_cache + fallback_delta_c as representative
        # for the firmware payload (firmware cares about max_safe +
        # fallback_delta_c, not per-heater overrides). Delta stays averaged
        # — each heater applies its own delta independently in Tier-2.
        zone = zone_controller.zones.get(heaters[0].zone_id)
        profile_cache = zone.profile_cache if zone else None
        avg_delta = (
            sum(h.fallback_delta_c for h in heaters) / len(heaters)
            if heaters else 0.0
        )
        payload = build_setpoint_payload(
            avg_sp,
            manual_override=any(h.manual_setpoint is not None for h in heaters),
            fallback_delta_c=avg_delta,
        )
        if profile_cache is not None:
            payload["profile_code"] = profile_cache.profile_code
        topic = f"cfarm/brooder-{device_code}/setpoint"
        mqtt_client.publish(topic, payload, qos=1, retain=True)


# ============================================================
# Module-level singleton (HeaterController)
# ============================================================

heater_controller = HeaterController()