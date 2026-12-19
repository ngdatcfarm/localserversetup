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
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Dict, List, Tuple

from src.iot.inverter_temp_controller import InverterTempController as PID  # noqa: F811  legacy alias
from src.iot.inverter_temp_controller import IncrementalInverterController  # 2026-09-29: PLUS TIME mode
from src.iot.inverter_temp_controller import ManifestController  # 2026-10-01: MANIFEST mode
from src.iot.thermal_model import (  # 2026-12-06: S2 knowledge layer
    ZoneModelFit,
    fit_zone_model,
    classify_env,
    FIT_LOOKBACK_DAYS,
)
from src.iot.thermal_controller import ThermalController  # 2026-12-06: S3 unified law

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


# ── F9 (2026-12-06): honest actuator log ──────────────────────────────
# brooder_actuator_log answers the question brooder_power_history never
# could: "what did the SERVER actually SEND, and did the firmware
# actually APPLY it?" — per heater, with the PID input that produced the
# command (the old single register_send per device publish recorded only
# the FIRST heater's input: 0 of 224k power_history rows had a useful
# per-heater pid_input_c). cmd_ack round-trips resolve 'sent' rows in
# place instead of appending new power_history rows (migration 124
# deleted the 215k cmd_ack garbage rows that were pure write-amplified
# noise). See scripts/124_actuator_log.sql.

async def _record_actuator_cmd(
    *,
    cmd_id: int,
    zone_id: Optional[int],
    heater_id: Optional[int],
    device_code: str,
    channel: int,
    p_sent_pct: int,
    setpoint_c: Optional[float],
    pid_input_c: Optional[float],
    mode: str,
    note: Optional[str] = None,
) -> None:
    """Append one 'sent' row to brooder_actuator_log. Best-effort."""
    try:
        await db.execute(
            """
            INSERT INTO brooder_actuator_log
                (cmd_id, zone_id, heater_id, device_code, channel,
                 p_sent_pct, setpoint_c, pid_input_c, mode, ack_status, note)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,'sent',$10)
            """,
            cmd_id, zone_id, heater_id, device_code, channel,
            p_sent_pct, setpoint_c, pid_input_c, mode, note,
        )
    except Exception as e:
        logger.debug(f"brooder_actuator_log insert skipped: {e}")


async def _resolve_actuator_cmd(
    cmd_id: int,
    ack_status: str,
    *,
    p_ack_pct: Optional[int] = None,
    latency_ms: Optional[float] = None,
    note: Optional[str] = None,
) -> None:
    """Resolve every 'sent' row of a cmd_id (acked | timeout). Best-effort."""
    try:
        await db.execute(
            """
            UPDATE brooder_actuator_log
               SET ack_status = $2,
                   p_ack_pct  = COALESCE($3, p_ack_pct),
                   latency_ms = COALESCE($4, latency_ms),
                   note       = CASE
                       WHEN $5::text IS NULL THEN note
                       WHEN note IS NULL OR note = '' THEN $5
                       ELSE note || '; ' || $5
                   END
             WHERE cmd_id = $1 AND ack_status = 'sent'
            """,
            cmd_id, ack_status, p_ack_pct, latency_ms, note,
        )
    except Exception as e:
        logger.debug(f"brooder_actuator_log resolve skipped: {e}")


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
        "sent_at", "heater_ids",
    )
    def __init__(self, *, cmd_id, device_code, channel, zone_id, heater_id,
                 power_pct, setpoint_c, pid_input_c, source, note, sent_at,
                 heater_ids=None):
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
        # F9: heaters covered by this one /power message — each got its
        # own brooder_actuator_log row sharing the cmd_id; the ack
        # resolves them together.
        self.heater_ids = list(heater_ids) if heater_ids else []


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
                       note: Optional[str] = None,
                       heater_rows: Optional[List[dict]] = None) -> int:
        """Allocate next monotonic cmd_id, record in-flight metadata.

        Caller MUST publish payload with the returned cmd_id. If the
        corresponding ack doesn't arrive within CMD_ACK_TIMEOUT_S, the
        sweep loop marks the actuator_log rows 'timeout'.

        F9: one brooder_actuator_log 'sent' row is written per heater
        covered by this command. `heater_rows` is a list of dicts
        {heater_id, channel, power_pct, pid_input_c} — the per-heater
        truth of a multi-channel /power payload. Without it, a single
        fallback row is written from the aggregate kwargs when they
        name a real channel (single-ESP path); a channel=0 aggregate
        with no rows logs nothing.
        """
        with self._lock:
            self._next_cmd_id += 1
            cid = self._next_cmd_id
            if heater_rows is not None:
                rows = heater_rows
            elif heater_id is not None or channel:
                rows = [{"heater_id": heater_id, "channel": channel,
                         "power_pct": power_pct, "pid_input_c": pid_input_c}]
            else:
                rows = []
            self._pending[cid] = _PendingCmd(
                cmd_id=cid, device_code=device_code, channel=channel,
                zone_id=zone_id, heater_id=heater_id,
                power_pct=power_pct, setpoint_c=setpoint_c,
                pid_input_c=pid_input_c, source=source,
                note=note or "", sent_at=datetime.now(timezone.utc),
                heater_ids=[r["heater_id"] for r in rows
                            if r.get("heater_id") is not None],
            )
        for r in rows:
            mqtt_client.schedule_coroutine(_record_actuator_cmd(
                cmd_id=cid, zone_id=zone_id,
                heater_id=r.get("heater_id"),
                device_code=device_code,
                channel=r.get("channel", channel),
                p_sent_pct=int(r.get("power_pct", power_pct)),
                setpoint_c=setpoint_c,
                pid_input_c=r.get("pid_input_c"),
                mode=source, note=note,
            ))
        return cid

    def mark_acked(self, cmd_id: int,
                   applied_pct: Optional[float] = None) -> Optional[_PendingCmd]:
        """Resolve an ack. Returns the pending entry (and removes it) or
        None if cmd_id was unknown / already acked. Resolves the
        actuator_log rows on the asyncio loop (this is called from the
        MQTT IO thread, not async).

        F9: was an INSERT into brooder_power_history (source='cmd_ack') —
        215k write-amplified rows that duplicated the original command.
        Now an UPDATE of the matching 'sent' actuator_log rows: same
        information (p_ack + latency), zero spam."""
        with self._lock:
            entry = self._pending.pop(cmd_id, None)
        if entry is None:
            return None
        latency_ms = (datetime.now(timezone.utc) - entry.sent_at).total_seconds() * 1000
        # Schedule resolve on the captured asyncio loop. Best-effort — if
        # the loop has been torn down the update is dropped (not critical).
        mqtt_client.schedule_coroutine(_resolve_actuator_cmd(
            cmd_id, 'acked',
            p_ack_pct=(int(applied_pct) if applied_pct is not None
                       else entry.power_pct),
            latency_ms=latency_ms,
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
            entry = self.mark_acked(
                int(cmd_id), applied_pct=payload.get('applied_pct'))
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
            # F9: resolve the actuator_log rows in place (ack_status =
            # 'timeout') instead of appending cmd_ack_timeout rows to
            # brooder_power_history. Keepalive commands resolve silently —
            # an unanswered keepalive only matters when telemetry stops
            # too, which the staleness detector already catches.
            await _resolve_actuator_cmd(
                entry.cmd_id, 'timeout',
                note=f"no ack in {CMD_ACK_TIMEOUT_S:.0f}s",
            )
            if entry.source == 'keepalive':
                continue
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

# Operator spec 2026-12-05: a HUMAN override may only sit inside 28–35 °C.
# "Không muốn nó quá 35 °C và nó không thể dưới 28 °C." The automatic
# cascade (profile / day-age) is deliberately NOT bounded below — week 4+
# stages legitimately reach 22 °C, and force-majeure weather moves go
# through the profile path, not manual_setpoint. Enforced at three layers:
# Pydantic (422), service clamp below, DB check constraint (migration 122).
MANUAL_SP_MIN_C       = 28.0
MANUAL_SP_MAX_C       = 35.0
TELEMETRY_STALE_S     = 120    # Mark node as stale after 2 minutes no data
SENSOR_TYPE_CODE      = "brooder_temp"   # entry in sensor_types table
SENSOR_TYPE_POWER_CODE = "brooder_power"  # actuator output stream (%)


def clamp_manual_setpoint(value: Optional[float]) -> Optional[float]:
    """Force a manual override into [MANUAL_SP_MIN_C, MANUAL_SP_MAX_C].

    None passes through (None = clear override, back to auto). Silent on
    purpose: current_setpoint() calls this every telemetry tick (2-4 s),
    so logging belongs to the write paths, which compare before/after
    themselves. Defense-in-depth: a stale out-of-range value already in
    the DB (e.g. the 22 °C wizard-test rows, cleared by migration 122)
    can never steer a PID even for one tick.
    """
    if value is None:
        return None
    v = float(value)
    if v < MANUAL_SP_MIN_C:
        return MANUAL_SP_MIN_C
    if v > MANUAL_SP_MAX_C:
        return MANUAL_SP_MAX_C
    return v


def _validated_manual_setpoint(value: Optional[float],
                               target: str) -> Optional[float]:
    """clamp_manual_setpoint + audit log when a write request is clamped.

    Used by the write paths only (set_manual_setpoint / set_zone_setpoint /
    set_heater_setpoint) — the persisted + in-memory value is always the
    clamped one, so the read-side clamp stays a no-op in normal operation.
    """
    clamped = clamp_manual_setpoint(value)
    if value is not None and clamped != float(value):
        logger.warning(
            f"manual_setpoint for {target}: {value} °C clamped to "
            f"{clamped} °C (operator band {MANUAL_SP_MIN_C}–{MANUAL_SP_MAX_C})"
        )
    return clamped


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
    # F2 (2026-12-06): 12.0 → 1.5. A 12% floor quantized every micro-move
    # into a full ±12% slam (promote-ran-after-cap bug, see
    # inverter_temp_controller) — the controller could never hold a middle
    # power level. 1.5 is the honest thermal deadwood floor; the slew cap
    # (max_delta_per_cycle) is now the binding limit.
    "descent_scale": 2.0, "min_step_pct": 1.5,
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
    "descent_scale": (1.0, 5.0), "min_step_pct": (0.0, 5.0),
}

# Module-level cache. Populated at server startup by
# load_plus_time_tuning_from_db() and refreshed in-place by
# update_plus_time_tuning(). Reads on every compute_power_plus_time call
# are dict-get — safe under CPython GIL (single-bytecode assignment).
_plus_time_tuning_cache: Dict[str, float] = {}


async def _seed_singleton_tuning(table: str,
                                 defaults: Dict[str, float]) -> None:
    """INSERT a defaults row into a singleton tuning table (id=1).

    F7 (2026-12-06): the old seed built the column list as
    ``f"{k}={v}"`` — `INSERT INTO t (id, kp=14.0, ki=0.03, ...) VALUES (1)`
    — which is invalid SQL and always raised, so first-run seeding NEVER
    worked and the tuning silently lived only in the module cache until a
    restart re-read defaults. This is the real parameterized version,
    mirroring update_plus_time_tuning's INSERT pattern (only the DEFAULTS
    keys are listed — unknown extra columns keep their DB defaults).

    `table` is a module-internal constant, never user input.
    """
    cols = list(defaults.keys())
    placeholders = ", ".join(f"${i+2}" for i in range(len(cols)))
    await db.execute(
        f"INSERT INTO {table} (id, {', '.join(cols)}) "
        f"VALUES (1, {placeholders}) ON CONFLICT (id) DO NOTHING",
        *defaults.values(),
    )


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
        # F7: was a broken `k=v` column-list f-string (invalid SQL, always
        # raised) — replaced with the parameterized helper.
        try:
            await _seed_singleton_tuning(
                "brooder_plus_time_tuning", PLUS_TIME_TUNING_DEFAULTS)
        except Exception as e:
            logger.warning("PLUS TIME tuning seed INSERT failed "
                           "(table missing?): %s", e)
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
    # F6 (2026-12-06): over-temp latch release hysteresis, exposed to
    # tuning. ManifestController already ships this constructor arg
    # (default 0.3) but it was never in the tuning dict — so the latch
    # could not be widened from the UI. Measured need: the two probes of
    # one device disagree by 0.5–2.4 °C, and a 0.3 release band gave z49
    # 104 latch cuts in 10.7 h. Bounds mirror the Pydantic request.
    "t_over_release_c": 0.3,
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
    "t_over_release_c": (0.0, 2.0),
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
        # F7: was the same broken `k=v` column-list f-string as PLUS TIME.
        try:
            await _seed_singleton_tuning(
                "brooder_manifest_tuning", MANIFEST_TUNING_DEFAULTS)
        except Exception as e:
            logger.warning("MANIFEST tuning seed INSERT failed "
                           "(table missing?): %s", e)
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


# ── THERMAL tuning (S3, 2026-12-06) ─────────────────────────────────────
# Same singleton-row + module-cache shape as PLUS TIME / MANIFEST. Keys and
# defaults MUST match ThermalController.DEFAULTS and migration 126 — the
# controller imports nothing from here; the service passes these values as
# constructor overrides, and a drift between the three would silently
# change the control law after a restart.

THERMAL_TUNING_DEFAULTS: Dict[str, float] = {
    "kp": 2.5,                    # %/°C proportional trim
    "ki": 0.8,                    # %/°C·MINUTE — dt on wall clock
    "deadband_c": 0.15,           # inside band: HOLD P_ff, no bogus push
    "i_min": -20.0,
    "i_max": 20.0,
    "fast_err_c": 0.4,            # two-tier slew split
    "fast_step_pct": 10.0,
    "slow_step_pct": 1.5,
    "u_min": 0.0,
    "u_max": 95.0,                # same ceiling as manifest max_output
    "t_over_c": 0.5,              # over-temp latch trigger (sp + this)
    "t_over_release_c": 0.3,      # release back-off below the trigger
    "max_dt_s": 120.0,            # telemetry-stall guard on the integral
}

THERMAL_TUNING_BOUNDS: Dict[str, Tuple[float, float]] = {
    "kp": (0.0, 50.0),
    "ki": (0.0, 10.0),
    "deadband_c": (0.0, 2.0),
    "i_min": (-50.0, 0.0),
    "i_max": (0.0, 50.0),
    "fast_err_c": (0.0, 5.0),
    "fast_step_pct": (0.0, 100.0),
    "slow_step_pct": (0.0, 100.0),
    "u_min": (0.0, 100.0),
    "u_max": (0.0, 100.0),
    "t_over_c": (0.0, 5.0),
    "t_over_release_c": (0.0, 2.0),
    "max_dt_s": (10.0, 600.0),
}

_thermal_tuning_cache: Dict[str, float] = {}


def _thermal_tuning() -> Dict[str, float]:
    """Current THERMAL tuning (cached copy; safe to mutate the result)."""
    if not _thermal_tuning_cache:
        return dict(THERMAL_TUNING_DEFAULTS)
    return dict(_thermal_tuning_cache)


async def load_thermal_tuning_from_db() -> Dict[str, float]:
    """Load the brooder_thermal_tuning singleton into the module cache.
    Same first-run seed safety as PLUS TIME / MANIFEST (F7 pattern)."""
    global _thermal_tuning_cache
    row = await db.fetchrow("SELECT * FROM brooder_thermal_tuning WHERE id = 1")
    if row is None:
        try:
            await _seed_singleton_tuning(
                "brooder_thermal_tuning", THERMAL_TUNING_DEFAULTS)
        except Exception as e:
            logger.warning("THERMAL tuning seed INSERT failed "
                           "(table missing — migration 126?): %s", e)
            _thermal_tuning_cache = dict(THERMAL_TUNING_DEFAULTS)
            return _thermal_tuning_cache
        row = await db.fetchrow("SELECT * FROM brooder_thermal_tuning WHERE id = 1")
    _thermal_tuning_cache = (
        {k: float(v) for k, v in dict(row).items()
         if k in THERMAL_TUNING_DEFAULTS}
        if row is not None else dict(THERMAL_TUNING_DEFAULTS)
    )
    logger.info(
        "THERMAL tuning loaded: kp=%s ki=%s deadband=%s I=[%s,%s] "
        "slew=%s/%s (over %s°C) u=[%s,%s] latch=+%s/-%s",
        *(_thermal_tuning_cache.get(k) for k in
          ("kp", "ki", "deadband_c", "i_min", "i_max",
           "slow_step_pct", "fast_step_pct", "fast_err_c",
           "u_min", "u_max", "t_over_c", "t_over_release_c")),
    )
    return _thermal_tuning_cache


async def update_thermal_tuning(new_values: Dict[str, float],
                                updated_by: str = "") -> Dict[str, float]:
    """Persist a partial THERMAL tuning update and refresh the cache.
    Heater.compute_power_thermal recreates controllers on the hash change —
    live state is never mutated mid-run (same rule as manifest/plus-time)."""
    global _thermal_tuning_cache
    merged = (dict(_thermal_tuning_cache) if _thermal_tuning_cache
              else dict(THERMAL_TUNING_DEFAULTS))
    for k, v in new_values.items():
        if k not in THERMAL_TUNING_BOUNDS:
            raise ValueError(f"Unknown THERMAL tuning field: {k}")
        lo, hi = THERMAL_TUNING_BOUNDS[k]
        if not (lo <= float(v) <= hi):
            raise ValueError(f"{k}={v} out of range [{lo}, {hi}]")
        merged[k] = float(v)
    if merged["i_min"] > merged["i_max"]:
        raise ValueError(f"i_min={merged['i_min']} > i_max={merged['i_max']}")
    cols = list(merged.keys())
    placeholders = ", ".join(f"${i+1}" for i in range(len(cols)))
    update_set = ", ".join(f"{k}=EXCLUDED.{k}" for k in cols)
    await db.execute(
        f"INSERT INTO brooder_thermal_tuning "
        f"(id, {', '.join(cols)}, updated_at) "
        f"VALUES (1, {placeholders}, NOW()) "
        f"ON CONFLICT (id) DO UPDATE SET "
        f"{update_set}, updated_at=NOW()",
        *list(merged.values()),
    )
    _thermal_tuning_cache = merged
    logger.info("THERMAL tuning updated by %s: %s",
                updated_by or "anonymous",
                ", ".join(f"{k}={v}" for k, v in new_values.items()))
    return _thermal_tuning_cache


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

# ─── S4 (2026-12-06): boost envelope + deadman ────────────────────
# Operator decision: boost may now run up to 4h, or "continuous" — in
# which case until = now + BOOST_CONTINUOUS_BACKSTOP_S as a HARD backstop
# and a deadman watches the operator's ack instead of the clock:
# 45′ without ack → push reminder, 90′ without ack → auto-clear + push.
# The deadman exists because a forgotten continuous boost is exactly the
# "chết im lặng" pattern: high power, no owner, no alarm.
BOOST_MAX_DURATION_S = 12 * 3600         # 43200 — API upper bound (2026-12-15: 4h → 12h)
BOOST_CONTINUOUS_BACKSTOP_S = 4 * 3600   # until_at even when "continuous" — giữ 4h
DEADMAN_TICK_S = 30                      # loop period
DEADMAN_REMIND_S = 45 * 60               # push after this long unacked
DEADMAN_AUTOOFF_S = 90 * 60              # auto-clear after this long unacked

# ─── S2 (2026-12-06): knowledge-layer job cadence ───────────────────
ENV_CLASSIFY_INTERVAL_S = 90             # verdict refresh — S7 (08/12): 5'→90s.
                                         # Chậm nhất chuỗi điều khiển; env_hot/
                                         # capacity_gap đóng băng I nên verdict
                                         # cũ 5' = tới 5' windup trước khi PID
                                         # kịp đổi hành vi. Chi phí: 1 query/zone.
ENV_CLASSIFY_FIRST_DELAY_S = 30          # first pass shortly after start
MODEL_FIT_HOUR_VN = 3                    # nightly fit at 03:17 VN (off-peak)
MODEL_FIT_MIN_VN = 17
TEST_MODE_MIN_S = 60
TEST_MODE_MAX_S = 4 * 3600               # same 4h envelope as boost


def evaluate_boost_deadman(info: Dict, now: datetime) -> Optional[str]:
    """Pure deadman verdict for one boost entry (clock injected — testable).

    Returns 'remind' | 'auto_off' | None. Only continuous boosts carry a
    deadman; the clock base is the last ack (falling back to activation),
    so `ack_boost()` literally "resets the đồng hồ".
    """
    if not info.get("continuous"):
        return None
    base = info.get("ack_at") or info.get("started_at") or info.get("until")
    if base is None:
        return None
    age = (now - base).total_seconds()
    if age >= DEADMAN_AUTOOFF_S:
        return "auto_off"
    if age >= DEADMAN_REMIND_S and info.get("reminded_at") is None:
        return "remind"
    return None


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
            return clamp_manual_setpoint(self.manual_setpoint)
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
        setpoint = _validated_manual_setpoint(setpoint, f"node {device_code}")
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
        manual_setpoint = _validated_manual_setpoint(
            manual_setpoint, f"node {device_code} (register)")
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
    # F4 (2026-12-06): Optional — default 0 defeated the keepalive gate
    # `last_power_pct is None` forever, so after a restart the server
    # blasted 0% to the ESP before any telemetry arrived (the "keepalive
    # p_sent=0" garbage rows). None now means "no command issued yet";
    # _load_heaters restores the real value from
    # brooder_heater_latest_power so the first keepalive is the pre-
    # restart power, bumpless.
    last_power_pct: Optional[int] = None  # cached from last MQTT publish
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
    # S3 (2026-12-06): unified ThermalController (u = P_ff + kp·e + I).
    # Its own state so enabling/disabling THERMAL never disturbs the
    # manifest/plus-time controllers underneath (same isolation rule as the
    # two above). Volatile — rebuilt bumpless from last_power_pct.
    thermal_pid: Optional["ThermalController"] = field(default=None, init=False)
    _was_thermal: bool = field(default=False, init=False)
    # 140 (2026-12-16): adaptive-FF experience carry-over. _thermal_seed is
    # (p_ff_adaptive, integral_pct) restored from brooder_heater_thermal_state
    # at startup — consumed once when the thermal controller is first created
    # (and ONLY when the zone has no trustworthy fitted model — the real
    # model always wins). _thermal_persist_at throttles the ≤15′ re-save.
    _thermal_seed: Optional[tuple] = field(default=None, init=False)
    _thermal_persist_at: Optional[datetime] = field(default=None, init=False)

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
            return clamp_manual_setpoint(self.manual_setpoint)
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
                # F6: latch release hysteresis is now operator-tunable
                # (was constructor-default-only, invisible to the tuning
                # screen and the DB row).
                t_over_release_c=tuning.get("t_over_release_c", 0.3),
            )
            self.manifest_pid._init_tuning_hash = tuning_hash
            if self.last_power_pct is not None:
                self.manifest_pid._current_output = float(self.last_power_pct)
        target_sp = self.current_setpoint()
        if abs(self.manifest_pid.setpoint - target_sp) > 0.001:
            self.manifest_pid.set_setpoint(target_sp)
        return int(round(self.manifest_pid(current_temp, p_star_pct)))

    def compute_power_thermal(self, current_temp: float,
                              p_ff: Optional[float],
                              env_class: Optional[str]) -> Optional[int]:
        """Compute power via the S3 unified ThermalController.

        Returns None when there is nothing solid to compute against yet
        (no zone model AND no prior dispatched power) — the caller then
        falls through to the previous controller with an honest note,
        never to a blind default.

        p_ff comes from the fitted zone model (thermal_model.ZoneModelFit.
        p_star) — recomputed every tick, NOT baked into the controller,
        exactly like the manifest anchor. env_class freezes the integral
        (env_hot / capacity_gap).

        Recreate-on-tuning-change + bumpless seed from last_power_pct
        mirror compute_power_plus_time; the seed also back-solves the
        integral via sync_state_to_dispatched so takeover after any
        override (boost/standby/test/estop) starts from the REAL level.
        """
        self.update_pid_setpoint()
        tuning = _thermal_tuning()
        tuning_hash = _tuning_hash(tuning)
        if (self.thermal_pid is None
                or getattr(self.thermal_pid, "_init_tuning_hash", None) != tuning_hash):
            old_hash = (getattr(self.thermal_pid, "_init_tuning_hash", None)
                        if self.thermal_pid else None)
            # 140: no model this tick → use the persisted adaptive baseline
            # instead of re-learning from zero after a restart. The seed is
            # marked provisional so integral migration (Phase 1) can resume;
            # a model-supplied p_ff always overrides it.
            seed = self._thermal_seed
            init_pff = p_ff if p_ff is not None else (
                seed[0] if seed is not None else None)
            self.thermal_pid = ThermalController(
                setpoint=self.current_setpoint(), p_ff=init_pff, **tuning)
            self.thermal_pid._init_tuning_hash = tuning_hash
            if p_ff is None and seed is not None:
                self.thermal_pid._provisional = True
                self.thermal_pid._ff_migrated = True
                self.thermal_pid._integral = float(seed[1])
                logger.info(
                    "Heater %s: THERMAL adaptive baseline restored "
                    "(p_ff=%.1f%% I=%+.1f%%)", self.id, seed[0], seed[1])
            self._thermal_seed = None
            if self.last_power_pct is not None:
                # Bumpless entry: back-solve I from the level the heater
                # is actually running (no-op on the very first tick when
                # p_ff is None — controller zeroes I and holds).
                self.thermal_pid.sync_state_to_dispatched(
                    float(self.last_power_pct), current_temp, p_ff=p_ff)
            if old_hash is not None:
                logger.info(
                    "Heater %s zone %s: THERMAL tuning changed, recreated "
                    "controller (old hash=%s new hash=%s)",
                    self.id, self.zone_id, old_hash[:24], tuning_hash[:24],
                )
        target_sp = self.current_setpoint()
        if abs(self.thermal_pid.setpoint - target_sp) > 0.001:
            self.thermal_pid.set_setpoint(target_sp)
        out = self.thermal_pid(current_temp, p_ff=p_ff, env_class=env_class)
        return None if out is None else int(round(out))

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
    # S3 (2026-12-06): per-zone kill-switch for ThermalController.
    # False → old MANIFEST/PLUS TIME chain untouched; observer keeps
    # pushing anchors. True → tick routes through THERMAL and the
    # observer gate reports state='thermal_owned'. Rollback = flip back.
    thermal_enabled: bool = False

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
            return clamp_manual_setpoint(self.manual_setpoint)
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
            "thermal_enabled":       self.thermal_enabled,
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
                       enabled, is_active, max_total_w, thermal_enabled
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
                z.thermal_enabled  = bool(r["thermal_enabled"])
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
                    thermal_enabled=bool(r["thermal_enabled"]),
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
        setpoint = _validated_manual_setpoint(setpoint, f"zone {zone_id}")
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

        # Fan-out (F5, 2026-12-06 — operator decision a): the per-heater
        # override is the HIGHEST authority in the heater-first cascade, so
        # a zone value — SET or CLEAR — never clobbers it:
        #   • zone SET writes down only to heaters WITHOUT their own
        #     override (the zone value is the default for them);
        #   • zone CLEAR must not fan [None] over the heaters either —
        #     individually-set overrides survive the zone clear
        #     (previously clearing zone 49 erased heater 60's own 32 °C
        #     override: docs/brooder_fixes_progress.md; the end-to-end
        #     check "set heater 30.5 → set zone 31 → clear → heater keeps
        #     30.5" is exactly this law).
        # The zone row is still updated/cleared and the retained /setpoint
        # republished; heaters_effective below shows who follows what.
        if setpoint is not None:
            for h in z.heaters.values():
                if h.manual_setpoint is not None:
                    continue  # heater override outranks the zone value
                await db.execute(
                    "UPDATE brooder_heaters SET manual_setpoint = $1, "
                    "updated_at = NOW() WHERE id = $2",
                    setpoint, h.id,
                )
                # Live update in-memory so the next PID tick sees the
                # override without waiting for the 60s periodic reload.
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
            if setpoint is not None and h.manual_setpoint is not None \
                    and h.manual_setpoint != setpoint:
                # F5: zone value skipped this heater — its own override
                # outranks. Audit must not claim the zone value was applied.
                note_txt = (f"zone set {setpoint} skipped — heater override "
                            f"{h.manual_setpoint} kept (ch{h.channel})")
                rec_sp = h.manual_setpoint
            elif setpoint is not None:
                note_txt = f"zone override → heater {h.id} manual_setpoint={setpoint}"
                rec_sp = setpoint
            elif h.manual_setpoint is not None:
                note_txt = "zone cleared — heater override kept"
                rec_sp = h.manual_setpoint
            else:
                note_txt = "zone cleared → auto"
                rec_sp = None
            await _record_power_change(
                zone_id=zone_id, heater_id=h.id,
                device_code=h.device_code, channel=h.channel,
                power_pct=h.last_power_pct or 0,
                setpoint_c=rec_sp,
                pid_input_c=None,
                source='heater_setpoint_change',
                note=note_txt,
            )

        logger.info(f"Zone {zone_id}: manual override → "
                    f"{setpoint if setpoint is not None else 'auto'} "
                    f"(effective {effective:.2f}°C, "
                    + (f"fanned out to {len(z.heaters)} heater(s))"
                       if setpoint is not None
                       else "heater overrides preserved)"))
        result = z.to_dict()
        # F5: per-heater effective setpoints so the FE can show what each
        # heater actually follows after a zone set/clear (the zone value is
        # NOT the whole truth once per-heater overrides exist).
        result["heaters_effective"] = [
            {
                "heater_id": h.id,
                "label": h.label,
                "channel": h.channel,
                "manual_setpoint": h.manual_setpoint,
                "effective_setpoint": h.current_setpoint(),
            }
            for h in z.heaters.values()
        ]
        return result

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


# 140 (2026-12-16): weaning ramp + adaptive-FF persistence constants.
THERMAL_STATE_PERSIST_S = 900.0          # ≤ mỗi 15′ một lần ghi DB
WEAN_DEFAULT_RATE_PCT_PER_MIN = 5.0      # ~3-4′ từ 100% về 0
WEAN_MIN_RATE = 0.5
WEAN_MAX_RATE = 30.0


def wean_level_pct(from_pct: float, rate_pct_per_min: float,
                   elapsed_s: float) -> float:
    """Pure ramp law (clock injected): linear down to 0, then hold.

    Wall-clock based → the value survives a restart identically (restore
    re-derives from started_at). Never negative.
    """
    remaining = float(from_pct) - float(rate_pct_per_min) * (elapsed_s / 60.0)
    return remaining if remaining > 0.0 else 0.0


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
        # zone_id → {until, power_pct, continuous, started_at, ack_at,
        # reminded_at}; both _tick_device_heaters and _publish_keepalive_power
        # read this dict to force the override output for the duration.
        # Auto-clears when now() >= until.
        # S4 (2026-12-06): persisted to brooder_zone_override_state — a
        # restart now RESUMES the boost instead of silently dropping it
        # (the old "in-memory only, restart = lost" behavior was the very
        # "chết im lặng" the operator flagged: a 4h continuous boost dying
        # with the app meant cold chicks and no trace).
        self._boost: Dict[int, Dict] = {}
        # Persistent low-power standby state (per zone): "chờ gà" mode.
        # activate_standby() sets zone_id → {since, power_pct}; stays active
        # indefinitely until cancelled or boost takes over. Unlike boost,
        # there's no auto-expiry — the operator's intent is "hold low until
        # I switch back to normal". Priority: boost > standby > PID.
        # S4 (2026-12-06): persisted + restored — "chờ gà" spanning an
        # overnight restart used to silently revert to full PID reheat.
        self._standby: Dict[int, Dict] = {}
        # S4 — emergency stop latch (per zone): activate_emergency_stop()
        # sets zone_id → {since, note, activated_by}. No expiry, checked
        # ABOVE boost in the dispatch chain — every heater in the zone is
        # pinned to 0% (controller state synced to 0 so the release ramps
        # up instead of snapping). Only .../release (require_admin)
        # clears it. Caveat documented in the route + UI: if the SERVER
        # dies while latched, the firmware 60s failsafe drives heaters to
        # FAILSAFE_POWER_PCT=40 — server-side estop cannot outlive the
        # firmware's own failsafe design.
        self._estop: Dict[int, Dict] = {}
        # S2 (2026-12-06): open-loop TEST MODE per zone — the weekend
        # experiment tool (hold 40% × 6h → cooling constant k; step
        # 40→90% → G, τ). Same machinery as standby (pinned % on every
        # heater, controller state-synced each tick so exit is a snap)
        # but ALWAYS time-bounded (60 s–4 h) and persisted under
        # kind='test_mode'. Priority chain: estop > boost > standby >
        # TEST > MANIFEST > PLUS TIME.
        self._test: Dict[int, Dict] = {}
        # 140 (2026-12-16): CAI NHIỆT — ramp-down override. zone_id →
        # {from_pct, rate_pct_per_min, started_at, activated_by, note}.
        # Output level is wall-clock derived (from − rate × elapsed, floor
        # 0) so a restart resumes the SAME ramp position; held at 0 until
        # the operator stops it. Chain: estop > boost > standby > test >
        # WEAN > THERMAL > MANIFEST > PLUS TIME. Persisted as
        # kind='wean' (power_pct=from_pct, note carries the rate).
        self._wean: Dict[int, Dict] = {}
        # S7 (2026-12-08): last brooder telemetry per device_code. Written
        # on paho's IO thread in _on_telemetry, read on the asyncio loop in
        # the keepalive — plain dict assignment is atomic, no lock needed.
        # Purpose: a brooder ESP that is intentionally OFF (barn finished
        # brooding — normal operation, devices only wake for new flocks)
        # still got a /power keepalive every 4 s, and F9 logged each as an
        # actuator_log row that later resolved 'timeout' → 167k junk rows
        # in 2 days. Keepalive now only runs for devices heard from within
        # KEEPALIVE_IDLE_GRACE_S.
        self._device_seen_at: Dict[str, datetime] = {}
        # S2 knowledge layer caches (jobs below fill them; tick/routes
        # read them WITHOUT touching the DB):
        #   _env_state  zone_id → latest classify_env verdict
        #   _zone_models zone_id → ZoneModelFit (current is_current row)
        self._env_state: Dict[int, Dict] = {}
        self._zone_models: Dict[int, "ZoneModelFit"] = {}
        # S7 (2026-12-08): zone_id → start datetime of the zone barn's
        # latest cycle. A model fitted BEFORE that date describes the
        # PREVIOUS flock (bird mass / litter / brooder area all changed —
        # z50 day-7 lesson). Refreshed with the models; used by
        # zone_model_staleness() to drop p_ff to None (controller degrades
        # to P+I HOLD, never a blind wrong feed-forward).
        self._zone_flock_start: Dict[int, datetime] = {}
        self._env_task: Optional[asyncio.Task] = None
        self._fit_task: Optional[asyncio.Task] = None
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
        for attr in ("_periodic_task", "_keepalive_task", "_deadman_task",
                     "_env_task", "_fit_task"):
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
        # S4 (2026-12-06): re-arm persisted manual overrides BEFORE the
        # keepalive task starts, so a boost/standby/estop that was active
        # when the app died is honestly back within the first 4 s tick.
        try:
            await self.restore_overrides_from_db()
        except Exception as e:
            logger.error(f"HeaterController override restore failed: {e}")
        # S2: warm the zone-model cache so the fit job (and S3's FF) has a
        # value before its first DB round-trip. Missing model is tolerated
        # everywhere (FF falls back to the old path).
        try:
            await self.reload_zone_models()
        except Exception as e:
            logger.error(f"HeaterController zone-model load failed: {e}")
        # 140: seed the adaptive-FF experience (provisional p_ff + I) so a
        # restart does not re-anchor from scratch. Only zones WITHOUT a
        # fresh fitted model get the seed — the real model always wins.
        try:
            await self._restore_thermal_state()
        except Exception as e:
            logger.error(f"HeaterController thermal-state restore failed: {e}")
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
        # S4: deadman watchdog for continuous boosts (45′ remind / 90′
        # auto-off). Harmless when no continuous boost is active — it
        # just scans an empty verdict set every 30 s.
        self._deadman_task = asyncio.create_task(self._deadman_loop())
        # S2 knowledge jobs. Both are pure bookkeeping loops (classify +
        # nightly fit) — they never publish, so a failure there cannot
        # touch the control path.
        self._env_task = asyncio.create_task(self._env_classify_loop())
        self._fit_task = asyncio.create_task(self._model_fit_loop())
        logger.info(
            f"HeaterController started: {len(self.heaters)} heaters loaded "
            f"across {len(self.heaters_by_device)} device(s)"
        )

    async def stop(self) -> None:
        self._running = False
        for attr in ("_periodic_task", "_keepalive_task", "_deadman_task",
                     "_env_task", "_fit_task"):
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

        # F4 (2026-12-06): restore last-published power so a fresh Heater
        # (post-restart or newly discovered) starts from the real pre-
        # restart value instead of None/0. Only consulted for heaters we
        # create in this pass — existing in-memory objects keep their
        # volatile state untouched (Fix B rule above).
        latest_power: Dict[int, int] = {}
        try:
            lp_rows = await db.fetch(
                "SELECT heater_id, last_power_pct FROM brooder_heater_latest_power"
            )
            latest_power = {r["heater_id"]: int(r["last_power_pct"])
                            for r in lp_rows}
        except Exception as e:
            logger.debug(f"HeaterController: latest-power restore skipped: {e}")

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
                # None (not 0) when no cached row exists — keeps the
                # keepalive gate honest until the first real command.
                h.last_power_pct = latest_power.get(hid)
                if h.last_power_pct is not None:
                    # Match last_power_pct_recorded so the first tick does
                    # not write a duplicate 'change' audit row for a power
                    # level already in brooder_power_history.
                    h.last_power_pct_recorded = h.last_power_pct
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

        # S7: mark the device as ALIVE for the keepalive gate (telemetry
        # arrives every 2 s when the board is on — this timestamp is the
        # cheapest possible liveness signal).
        self._device_seen_at[device_code] = datetime.now(timezone.utc)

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
        # S7: an explicit goodbye drops the keepalive gate immediately —
        # no need to burn 10 min of publishes into a board the broker
        # just declared offline.
        self._device_seen_at.pop(device_code, None)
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
            # F8 (2026-12-06): the old device-level gate `any(inhibited)`
            # froze the HEALTHY heater too — one rejected channel silenced
            # the whole ESP. Inhibition is now handled per-heater inside
            # the loop below (an inhibited heater keeps its last output;
            # its siblings keep being controlled).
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
            # Fix 16/12: ai thực sự owning output mỗi heater tick này — để
            # cmd_ack register_send ghi source THẬT thay vì hardcode 'pid'.
            per_heater_source: Dict[int, str] = {}

            for h in zone_heaters:
                if not h.enabled:
                    continue
                # S4 (2026-12-06): emergency stop trumps EVERYTHING —
                # boost, standby, controllers, and even the F8 inhibit
                # (a latched stop means 0% whatever the PID wants). The
                # owning controller is state-synced to 0 every tick so a
                # release ramps up from 0 via slew instead of snapping.
                if h.zone_id in self._estop:
                    h.last_power_pct = 0
                    h.last_published_at = now
                    h._was_boosting = False
                    h._was_standby = False
                    h._was_manifest = False
                    h._was_plus_time = False
                    if h.last_pid_input is not None:
                        if h.plus_time_pid is not None:
                            h.plus_time_pid.sync_state_to_dispatched(
                                0, h.last_pid_input)
                        if h.manifest_pid is not None:
                            h.manifest_pid.sync_state_to_dispatched(
                                0, h.last_pid_input)
                    per_heater_output[h.id] = 0
                    per_heater_source[h.id] = 'emergency_stop'
                    if h.pid is not None:
                        per_heater_sp[h.id] = h.pid.setpoint
                    if h.last_power_pct_recorded != 0:
                        h.last_power_pct_recorded = 0
                        try:
                            await _record_power_change(
                                zone_id=h.zone_id, heater_id=h.id,
                                device_code=h.device_code,
                                channel=h.channel,
                                power_pct=0,
                                setpoint_c=(h.pid.setpoint
                                            if h.pid else None),
                                pid_input_c=h.last_pid_input,
                                source='emergency_stop',
                                note='estop latch — tick giữ 0%',
                            )
                        except Exception as e:
                            logger.debug(f"estop tick audit failed: {e}")
                    continue
                if h.power_publish_inhibited:
                    # F8: the firmware rejected this channel (heater
                    # disabled). Keep its previous output in the payload
                    # as-is — do NOT advance its PID (no wind-up against
                    # an absent actuator) — while healthy siblings on the
                    # same ESP keep being controlled.
                    if h.last_power_pct is not None:
                        per_heater_output[h.id] = h.last_power_pct
                    if h.pid is not None:
                        per_heater_sp[h.id] = h.pid.setpoint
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
                # S2 (2026-12-06): open-loop test mode slots between the
                # operator overrides and the controllers (standby > test >
                # manifest > plus_time) — an experiment holds the zone at a
                # fixed %, exactly like standby, but time-bounded.
                test_pct = (self._test_active_for_heater(h)
                            if boost_pct is None and standby_pct is None
                            else None)
                # 140 CAI NHIỆT — wall-clock ramp to 0% and hold, below the
                # explicit overrides, above every controller. The thermal
                # controller stays state-synced (like standby) so resume is
                # bumpless AND the learned p_ff survives the pause.
                wean_pct = (self._wean_active_for_heater(h)
                            if boost_pct is None and standby_pct is None
                            and test_pct is None else None)
                # 2026-10-01: MANIFEST holds power around the measured
                # balanced-power anchor instead of hunting for a setpoint.
                # It sits BELOW boost and standby in the chain and ABOVE
                # PLUS TIME, so turning it on really does take PLUS TIME out
                # of the loop for that zone — the operator asked for one
                # controller issuing commands, not two.
                #
                # S3 (2026-12-06): THERMAL slots between the operator
                # overrides and MANIFEST — a thermal-enabled zone is owned
                # by the unified feedforward law, so MANIFEST is bypassed
                # (the observer also stops pushing its anchor for the zone).
                #
                # Priority chain:
                #   boost > standby > TEST > THERMAL > MANIFEST > PLUS TIME.
                #
                # Heater.compute_power() / InverterTempController still exist
                # for BrooderNode (member-node actuator path, ~line 1670) —
                # that is a separate code path and is not affected here.
                thermal_active = (
                    boost_pct is None and standby_pct is None
                    and test_pct is None and wean_pct is None
                    and self._thermal_enabled_for_heater(h)
                )
                p_ff = env_class = None
                if thermal_active:
                    p_ff, env_class = self._thermal_inputs_for_heater(h)
                manifest_pct = (self._manifest_active_for_heater(h)
                                if boost_pct is None and standby_pct is None
                                and test_pct is None and wean_pct is None
                                and not thermal_active
                                else None)
                plus_time_active = (
                    boost_pct is None and standby_pct is None
                    and test_pct is None and wean_pct is None
                    and manifest_pct is None and not thermal_active
                )
                is_boosting = boost_pct is not None
                is_standby = standby_pct is not None
                is_test = test_pct is not None
                is_thermal = thermal_active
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
                    elif test_pct is not None and h.last_power_pct != test_pct:
                        h.last_power_pct = test_pct
                        h.last_published_at = now
                    elif wean_pct is not None and h.last_power_pct != int(round(wean_pct)):
                        # 140: ramp keeps advancing with wall clock even
                        # while telemetry is stalled — publish its now.
                        h.last_power_pct = int(round(wean_pct))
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
                    elif test_pct is not None:
                        hb_source = 'test_mode'
                    elif wean_pct is not None:
                        hb_source = 'standby'
                    elif is_thermal:
                        hb_source = 'thermal'
                    elif is_manifest:
                        hb_source = 'manifest'
                    else:
                        hb_source = 'plus_time'
                    per_heater_source[h.id] = hb_source
                    await _maybe_record_pid_heartbeat(
                        h, temp=temp, out_pct=h.last_power_pct,
                        source_label='skip', source=hb_source,
                    )
                    # Update tracking flags for next tick
                    h._was_boosting = is_boosting
                    h._was_standby = is_standby
                    h._was_plus_time = is_plus_time
                    h._was_thermal = is_thermal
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
                controller = ('thermal' if is_thermal
                              else 'manifest' if is_manifest else 'plus_time')

                def _compute_controller(t: float) -> Optional[int]:
                    if is_thermal:
                        return h.compute_power_thermal(t, p_ff, env_class)
                    if is_manifest:
                        return h.compute_power_manifest(t, manifest_pct)
                    return h.compute_power_plus_time(t)

                def _sync_controller(dispatched: float, t: float) -> None:
                    if is_thermal:
                        if h.thermal_pid is not None:
                            h.thermal_pid.sync_state_to_dispatched(
                                dispatched, t, p_ff=p_ff)
                    elif is_manifest:
                        if h.manifest_pid is not None:
                            h.manifest_pid.sync_state_to_dispatched(dispatched, t)
                    elif h.plus_time_pid is not None:
                        h.plus_time_pid.sync_state_to_dispatched(dispatched, t)

                if boost_pct is not None:
                    # Boost + controller coordination: both compute, dispatch =
                    # max(boost, controller). Sync the controller's state to the
                    # dispatched level so the Boost exit is not a snap.
                    # THERMAL may honestly return None (no model AND no prior
                    # dispatched power) — boost then stands alone.
                    ctrl_out = _compute_controller(temp)
                    out_pct = boost_pct if ctrl_out is None else max(boost_pct, ctrl_out)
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
                elif test_pct is not None:
                    # S2 open-loop test — fixed % (same coordination as
                    # standby: controller stays advanced + synced so the
                    # test exit resumes smoothly).
                    _compute_controller(temp)
                    _sync_controller(test_pct, temp)
                    out_pct = test_pct
                    source = 'test_mode'
                    note = 'test mode open-loop'
                elif wean_pct is not None:
                    # 140 CAI NHIỆT — ramp-down to 0, hold. Sync the THERMAL
                    # state to the ramped level every tick (standby-style):
                    # the learned p_ff survives the weaning, and resume
                    # slews back UP from wherever the ramp left off instead
                    # of snapping. Audit reuses source='standby' (the
                    # migration-128 CHECK list stays untouched — same
                    # decision as reusing 'thermal' in the S3 plan).
                    out_pct = int(round(wean_pct))
                    if h.thermal_pid is not None:
                        h.thermal_pid.sync_state_to_dispatched(
                            float(out_pct), temp)
                    info = self._wean.get(h.zone_id) or {}
                    note = (f"CAI NHIỆT — ramp {info.get('from_pct', 0):.0f}% "
                            f"−{info.get('rate_pct_per_min', 0):.1f}%/phút "
                            f"→ {out_pct}%")
                    source = 'standby'
                elif is_thermal:
                    out_pct = h.compute_power_thermal(temp, p_ff, env_class)
                    if out_pct is None:
                        # Cold start: no zone model AND no previously
                        # dispatched power — the law refuses a blind
                        # default. One tick on the PLUS TIME floor with
                        # an honest note; the next tick takes over as soon
                        # as p_ff or last_power_pct exists.
                        out_pct = h.compute_power_plus_time(temp)
                        # Livelock fix (2026-12-16, zone 234/esp32-2651):
                        # the thermal controller was created this tick with
                        # _current_output=None and NOTHING re-seeded it —
                        # "1 tick" repeated forever and PLUS TIME (no 95
                        # ceiling) owned the heaters at 100%. Sync the
                        # dispatched level into thermal_pid so the very
                        # next tick anchors provisional FF and takes over
                        # bumplessly.
                        if out_pct is not None and h.thermal_pid is not None:
                            h.thermal_pid.sync_state_to_dispatched(
                                float(out_pct), temp)
                        is_thermal = False
                        source = 'plus_time'
                        note = ('THERMAL: chưa có model + công suất cũ — '
                                'fallback PLUS TIME 1 tick')
                    else:
                        source = 'thermal'
                        # S3 plan: term decomposition in the audit note —
                        # the actuator_log row alone answers "why this %".
                        d = h.thermal_pid.decomposition()
                        pff_s = (f"{d['p_ff']:.0f}%"
                                 if d['p_ff'] is not None else "—")
                        note = (f"THERMAL — P_ff={pff_s} "
                                f"trim={d['p_trim']:+.1f} I={d['i']:+.1f}%"
                                + (f" [đóng I: {d['env_frozen']}]"
                                   if d['env_frozen'] else ""))
                        if d.get('provisional'):
                            note += " [tự học]"
                        if d.get('latch_retreats'):
                            note += f" [rút×{d['latch_retreats']}]"
                        if env_class == "env_hot":
                            note += " — nắng, không chống trời"
                        # 140: save the adaptive baseline (p_ff + I, kept
                        # SEPARATE) so a restart/resume does not re-learn
                        # from zero. Only worth saving while provisional
                        # AND the migration has actually moved something;
                        # fire-and-forget ≤ mỗi 15′ (pattern: standby
                        # _persist_override).
                        tp = h.thermal_pid
                        if (tp is not None and tp.provisional
                                and tp.ff_migrated
                                and (h._thermal_persist_at is None
                                     or (now - h._thermal_persist_at
                                         ).total_seconds()
                                     >= THERMAL_STATE_PERSIST_S)):
                            h._thermal_persist_at = now
                            try:
                                asyncio.get_running_loop().create_task(
                                    self._persist_thermal_state(
                                        h.id, tp.p_ff, tp.integral_pct))
                            except RuntimeError:
                                pass  # no loop (unit test)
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
                h._was_thermal = is_thermal
                h._was_manifest = is_manifest
                h.last_pid_input = temp
                h.last_pid_input_at = now
                h.last_power_pct = out_pct
                h.last_published_at = now
                per_heater_output[h.id] = out_pct
                per_heater_source[h.id] = source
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
            # F9: per-heater rows so brooder_actuator_log records the
            # actual pid_input of EVERY channel — the old aggregate call
            # could only carry the first heater's input.
            tick_rows = []
            for hid, pct in per_heater_output.items():
                hh = self.heaters.get(hid)
                if hh is None:
                    continue
                tick_rows.append({
                    "heater_id": hid, "channel": hh.channel,
                    "power_pct": int(pct),
                    "pid_input_c": per_heater_input.get(hid),
                })
            # Owner cấp zone = source ưu tiên cao nhất có mặt tick này
            # (estop > boost > standby > test > thermal > manifest > plus_time).
            _OWNER_PRIORITY = ('emergency_stop', 'boost', 'standby',
                               'test_mode', 'thermal', 'manifest', 'plus_time')
            _present = set(per_heater_source.values())
            tick_source = next((s for s in _OWNER_PRIORITY if s in _present),
                               'pid')   # 'pid' chỉ khi không branch nào gắn
            payload_out["cmd_id"] = cmd_ack_tracker.register_send(
                device_code=device_code, channel=0,  # multi-heater: 0 = all channels
                zone_id=zone_id, heater_id=None,
                power_pct=int(avg),
                setpoint_c=avg_sp,
                pid_input_c=None,
                source=tick_source,
                heater_rows=tick_rows,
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
    # S7 (2026-12-08): silence window after which a device counts as
    # "off between flocks" and keepalive stops. 10 min tolerates WiFi
    # blips / short reboots (a board back online republishes telemetry
    # within 2 s and keepalive resumes on the next 4 s tick — long before
    # the firmware's own 60 s failsafe window matters).
    KEEPALIVE_IDLE_GRACE_S = 600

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
        now = datetime.now(timezone.utc)
        for code, hs in self.heaters_by_device.items():
            if not hs:
                continue
            # S7 (2026-12-08): never heard from / silent > GRACE → the
            # board is OFF (between flocks, or dead). Publishing into the
            # void every 4 s achieves nothing (firmware isn't listening)
            # and each attempt logged a 'sent'→'timeout' actuator_log row
            # — 167k junk rows in 2 days while both barns rested.
            seen = self._device_seen_at.get(code)
            if seen is None or (now - seen).total_seconds() > \
                    self.KEEPALIVE_IDLE_GRACE_S:
                continue
            # F8 (2026-12-06): the old device-level `any(inhibited)` gate
            # silenced healthy channels too. An inhibited heater now
            # re-publishes its frozen last value in the per-heater loop
            # below (NVS stays current, no PID advance — the tick loop
            # already refuses to advance an inhibited heater's PID).
            # Skip if no PID has run yet on any heater — first publish is
            # gated on telemetry arrival and there'd be no payload to keep
            # alive. S4: an estopped heater is pinned to 0 without needing
            # a prior PID run, so it does not block the device (and the
            # latched 0% must keep being published or the firmware
            # failsafe would override the operator's stop with 40%).
            if any(h.last_power_pct is None and h.zone_id not in self._estop
                   for h in hs):
                continue
            # Build per-channel payload + max-setpoint (mirrors the
            # _tick_device_heaters payload shape so the firmware doesn't
            # have to learn two formats).
            channels: Dict[str, int] = {}
            setpoints: List[float] = []
            any_boost = False
            any_standby = False
            any_test = False
            any_thermal = False
            any_manifest = False
            any_estop = False
            for h in hs:
                # Priority: ESTOP > boost > standby > last_power_pct (the
                # owning controller — MANIFEST or PLUS TIME). The keepalive
                # must know about every override that can change what the
                # controller last published, or it will fight the dispatch
                # every 4 seconds.
                if h.zone_id in self._estop:
                    channels[f"ch{h.channel}"] = 0
                    any_estop = True
                    continue
                if h.power_publish_inhibited:
                    # F8: frozen channel re-publishes its last value only —
                    # no override resolution, keeps the payload complete
                    # for the firmware's per-channel NVS write.
                    channels[f"ch{h.channel}"] = int(h.last_power_pct)
                    if h.pid is not None:
                        setpoints.append(h.pid.setpoint)
                    continue
                boost_pct = self._boost_active_for_heater(h)
                standby_pct = self._standby_active_for_heater(h) if boost_pct is None else None
                test_pct = (self._test_active_for_heater(h)
                            if boost_pct is None and standby_pct is None
                            else None)
                # 140: weaning ramp publishes its CURRENT ramp level even
                # during telemetry stalls (wall-clock derived) — otherwise
                # keepalive would re-publish the pre-wean level forever.
                wean_pct = (self._wean_active_for_heater(h)
                            if boost_pct is None and standby_pct is None
                            and test_pct is None else None)
                if boost_pct is not None:
                    channels[f"ch{h.channel}"] = boost_pct
                    any_boost = True
                elif standby_pct is not None:
                    channels[f"ch{h.channel}"] = standby_pct
                    any_standby = True
                elif test_pct is not None:
                    channels[f"ch{h.channel}"] = test_pct
                    any_test = True
                elif wean_pct is not None:
                    channels[f"ch{h.channel}"] = int(round(wean_pct))
                    any_standby = True
                else:
                    channels[f"ch{h.channel}"] = int(h.last_power_pct)
                    # S3: last_power_pct IS the ThermalController output on
                    # a thermal zone — just label the payload honestly.
                    if self._thermal_enabled_for_heater(h):
                        any_thermal = True
                    elif h.zone_id in self._manifest:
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
            if any_estop:
                payload_out["emergency_stop"] = True
            elif any_boost:
                payload_out["boost"] = True
            elif any_standby:
                payload_out["standby"] = True
            elif any_test:
                payload_out["test_mode"] = True
            elif any_thermal:
                payload_out["thermal"] = True
            elif any_manifest:
                payload_out["manifest"] = True
            # Phase 1 (2026-09-27): cmd_id for ack round-trip.
            # F9: per-heater rows — honest logging covers keepalives too
            # (a silent keepalive streak is exactly the "chết im lặng"
            # signal the operator needs in the log, not just in push).
            payload_out["cmd_id"] = cmd_ack_tracker.register_send(
                device_code=code, channel=0,
                zone_id=hs[0].zone_id if hs else None,
                heater_id=None,
                power_pct=int(sum(channels.values()) / max(len(channels), 1)),
                setpoint_c=max_sp,
                pid_input_c=None,
                source='keepalive',
                heater_rows=[
                    {"heater_id": h.id, "channel": h.channel,
                     "power_pct": channels[f"ch{h.channel}"],
                     "pid_input_c": None}
                    for h in hs if f"ch{h.channel}" in channels
                ],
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
                              power_pct: int, *, continuous: bool = False,
                              activated_by: Optional[str] = None) -> Dict:
        """Set or clear a zone-level boost.

        duration_s == 0 → cancel immediately.
        duration_s ∈ [1, BOOST_MAX_DURATION_S=14400] → override all
            enabled heaters in zone to power_pct for that duration.
        continuous=True → until is the 4h HARD backstop regardless of
            duration_s, and a deadman watches operator acks: 45′
            unacked → push reminder, 90′ unacked → auto-clear (S4,
            2026-12-06). The backstop means even a fully unattended
            continuous boost cannot run away forever.
        Activating a boost implicitly cancels any active standby (boost
        is the operator's "ignore the standby, preheat now" intent).
        State is persisted to brooder_zone_override_state so it survives
        an app restart mid-boost (S4 — "chết im lặng" fix).
        """
        if duration_s < 0 or duration_s > BOOST_MAX_DURATION_S:
            raise ValueError(f"duration_s must be 0..{BOOST_MAX_DURATION_S}")
        # Cancel path (duration_s==0) — power_pct bị BỎ QUA. Validate % SAU
        # branch này, nếu không cancelBoost() FE gửi (0,0) sẽ ăn 500.
        if duration_s == 0:
            self._boost.pop(zone_id, None)
            await self._clear_override(zone_id, "boost")
            return {
                "zone_id":         zone_id,
                "boost_active":    False,
                "boost_until":     None,
                "boost_power_pct": None,
                "seconds_remaining": 0,
            }
        if power_pct < 1 or power_pct > 100:
            raise ValueError("power_pct must be 1..100")
        # boost supersedes standby
        if self._standby.pop(zone_id, None) is not None:
            await self._clear_override(zone_id, "standby")
        now = datetime.now(timezone.utc)
        backstop_s = (BOOST_CONTINUOUS_BACKSTOP_S if continuous
                      else duration_s)
        until = now + timedelta(seconds=backstop_s)
        note_label = "continuous" if continuous else f"timed {duration_s}s"
        self._boost[zone_id] = {
            "until":        until,
            "power_pct":    int(power_pct),
            "continuous":   bool(continuous),
            "started_at":   now,
            "ack_at":       now,
            "reminded_at":  None,
            "activated_by": activated_by,
            "note_label":   note_label,
        }
        await self._persist_override(
            zone_id, "boost",
            power_pct=int(power_pct), until_at=until, started_at=now,
            ack_at=now, activated_by=activated_by, note=note_label,
        )
        logger.info(
            f"HeaterController boost: zone={zone_id} until={until.isoformat()} "
            f"power={power_pct}% duration={duration_s}s"
            f"{' CONTINUOUS(deadman 45/90)' if continuous else ''}"
        )
        return {
            "zone_id":         zone_id,
            "boost_active":    True,
            "boost_until":     until.isoformat(),
            "boost_power_pct": int(power_pct),
            "seconds_remaining": duration_s if not continuous else backstop_s,
            "continuous":      bool(continuous),
            "boost_started_at": now.isoformat(),
            "boost_ack_at":    now.isoformat(),
            "deadman_reminded_at": None,
        }

    async def ack_boost(self, zone_id: int,
                        *, activated_by: Optional[str] = None) -> Dict:
        """Reset the deadman clock on an active boost (POST .../boost/ack)."""
        info = self._boost.get(zone_id)
        if info is None:
            raise ValueError("Zone không có boost đang chạy để xác nhận")
        now = datetime.now(timezone.utc)
        info["ack_at"] = now
        info["reminded_at"] = None
        await self._persist_override(
            zone_id, "boost",
            power_pct=int(info["power_pct"]), until_at=info["until"],
            started_at=info.get("started_at"), ack_at=now,
            activated_by=activated_by or info.get("activated_by"),
            note=info.get("note_label")
            or ("continuous" if info.get("continuous") else "timed"),
        )
        logger.info("HeaterController boost zone=%s acked — deadman reset",
                    zone_id)
        return self.get_boost_state(zone_id)

    def _boost_expired_payload(self, zone_id: int) -> Dict:
        return {
            "zone_id":          zone_id,
            "boost_active":     False,
            "boost_until":      None,
            "boost_power_pct":  None,
            "seconds_remaining": 0,
            "continuous":       False,
            "boost_started_at": None,
            "boost_ack_at":     None,
            "deadman_reminded_at": None,
        }

    def get_boost_state(self, zone_id: int) -> Dict:
        """Returns current boost state; auto-cleans expired entries."""
        info = self._boost.get(zone_id)
        if info is None:
            return self._boost_expired_payload(zone_id)
        now = datetime.now(timezone.utc)
        if info["until"] <= now:
            self._expire_boost(zone_id, reason="backstop hết hạn")
            return self._boost_expired_payload(zone_id)
        return {
            "zone_id":          zone_id,
            "boost_active":     True,
            "boost_until":      info["until"].isoformat(),
            "boost_power_pct":  int(info["power_pct"]),
            "seconds_remaining": int((info["until"] - now).total_seconds()),
            "continuous":       bool(info.get("continuous")),
            "boost_started_at": (info["started_at"].isoformat()
                                 if info.get("started_at") else None),
            "boost_ack_at":     (info["ack_at"].isoformat()
                                 if info.get("ack_at") else None),
            "deadman_reminded_at": (info["reminded_at"].isoformat()
                                    if info.get("reminded_at") else None),
        }

    def _expire_boost(self, zone_id: int, *, reason: str) -> None:
        """Pop an expired/forced boost and clear its persisted row.

        Sync callers (tick, keepalive — 4s hot path) cannot await, so the
        DB clear is scheduled fire-and-forget. Losing that INSERT only
        leaves a stale row which restore re-checks against until_at, so
        the pattern is safe.
        """
        if self._boost.pop(zone_id, None) is None:
            return
        logger.info("HeaterController boost zone=%s expired (%s)",
                    zone_id, reason)
        try:
            asyncio.get_running_loop().create_task(
                self._clear_override(zone_id, "boost"))
        except RuntimeError:
            pass  # no loop (unit test) — row self-heals via until_at

    def _boost_active_for_heater(self, h: Heater) -> Optional[int]:
        """If zone h.zone_id has an active boost, returns the override pct;
        else None. Auto-cleans expired entries. Pure helper — never mutates
        heater state.
        """
        info = self._boost.get(h.zone_id)
        if info is None:
            return None
        if info["until"] <= datetime.now(timezone.utc):
            self._expire_boost(h.zone_id, reason="hết hạn theo until")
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
                heater_rows=[
                    {"heater_id": h.id, "channel": h.channel,
                     "power_pct": boost_pct, "pid_input_c": None}
                    for h in hs
                ],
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
                               power_pct: int, *,
                               activated_by: Optional[str] = None) -> Dict:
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
            await self._clear_override(zone_id, "standby")
            return {
                "zone_id":            zone_id,
                "standby_active":     False,
                "since":              None,
                "standby_power_pct":  None,
            }
        # standby supersedes boost (mutual exclusion)
        if self._boost.pop(zone_id, None) is not None:
            await self._clear_override(zone_id, "boost")
        now = datetime.now(timezone.utc)
        self._standby[zone_id] = {
            "since":     now,
            "power_pct": int(power_pct),
        }
        await self._persist_override(
            zone_id, "standby",
            power_pct=int(power_pct), until_at=None, started_at=now,
            activated_by=activated_by, note="chờ gà",
        )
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

    # ── S4 (2026-12-06): override persistence + deadman + emergency stop ──
    #
    # All manual overrides (boost/standby/emergency_stop, test_mode in S2)
    # are mirrored to brooder_zone_override_state so an app restart RESUMES
    # exactly what the operator set instead of silently reverting to PID —
    # the "chết im lặng" failure the operator flagged. Persistence is
    # best-effort: a DB failure logs a warning and the in-memory override
    # keeps controlling; the row (if any) self-heals via until_at on the
    # next restore.

    async def _persist_override(self, zone_id: int, kind: str, *,
                                power_pct: Optional[int] = None,
                                until_at: Optional[datetime] = None,
                                started_at: Optional[datetime] = None,
                                ack_at: Optional[datetime] = None,
                                reminded_at: Optional[datetime] = None,
                                activated_by: Optional[str] = None,
                                note: Optional[str] = None) -> None:
        if not db.pool:
            return
        try:
            await db.execute(
                """
                INSERT INTO brooder_zone_override_state
                    (zone_id, kind, power_pct, until_at, started_at,
                     ack_at, deadman_reminded_at, activated_by, note,
                     updated_at)
                VALUES ($1, $2, $3, $4, COALESCE($5, NOW()), $6, $7, $8, $9,
                        NOW())
                ON CONFLICT (zone_id, kind) DO UPDATE SET
                    power_pct           = EXCLUDED.power_pct,
                    until_at            = EXCLUDED.until_at,
                    started_at          = EXCLUDED.started_at,
                    ack_at              = EXCLUDED.ack_at,
                    deadman_reminded_at = EXCLUDED.deadman_reminded_at,
                    activated_by        = EXCLUDED.activated_by,
                    note                = EXCLUDED.note,
                    updated_at          = NOW()
                """,
                zone_id, kind, power_pct, until_at, started_at,
                ack_at, reminded_at, activated_by, note,
            )
        except Exception as e:
            logger.warning(
                "override persist failed (zone=%s kind=%s): %s",
                zone_id, kind, e,
            )

    async def _clear_override(self, zone_id: int, kind: str) -> None:
        if not db.pool:
            return
        try:
            await db.execute(
                "DELETE FROM brooder_zone_override_state "
                "WHERE zone_id = $1 AND kind = $2",
                zone_id, kind,
            )
        except Exception as e:
            logger.warning(
                "override clear failed (zone=%s kind=%s): %s",
                zone_id, kind, e,
            )

    async def restore_overrides_from_db(self) -> None:
        """Re-arm boost/standby/emergency_stop after a restart (S4).

        Mirrors restore_manifest_from_db: this is WHY the old "in-memory
        only, restart = lost" comments are gone — the operator decision of
        2026-12-06 is that a manual override is durable intent, not
        transient state. Expired boost/test_mode rows are dropped, not
        resurrected.
        """
        if not db.pool:
            return
        rows = await db.fetch(
            "SELECT zone_id, kind, power_pct, until_at, started_at, ack_at, "
            "       deadman_reminded_at, activated_by, note "
            "FROM brooder_zone_override_state"
        )

        def _dt(v):
            if not isinstance(v, datetime):
                return None
            return v if v.tzinfo else v.replace(tzinfo=timezone.utc)

        now = datetime.now(timezone.utc)
        restored = {"boost": 0, "standby": 0, "emergency_stop": 0,
                    "test_mode": 0, "wean": 0}
        for r in rows:
            zid = int(r["zone_id"])
            kind = r["kind"]
            started = _dt(r["started_at"]) or now
            if kind == "boost":
                until = _dt(r["until_at"])
                if until is None or until <= now or r["power_pct"] is None:
                    await self._clear_override(zid, "boost")
                    continue
                note = r["note"] or ""
                self._boost[zid] = {
                    "until": until,
                    "power_pct": int(r["power_pct"]),
                    "continuous": note.startswith("continuous"),
                    "started_at": started,
                    "ack_at": _dt(r["ack_at"]) or started,
                    "reminded_at": _dt(r["deadman_reminded_at"]),
                    "activated_by": r["activated_by"],
                    "note_label": note,
                }
                restored["boost"] += 1
            elif kind == "standby":
                if r["power_pct"] is None:
                    await self._clear_override(zid, "standby")
                    continue
                self._standby[zid] = {
                    "since": started,
                    "power_pct": int(r["power_pct"]),
                }
                restored["standby"] += 1
            elif kind == "emergency_stop":
                self._estop[zid] = {
                    "since": started,
                    "note": r["note"],
                    "activated_by": r["activated_by"],
                }
                restored["emergency_stop"] += 1
            elif kind == "test_mode":
                # S2: a time-boxed experiment survives a restart until its
                # until_at — mid-run kill must not silently resume PID and
                # corrupt the cooling curve the operator is measuring.
                until = _dt(r["until_at"])
                if until is None or until <= now or r["power_pct"] is None:
                    await self._clear_override(zid, "test_mode")
                    continue
                self._test[zid] = {
                    "until": until,
                    "power_pct": int(r["power_pct"]),
                    "started_at": started,
                    "note": r["note"],
                    "activated_by": r["activated_by"],
                }
                restored["test_mode"] += 1
            elif kind == "wean":
                # 140: weaning has NO until_at — it holds at 0 until the
                # operator resumes. The level is re-derived from the wall
                # clock (started_at + rate), so a restart mid-ramp lands
                # at the SAME rung, and a restart after the ramp simply
                # keeps holding 0 (never silently reverts to full PID).
                if r["power_pct"] is None:
                    await self._clear_override(zid, "wean")
                    continue
                note = r["note"] or ""
                m = re.search(r"rate=([0-9.]+)", note)
                rate = float(m.group(1)) if m else WEAN_DEFAULT_RATE_PCT_PER_MIN
                if not (WEAN_MIN_RATE <= rate <= WEAN_MAX_RATE):
                    rate = WEAN_DEFAULT_RATE_PCT_PER_MIN
                self._wean[zid] = {
                    "from_pct": float(r["power_pct"]),
                    "rate_pct_per_min": rate,
                    "started_at": started,
                    "activated_by": r["activated_by"],
                    "note": note.split(" | ", 1)[1] if " | " in note else None,
                }
                restored["wean"] += 1
        if any(restored.values()):
            logger.info(
                "Overrides restored from brooder_zone_override_state: "
                "boost=%d standby=%d emergency_stop=%d test_mode=%d wean=%d",
                restored["boost"], restored["standby"],
                restored["emergency_stop"], restored["test_mode"],
                restored["wean"],
            )
            for zid, info in self._boost.items():
                logger.info(
                    "  boost zone=%s: %.0f%% until %s%s",
                    zid, info["power_pct"],
                    info["until"].isoformat(),
                    " (continuous — deadman from %s)"
                    % (info["ack_at"].isoformat(),)
                    if info.get("continuous") else "",
                )
            for zid in self._estop:
                logger.warning("  EMERGENCY STOP still latched on zone %s", zid)
            for zid, info in self._wean.items():
                level = wean_level_pct(
                    info["from_pct"], info["rate_pct_per_min"],
                    (now - info["started_at"]).total_seconds())
                logger.info(
                    "  CAI NHIỆT resumed zone=%s: từ %.0f%% "
                    "−%.1f%%/phút → hiện %.0f%%",
                    zid, info["from_pct"], info["rate_pct_per_min"], level,
                )

    # ── deadman ────────────────────────────────────────────────

    def _deadman_scan(self, now: datetime) -> List[List[Tuple]]:
        """Pure scan (clock injected): per active boost → verdict list.
        [(zone_id, 'remind'|'auto_off'), ...]. Testable without DB/loop.
        """
        actions = []
        for zid, info in self._boost.items():
            verdict = evaluate_boost_deadman(info, now)
            if verdict:
                actions.append((zid, verdict))
        return actions

    async def _deadman_loop(self) -> None:
        """30 s watch on continuous boosts (S4): 45′ unacked → push
        reminder (once), 90′ unacked → auto-clear + push. The reminder is
        deduped by reminded_at (persisted, so it survives a restart
        mid-window); the auto-off goes through _expire_boost so the
        persisted row and the in-memory dict leave together.
        """
        while self._running:
            try:
                await asyncio.sleep(DEADMAN_TICK_S)
                now = datetime.now(timezone.utc)
                for zid, verdict in self._deadman_scan(now):
                    info = self._boost.get(zid)
                    if info is None:
                        continue
                    if verdict == "remind":
                        info["reminded_at"] = now
                        await self._persist_override(
                            zid, "boost",
                            power_pct=int(info["power_pct"]),
                            until_at=info["until"],
                            started_at=info.get("started_at"),
                            ack_at=info.get("ack_at"),
                            reminded_at=now,
                            activated_by=info.get("activated_by"),
                            note=info.get("note_label") or "continuous",
                        )
                        mins = int((now - (info.get("ack_at") or now)
                                    ).total_seconds() // 60)
                        left = max(0, int(DEADMAN_AUTOOFF_S // 60) - mins)
                        await self._push_operator_alert(
                            "warning",
                            f"Úm zone {zid}: boost {info['power_pct']}% "
                            f"liên tục {mins}′ chưa ai xác nhận — tự tắt sau "
                            f"{left}′. Bấm Xác nhận trên app để giữ.",
                        )
                    elif verdict == "auto_off":
                        power = info["power_pct"]
                        self._expire_boost(zid, reason="deadman 90′ không ack")
                        await self._push_operator_alert(
                            "danger",
                            f"Úm zone {zid}: boost {power}% TỰ TẮT sau 90′ "
                            f"không xác nhận (deadman). Kiểm tra đàn ngay.",
                        )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"boost deadman loop error: {e}", exc_info=True)

    async def _push_operator_alert(self, severity: str, message: str) -> None:
        """Push via notification_service (local web-push; dedup lives in
        notification_history + the reminded_at flag, not here)."""
        try:
            from src.iot.notification_service import notification_service
            await notification_service.send_alert(severity, message)
        except Exception as e:
            logger.warning("deadman push failed (%s): %s", severity, e)

    # ── emergency stop ─────────────────────────────────────────

    def _estop_active_for_heater(self, h: Heater) -> bool:
        return h.zone_id in self._estop

    async def activate_emergency_stop(self, zone_id: int, *,
                                      note: Optional[str] = None,
                                      activated_by: Optional[str] = None,
                                      ) -> Dict:
        """Latch a zone to 0% on every heater — above boost in the chain.

        The entry stays in self._estop until release_emergency_stop()
        (require_admin). Boost/standby entries are NOT cancelled: the stop
        wins while latched, and whatever was still valid resumes on
        release (a long stop usually means the boost has expired anyway —
        until_at cleans it). Controllers are synced to 0 so the release
        ramps up via slew instead of snapping to the pre-stop level.

        Firmware caveat (documented on the route + UI): if the SERVER dies
        while latched, the ESP32 60s no-command failsafe drives heaters to
        FAILSAFE_POWER_PCT=40. A server-side stop cannot override the
        firmware's own failsafe design.
        """
        now = datetime.now(timezone.utc)
        self._estop[zone_id] = {
            "since": now, "note": note, "activated_by": activated_by,
        }
        await self._persist_override(
            zone_id, "emergency_stop",
            power_pct=0, until_at=None, started_at=now,
            activated_by=activated_by, note=note,
        )
        logger.warning(
            "EMERGENCY STOP latched zone=%s by=%s note=%s",
            zone_id, activated_by, note,
        )
        try:
            await self._force_estop_publish(zone_id)
        except Exception as e:
            logger.error(f"estop publish zone={zone_id} failed: {e}")
        return self.get_emergency_stop_state(zone_id)

    async def release_emergency_stop(self, zone_id: int) -> Dict:
        if self._estop.pop(zone_id, None) is None:
            raise ValueError("Zone không bị dừng nóng — không có gì để nhả")
        await self._clear_override(zone_id, "emergency_stop")
        logger.warning("EMERGENCY STOP released zone=%s — control resumes "
                       "(slew ramp from 0%%)", zone_id)
        return self.get_emergency_stop_state(zone_id)

    def get_emergency_stop_state(self, zone_id: int) -> Dict:
        info = self._estop.get(zone_id)
        if info is None:
            return {"zone_id": zone_id, "emergency_stop": False,
                    "since": None, "note": None, "activated_by": None}
        return {
            "zone_id": zone_id,
            "emergency_stop": True,
            "since": info["since"].isoformat(),
            "note": info.get("note"),
            "activated_by": info.get("activated_by"),
        }

    async def _force_estop_publish(self, zone_id: int) -> None:
        """Push 0% immediately to every enabled heater in the latched zone
        (same one-shot pattern as _force_boost_publish — don't wait for the
        next telemetry tick). Also syncs the owning controller state to 0.
        """
        now = datetime.now(timezone.utc)
        by_device: Dict[str, List[Heater]] = {}
        for h in self.heaters.values():
            if h.zone_id != zone_id or not h.enabled:
                continue
            by_device.setdefault(h.device_code, []).append(h)
        for code, hs in by_device.items():
            channels = {f"ch{h.channel}": 0 for h in hs}
            max_sp = max(
                (h.pid.setpoint for h in hs if h.pid),
                default=DEFAULT_SETPOINT_C,
            )
            payload_out = {
                **channels,
                "power":          0,
                "setpoint":       round(max_sp, 2),
                "ts":             now.isoformat(),
                "emergency_stop": True,
            }
            payload_out["cmd_id"] = cmd_ack_tracker.register_send(
                device_code=code, channel=0,
                zone_id=zone_id, heater_id=None,
                power_pct=0, setpoint_c=max_sp,
                pid_input_c=None, source='emergency_stop',
                heater_rows=[
                    {"heater_id": h.id, "channel": h.channel,
                     "power_pct": 0, "pid_input_c": None}
                    for h in hs
                ],
            )
            topic = f"cfarm/brooder-{code}/power"
            try:
                mqtt_client.publish(topic, payload_out, qos=1)
            except Exception as e:
                logger.debug(f"estop publish {code} failed: {e}")
            for h in hs:
                h.last_power_pct = 0
                h.last_published_at = now
                h._was_boosting = False
                h._was_standby = False
                h._was_manifest = False
                # Sync the owning controller to the dispatched 0 so the
                # release ramps from 0 rather than snapping to whatever
                # the controller wanted before the stop.
                if h.last_pid_input is not None:
                    if h.plus_time_pid is not None:
                        h.plus_time_pid.sync_state_to_dispatched(
                            0, h.last_pid_input)
                    if h.manifest_pid is not None:
                        h.manifest_pid.sync_state_to_dispatched(
                            0, h.last_pid_input)
                try:
                    await _record_power_change(
                        zone_id=h.zone_id, heater_id=h.id,
                        device_code=h.device_code, channel=h.channel,
                        power_pct=0,
                        setpoint_c=h.pid.setpoint if h.pid else None,
                        pid_input_c=h.last_pid_input,
                        source='emergency_stop',
                        note='dừng nóng khẩn cấp — latch tới khi release',
                    )
                    h.last_power_pct_recorded = 0
                except Exception as e:
                    logger.debug(f"estop audit insert failed: {e}")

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
                heater_rows=[
                    {"heater_id": h.id, "channel": h.channel,
                     "power_pct": standby_pct, "pid_input_c": None}
                    for h in hs
                ],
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
        Float → lock to that °C. Clamped into the operator band
        [MANUAL_SP_MIN_C, MANUAL_SP_MAX_C] (28–35 °C, spec 2026-12-05).

        Audit logged to heater_setpoint_history + brooder_power_history.
        Retained /setpoint topic re-published (single value = average
        across the device's heaters for firmware compat).
        """
        setpoint = _validated_manual_setpoint(setpoint, f"heater {heater_id}")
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


    # ─── S2 (2026-12-06): open-loop test mode ─────────────────────
    # The weekend experiment tool: hold a zone at a fixed % for hours to
    # measure the cooling constant k (standby-style 40% × 6h), or step
    # 40→90% to identify G/τ. Machinery is standby's (pinned output,
    # controller state-synced every tick so exit snaps cleanly) but the
    # run is ALWAYS time-bounded (60 s–4 h) and persisted under
    # kind='test_mode' — a restart mid-experiment resumes the run instead
    # of silently handing the zone back to the PID and corrupting the
    # curve. Priority: boost > standby > TEST > MANIFEST > PLUS TIME.

    async def activate_test_mode(self, zone_id: int, power_pct: int,
                                 duration_s: int, *,
                                 activated_by: Optional[str] = None,
                                 note: Optional[str] = None) -> Dict:
        """Start (duration_s > 0) or cancel (duration_s <= 0) a run."""
        if power_pct < 0 or power_pct > 100:
            raise ValueError("power_pct must be 0..100")
        if duration_s <= 0:
            was_active = self._test.pop(zone_id, None) is not None
            if was_active:
                logger.info(f"HeaterController test mode: zone={zone_id} cancelled")
            await self._clear_override(zone_id, "test_mode")
            return self.get_test_mode_state(zone_id)
        if duration_s < TEST_MODE_MIN_S or duration_s > TEST_MODE_MAX_S:
            raise ValueError(
                f"duration_s must be {TEST_MODE_MIN_S}..{TEST_MODE_MAX_S}")
        now = datetime.now(timezone.utc)
        until = now + timedelta(seconds=duration_s)
        self._test[zone_id] = {
            "until": until,
            "power_pct": int(power_pct),
            "started_at": now,
            "note": note,
            "activated_by": activated_by,
        }
        await self._persist_override(
            zone_id, "test_mode",
            power_pct=int(power_pct), until_at=until, started_at=now,
            activated_by=activated_by, note=note or "test-mode",
        )
        logger.info(
            "TEST MODE zone=%s: %s%% for %ss by=%s note=%s",
            zone_id, power_pct, duration_s, activated_by, note,
        )
        return self.get_test_mode_state(zone_id)

    def get_test_mode_state(self, zone_id: int) -> Dict:
        info = self._test.get(zone_id)
        if info is not None and info["until"] <= datetime.now(timezone.utc):
            self._expire_test(zone_id, reason="hết hạn theo until")
            info = None
        if info is None:
            return {"zone_id": zone_id, "test_mode_active": False,
                    "test_power_pct": None, "test_until": None,
                    "seconds_remaining": None, "note": None}
        return {
            "zone_id": zone_id,
            "test_mode_active": True,
            "test_power_pct": int(info["power_pct"]),
            "test_until": info["until"].isoformat(),
            "seconds_remaining": int(
                (info["until"] - datetime.now(timezone.utc)).total_seconds()),
            "started_at": (info["started_at"].isoformat()
                           if info.get("started_at") else None),
            "note": info.get("note"),
        }

    def _expire_test(self, zone_id: int, *, reason: str) -> None:
        """Pop an expired test run + clear its row (fire-and-forget from
        sync call sites — same safe pattern as _expire_boost)."""
        if self._test.pop(zone_id, None) is None:
            return
        logger.info("HeaterController test mode zone=%s expired (%s)",
                    zone_id, reason)
        try:
            asyncio.get_running_loop().create_task(
                self._clear_override(zone_id, "test_mode"))
        except RuntimeError:
            pass  # no loop (unit test) — row self-heals via until_at

    def _test_active_for_heater(self, h: Heater) -> Optional[int]:
        info = self._test.get(h.zone_id)
        if info is None:
            return None
        if info["until"] <= datetime.now(timezone.utc):
            self._expire_test(h.zone_id, reason="hết hạn theo until")
            return None
        return int(info["power_pct"])

    # ─── 140 (2026-12-16): CAI NHIỆT — weaning ramp-down ───────────
    # Operator tool for heat weaning: instead of switching pans off at
    # full load (chicks shocked) or leaving heaters burning on an empty
    # brooder, the zone ramps DOWN at a fixed %/min to 0% and holds —
    # until the operator resumes. THERMAL state stays synced throughout
    # (wean branch above), so the learned p_ff survives and resume is
    # bumpless. No auto-expiry: "để đó" IS the feature; estop/boost/
    # standby/test still outrank it, and resume = DELETE via stop.

    async def activate_wean(self, zone_id: int, *, start: bool,
                            rate_pct_per_min: Optional[float] = None,
                            activated_by: Optional[str] = None,
                            note: Optional[str] = None) -> Dict:
        """start=True → begin ramp from the zone's CURRENT max level;
        start=False → stop weaning (resume normal control next tick)."""
        if not start:
            was = self._wean.pop(zone_id, None) is not None
            await self._clear_override(zone_id, "wean")
            if was:
                logger.info("CAI NHIỆT zone=%s: DỪNG — THERMAL chiếm lại "
                            "bumpless từ mức đang giữ", zone_id)
            return self.get_wean_state(zone_id)
        rate = (WEAN_DEFAULT_RATE_PCT_PER_MIN if rate_pct_per_min is None
                else float(rate_pct_per_min))
        if not (WEAN_MIN_RATE <= rate <= WEAN_MAX_RATE):
            raise ValueError(
                f"rate_pct_per_min must be {WEAN_MIN_RATE}..{WEAN_MAX_RATE}")
        heaters = [h for h in self.heaters.values()
                   if h.zone_id == zone_id and h.enabled]
        if not heaters:
            raise ValueError("Zone không có heater đang bật — không cần cai nhiệt")
        from_pct = float(max((h.last_power_pct or 0) for h in heaters))
        now = datetime.now(timezone.utc)
        self._wean[zone_id] = {
            "from_pct": from_pct,
            "rate_pct_per_min": rate,
            "started_at": now,
            "activated_by": activated_by,
            "note": note,
        }
        # power_pct column carries the ramp START; note carries the rate
        # (restore re-derives level from wall clock — restart-safe).
        await self._persist_override(
            zone_id, "wean", power_pct=int(from_pct), started_at=now,
            activated_by=activated_by,
            note=f"rate={rate}" + (f" | {note}" if note else ""),
        )
        logger.info("CAI NHIỆT zone=%s: %.0f%% −%.1f%%/phút → 0%% (by %s)",
                    zone_id, from_pct, rate, activated_by or "anonymous")
        return self.get_wean_state(zone_id)

    def get_wean_state(self, zone_id: int) -> Dict:
        info = self._wean.get(zone_id)
        if info is None:
            return {"zone_id": zone_id, "wean_active": False,
                    "wean_pct": None, "from_pct": None,
                    "rate_pct_per_min": None, "since": None,
                    "holding_zero": False}
        elapsed = (datetime.now(timezone.utc)
                   - info["started_at"]).total_seconds()
        level = wean_level_pct(info["from_pct"],
                               info["rate_pct_per_min"], elapsed)
        return {
            "zone_id": zone_id,
            "wean_active": True,
            "wean_pct": int(round(level)),
            "from_pct": info["from_pct"],
            "rate_pct_per_min": info["rate_pct_per_min"],
            "since": info["started_at"].isoformat(),
            "holding_zero": level <= 0.0,
        }

    def _wean_active_for_heater(self, h: Heater) -> Optional[float]:
        info = self._wean.get(h.zone_id)
        if info is None:
            return None
        elapsed = (datetime.now(timezone.utc)
                   - info["started_at"]).total_seconds()
        return wean_level_pct(info["from_pct"],
                              info["rate_pct_per_min"], elapsed)

    # ─── 140: adaptive-FF experience persistence ───────────────────

    async def _persist_thermal_state(self, heater_id: int,
                                     p_ff: Optional[float],
                                     integral: float) -> None:
        """Fire-and-forget UPSERT of the provisional baseline pair."""
        if not db.pool or p_ff is None:
            return
        try:
            await db.execute(
                """
                INSERT INTO brooder_heater_thermal_state
                    (heater_id, p_ff_adaptive, integral_pct, updated_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (heater_id) DO UPDATE SET
                    p_ff_adaptive = EXCLUDED.p_ff_adaptive,
                    integral_pct  = EXCLUDED.integral_pct,
                    updated_at    = NOW()
                """,
                heater_id, float(p_ff), float(integral),
            )
        except Exception as e:
            logger.debug("thermal-state persist failed (heater=%s): %s",
                         heater_id, e)

    async def _restore_thermal_state(self) -> None:
        """Startup read (one pass, tiny table): seed heaters whose zone
        has NO trustworthy fitted model — a real model always wins, the
        seed only spares the provisional learner a re-anchoring race."""
        if not db.pool:
            return
        try:
            rows = await db.fetch(
                "SELECT heater_id, p_ff_adaptive, integral_pct "
                "FROM brooder_heater_thermal_state"
            )
        except Exception as e:
            logger.debug("thermal-state restore skipped: %s", e)
            return
        seeded = 0
        for r in rows:
            h = self.heaters.get(int(r["heater_id"]))
            if h is None or r["p_ff_adaptive"] is None:
                continue
            model = self._zone_models.get(h.zone_id)
            if model is not None and not self.zone_model_staleness(h.zone_id):
                continue                      # fitted model outranks memory
            if h.thermal_pid is not None:
                continue                      # controller already running
            h._thermal_seed = (float(r["p_ff_adaptive"]),
                               float(r["integral_pct"] or 0.0))
            seeded += 1
        if seeded:
            logger.info("THERMAL adaptive baseline queued for %d heater(s) "
                        "— seeded at first tick", seeded)

    async def _force_test_publish(self, zone_id: int) -> None:
        """Push the test power immediately (mirror of
        _force_standby_publish — don't wait for the next telemetry tick).
        """
        info = self._test.get(zone_id)
        if info is None:
            return
        now = datetime.now(timezone.utc)
        test_pct = int(info["power_pct"])
        by_device: Dict[str, List[Heater]] = {}
        for h in self.heaters.values():
            if h.zone_id != zone_id or not h.enabled:
                continue
            by_device.setdefault(h.device_code, []).append(h)
        for code, hs in by_device.items():
            channels = {f"ch{h.channel}": test_pct for h in hs}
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
                "test_mode": True,
            }
            payload_out["cmd_id"] = cmd_ack_tracker.register_send(
                device_code=code, channel=0,
                zone_id=zone_id, heater_id=None,
                power_pct=avg, setpoint_c=max_sp,
                pid_input_c=None, source='test_mode',
                heater_rows=[
                    {"heater_id": h.id, "channel": h.channel,
                     "power_pct": test_pct, "pid_input_c": None}
                    for h in hs
                ],
            )
            topic = f"cfarm/brooder-{code}/power"
            try:
                mqtt_client.publish(topic, payload_out, qos=1)
            except Exception as e:
                logger.debug(f"HeaterController test publish {code} failed: {e}")
            for h in hs:
                h.last_power_pct = test_pct
                h.last_published_at = now
                try:
                    await _record_power_change(
                        zone_id=h.zone_id, heater_id=h.id,
                        device_code=h.device_code, channel=h.channel,
                        power_pct=test_pct,
                        setpoint_c=h.pid.setpoint if h.pid else None,
                        pid_input_c=None,
                        source='test_mode',
                        note='test mode open-loop — kích hoạt',
                    )
                    h.last_power_pct_recorded = test_pct
                except Exception as e:
                    logger.debug(f"test mode audit insert failed: {e}")

    # ─── S2 (2026-12-06): knowledge layer — env verdict + zone model ──
    #
    # Two background jobs, neither in the control path:
    #   _env_classify_loop (300 s): classify_env per zone → cache +
    #     brooder_zone_env_state (the UI verdict chip reads the cache via
    #     env_state(); S5's overview endpoint too).
    #   _model_fit_loop (daily 03:17 VN): regress brooder_ambient_log over
    #     a rolling 14-day window → new brooder_zone_model row (old row
    #     demoted, never overwritten — full fit history) → cache refresh.
    #     Rejected fits keep the old model and record the reason in
    #     env_state.fit_note.

    def zone_model(self, zone_id: int) -> Optional[ZoneModelFit]:
        """Current fitted model for a zone (cache — tick/FF never hits DB)."""
        return self._zone_models.get(zone_id)

    def env_state(self, zone_id: int) -> Optional[Dict]:
        """Latest verdict dict for a zone (cache; None before first pass)."""
        return self._env_state.get(zone_id)

    def env_states(self) -> Dict[int, Dict]:
        return dict(self._env_state)

    # ─── S3 (2026-12-06): ThermalController input helpers ──────────────

    def _thermal_enabled_for_heater(self, h) -> bool:
        """Per-zone kill-switch (brooder_zones.thermal_enabled, migration
        126). False → the old MANIFEST/PLUS TIME chain is untouched.
        Reads the in-memory Zone object — reload happens on the 60 s
        periodic zone load, and the thermal route flips it immediately."""
        z = zone_controller.zones.get(h.zone_id)
        return bool(z is not None and z.thermal_enabled)

    def _thermal_inputs_for_heater(self, h) -> Tuple[Optional[float], Optional[str]]:
        """(p_ff, env_class) for one tick — ALL from the S2 in-memory
        caches; the tick never touches the DB.

        p_ff is missing (None) until the zone has a model AND an ambient
        reading — ThermalController then holds the last dispatched level
        and freezes the integral, never a blind default.
        """
        model = self._zone_models.get(h.zone_id)
        t_amb = (self._ambient or {}).get("temperature_c")
        # S7 (2026-12-08): a model that predates the current flock (or the
        # fit job died) must not lie to the feed-forward — p_ff → None
        # degrades ThermalController to P+I HOLD (documented safe path).
        if model is not None and self.zone_model_staleness(h.zone_id):
            model = None
        p_ff = None
        if model is not None and t_amb is not None:
            try:
                p_ff = model.p_star(h.current_setpoint(), float(t_amb))
            except Exception:
                p_ff = None
        env = (self._env_state.get(h.zone_id) or {}).get("env_class")
        return p_ff, env

    async def set_thermal_enabled(self, zone_id: int, enabled: bool,
                                  updated_by: str = "") -> bool:
        """Flip a zone onto/off the unified ThermalController. Rollback
        path: next tick after the flip falls back to the previous
        controller bumplessly (override-style branches sync state to the
        dispatched value every tick)."""
        await db.execute(
            "UPDATE brooder_zones SET thermal_enabled = $2 WHERE id = $1",
            zone_id, bool(enabled),
        )
        z = zone_controller.zones.get(zone_id)
        if z is not None:
            z.thermal_enabled = bool(enabled)
        logger.info("Zone %s: THERMAL %s (by %s)", zone_id,
                    "BẬT — chuyển sang ThermalController" if enabled
                    else "tắt — về chuỗi MANIFEST/PLUS TIME",
                    updated_by or "anonymous")
        return bool(enabled)

    async def release_to_thermal(self, zone_id: int, *,
                                 activated_by: Optional[str] = None) -> Dict:
        """Hủy MỌI lệnh chủ động của zone và trao quyền điều khiển lại cho
        THERMAL (nút "Trao quyền THERMAL", 2026-12-16).

        Dọn theo chiều ưu tiên ≥ THERMAL: boost, standby, test mode,
        wean, manifest — pop in-memory + _clear_override row DB; sau đó BẬT
        thermal_enabled nếu zone đang tắt THERMAL. Tick kế tiếp (~5s)
        ThermalController chiếm lại, slew mượt từ mức đang chạy.

        KHÔNG đụng:
          • emergency_stop — chốt an toàn do admin nhả RIÊNG (require_admin);
            clear ngầm sẽ phá gating nên chỉ trả về cảnh báo.
          • manual_setpoint / fallback_delta — đó là MỤC TIÊU nhiệt, không
            phải lệnh ép công suất; THERMAL vẫn cần chúng để biết aim tới đâu.

        Best-effort: DB lỗi chỉ log (in-memory override vẫn bị pop → mất ép
        ngay lập tức). Trả về tóm tắt những gì đã hủy.
        """
        estop_active = zone_id in self._estop
        cleared: List[str] = []
        if self._boost.pop(zone_id, None) is not None:
            await self._clear_override(zone_id, "boost")
            cleared.append("boost")
        if self._standby.pop(zone_id, None) is not None:
            await self._clear_override(zone_id, "standby")
            cleared.append("standby")
        if self._test.pop(zone_id, None) is not None:
            await self._clear_override(zone_id, "test_mode")
            cleared.append("test_mode")
        if self._wean.pop(zone_id, None) is not None:
            await self._clear_override(zone_id, "wean")
            cleared.append("wean")
        if self._manifest.pop(zone_id, None) is not None:
            cleared.append("manifest")
        z = zone_controller.zones.get(zone_id)
        thermal_on = bool(z is not None and z.thermal_enabled)
        if z is not None and not thermal_on:
            thermal_on = await self.set_thermal_enabled(
                zone_id, True, updated_by=activated_by or "release_to_thermal")
        logger.info("RELEASE-TO-THERMAL zone=%s cleared=%s by=%s%s",
                    zone_id, cleared, activated_by or "anonymous",
                    " (ESTOP still latched!)" if estop_active else "")
        return {
            "zone_id": zone_id,
            "cleared": cleared,
            "thermal_enabled": thermal_on,
            "emergency_stop_active": estop_active,
            "note": ("Zone vẫn đang DỪNG NÓNG — THERMAL chưa chiếm lại; "
                     "nhờ admin nhả dừng nóng riêng.") if estop_active
                    else "Đã trao quyền — THERMAL chiếm lại ở tick kế tiếp (~5s).",
        }

    async def reload_zone_models(self) -> None:
        if not db.pool:
            return
        rows = await db.fetch(
            "SELECT zone_id, a_pct, b_pct_per_c, r2, n, age_band, source, "
            "       fit_at "
            "FROM brooder_zone_model WHERE is_current"
        )

        def _dt(v):
            if not isinstance(v, datetime):
                return None
            return v if v.tzinfo else v.replace(tzinfo=timezone.utc)

        models: Dict[int, ZoneModelFit] = {}
        for r in rows:
            models[int(r["zone_id"])] = ZoneModelFit(
                a_pct=float(r["a_pct"]),
                b_pct_per_c=float(r["b_pct_per_c"]),
                r2=float(r["r2"]) if r["r2"] is not None else 0.0,
                n=int(r["n"]) if r["n"] is not None else 0,
                age_band=r["age_band"],
                source=r["source"],
                fit_at=_dt(r["fit_at"]),
            )
        self._zone_models = models
        # S7: latest cycle start per active zone's barn (VN midnight →
        # aware datetime; date resolution is plenty for a 14-day window).
        try:
            flock_rows = await db.fetch(
                """
                SELECT z.id AS zone_id,
                       (SELECT c.start_date FROM cycles c
                         WHERE c.barn_id = z.barn_id
                         ORDER BY c.start_date DESC LIMIT 1) AS started
                FROM brooder_zones z WHERE z.is_active
                """
            )
            vn_midnight = timezone(timedelta(hours=7))
            self._zone_flock_start = {
                int(r["zone_id"]): datetime(r["started"].year,
                                            r["started"].month,
                                            r["started"].day,
                                            tzinfo=vn_midnight)
                for r in flock_rows if r["started"] is not None
            }
        except Exception as e:
            logger.warning("zone flock-start refresh failed: %s", e)
        logger.info(
            "HeaterController: zone models loaded: %s",
            {z: (round(m.a_pct, 1), round(m.b_pct_per_c, 1), m.source,
                 self.zone_model_staleness(z))
             for z, m in models.items()},
        )

    def zone_model_staleness(self, zone_id: int) -> Optional[str]:
        """S7: why zone's current model must NOT feed p_ff (None = OK).
        Pure cache reads — safe on every tick and from routes/dashboard."""
        model = self._zone_models.get(zone_id)
        if model is None:
            return None   # no model at all — the None-p_ff path already
                          # covers it; staleness is about a LYING model
        from src.iot.thermal_model import model_staleness
        return model_staleness(model.fit_at,
                               self._zone_flock_start.get(zone_id))

    def _zone_env_inputs(self, zone_id: int,
                         now_utc: datetime) -> Optional[Dict]:
        """Collect classify_env inputs for one zone from in-memory state.
        None when the zone has no enabled heaters here.
        """
        hs = [h for h in self.heaters.values()
              if h.zone_id == zone_id and h.enabled]
        if not hs:
            return None
        try:
            sp = max(h.current_setpoint() for h in hs)
        except Exception:
            sp = None
        freshest = None
        for h in hs:
            if h.last_pid_input is None:
                continue
            if freshest is None or (h.last_pid_input_at or datetime.min.replace(tzinfo=timezone.utc)) > (freshest.last_pid_input_at or datetime.min.replace(tzinfo=timezone.utc)):
                freshest = h
        measured = freshest.last_pid_input if freshest else None
        last_at = freshest.last_pid_input_at if freshest else None
        age_s = ((now_utc - last_at).total_seconds()
                 if last_at is not None else None)
        ps = [h.last_power_pct for h in hs if h.last_power_pct is not None]
        p_avg = sum(ps) / len(ps) if ps else None
        err_c = (sp - measured
                 if sp is not None and measured is not None else None)
        t_amb = (self._ambient or {}).get("temperature_c")
        return {"sp_c": sp, "t_zone_c": measured, "err_c": err_c,
                "p_avg": p_avg, "age_s": age_s, "t_amb_c": t_amb}

    @staticmethod
    def _env_reason(env: str, vn, inp: Dict) -> str:
        """Short Vietnamese reason shown next to the verdict chip."""
        from src.iot.thermal_model import _in_hour_window, ENV_HOT_MORNING, ENV_HOT_EVENING
        p = inp.get("p_avg")
        err = inp.get("err_c")
        if env == "env_hot":
            if _in_hour_window(vn.hour, *ENV_HOT_MORNING) or \
                    _in_hour_window(vn.hour, *ENV_HOT_EVENING):
                return "Khung nắng (9–14h / 19–21h) — nhiệt tăng do trời"
            return (f"Nhiệt môi trường ≈ setpoint, công suất thấp"
                    f"{' (%.0f%%)' % p if p is not None else ''}")
        if env == "capacity_gap":
            return (f"P trung bình {p:.0f}% đang chạm trần mà vẫn thiếu "
                    f"{err:.1f} °C — hạn chế phần cứng")
        if env == "control_error":
            return (f"Khung sưởi đêm, P giữa {p:.0f}% nhưng lệch "
                    f"{err:+.1f} °C — bộ điều khiển chưa đạt")
        if env == "sensor_stale":
            mins = int((inp.get("age_s") or 0) // 60)
            return f"Cảm biến nhiệt không có dữ liệu mới {mins}′"
        return "Nhiệt độ trong mục tiêu"

    async def _env_classify_once(self, now_vn=None) -> None:
        from src.utils.timezone import now_hcm
        now_utc = datetime.now(timezone.utc)
        vn = now_vn or now_hcm()
        zones = {h.zone_id for h in self.heaters.values()
                 if h.zone_id is not None}
        for zid in sorted(zones):
            inp = self._zone_env_inputs(zid, now_utc)
            if inp is None:
                continue
            env = classify_env(
                vn, err_c=inp["err_c"], t_amb_c=inp["t_amb_c"],
                sp_c=inp["sp_c"], p_avg=inp["p_avg"], age_s=inp["age_s"],
            )
            note = self._env_reason(env, vn, inp)
            self._env_state[zid] = {
                "zone_id": zid, "env_class": env, "note": note,
                "classified_at": now_utc.isoformat(),
                "err_c": inp["err_c"], "t_amb_c": inp["t_amb_c"],
                "sp_c": inp["sp_c"], "p_avg": inp["p_avg"],
            }
            if not db.pool:
                continue
            try:
                await db.execute(
                    """
                    INSERT INTO brooder_zone_env_state
                        (zone_id, env_class, classified_at, err_c, t_amb_c,
                         sp_c, p_avg, note, updated_at)
                    VALUES ($1, $2, NOW(), $3, $4, $5, $6, $7, NOW())
                    ON CONFLICT (zone_id) DO UPDATE SET
                        env_class     = EXCLUDED.env_class,
                        classified_at = NOW(),
                        err_c         = EXCLUDED.err_c,
                        t_amb_c       = EXCLUDED.t_amb_c,
                        sp_c          = EXCLUDED.sp_c,
                        p_avg         = EXCLUDED.p_avg,
                        note          = EXCLUDED.note,
                        updated_at    = NOW()
                    """,
                    zid, env, inp["err_c"], inp["t_amb_c"], inp["sp_c"],
                    inp["p_avg"], note,
                )
            except Exception as e:
                logger.warning("env_state upsert zone=%s failed: %s", zid, e)

    async def _env_classify_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(ENV_CLASSIFY_FIRST_DELAY_S
                                    if not self._env_state
                                    else ENV_CLASSIFY_INTERVAL_S)
                await self._env_classify_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"env classify loop error: {e}", exc_info=True)
                await asyncio.sleep(30)

    def _seconds_until_next_fit(self, now_vn=None) -> float:
        from src.utils.timezone import now_hcm
        vn = now_vn or now_hcm()
        target = vn.replace(hour=MODEL_FIT_HOUR_VN, minute=MODEL_FIT_MIN_VN,
                            second=0, microsecond=0)
        if target <= vn:
            target += timedelta(days=1)
        return (target - vn).total_seconds()

    async def _model_fit_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self._seconds_until_next_fit())
                await self.run_zone_model_fits()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"model fit loop error: {e}", exc_info=True)
                await asyncio.sleep(300)

    async def run_zone_model_fits(self) -> Dict[int, bool]:
        """Nightly entry point (also callable from routes/tests)."""
        zones = {h.zone_id for h in self.heaters.values()
                 if h.zone_id is not None}
        out: Dict[int, bool] = {}
        for zid in sorted(zones):
            out[zid] = await self.fit_zone_model_job(zid)
        return out

    async def fit_zone_model_job(self, zone_id: int) -> bool:
        """Fit P~ΔT from the last 14 days of brooder_ambient_log.

        Success: demote the current row + insert the new one inside one
        transaction, refresh the cache. Rejection keeps the old model and
        records why in env_state.fit_note.
        """
        from src.iot.thermal_model import FIT_MIN_N, FIT_MIN_R2
        if not db.pool:
            return False
        try:
            rows = await db.fetch(
                "SELECT time, power_pct, setpoint_c, t_ambient_c, env_class "
                "FROM brooder_ambient_log "
                "WHERE zone_id = $1 AND time >= NOW() - make_interval(days => $2) "
                "ORDER BY time",
                zone_id, FIT_LOOKBACK_DAYS,
            )
        except Exception as e:
            logger.warning("model fit: ambient_log read zone=%s failed: %s",
                           zone_id, e)
            return False
        samples = [{
            "ts": r["time"],
            "power_pct": (float(r["power_pct"])
                          if r["power_pct"] is not None else None),
            "sp_c": (float(r["setpoint_c"])
                     if r["setpoint_c"] is not None else None),
            "t_amb_c": (float(r["t_ambient_c"])
                        if r["t_ambient_c"] is not None else None),
            "env": r["env_class"],
        } for r in rows]
        fit = fit_zone_model(samples, fit_at=datetime.now(timezone.utc))
        if fit is None:
            try:
                await db.execute(
                    "UPDATE brooder_zone_env_state "
                    "SET fit_note = $2, updated_at = NOW() WHERE zone_id = $1",
                    zone_id,
                    f"Fit 14 ngày bị loại: cần ≥{FIT_MIN_N} mẫu ổn định "
                    f"và R² ≥ {FIT_MIN_R2} (dữ liệu thô: {len(samples)} dòng)",
                )
            except Exception as e:
                logger.debug("fit_note write zone=%s failed: %s", zone_id, e)
            logger.info("model fit zone=%s: rejected (%d raw samples)",
                        zone_id, len(samples))
            return False
        try:
            async with db.transaction() as conn:
                await conn.execute(
                    "UPDATE brooder_zone_model SET is_current = FALSE "
                    "WHERE zone_id = $1 AND is_current",
                    zone_id,
                )
                await conn.execute(
                    "INSERT INTO brooder_zone_model "
                    "(zone_id, a_pct, b_pct_per_c, r2, n, age_band, source, "
                    " is_current, fit_at, note) "
                    "VALUES ($1, $2, $3, $4, $5, $6, 'fit', TRUE, $7, $8)",
                    zone_id, fit.a_pct, fit.b_pct_per_c, fit.r2, fit.n,
                    fit.age_band, fit.fit_at,
                    f"Rolling {FIT_LOOKBACK_DAYS} ngày, cửa sổ steady",
                )
                await conn.execute(
                    "UPDATE brooder_zone_env_state SET fit_note = NULL, "
                    "       updated_at = NOW() WHERE zone_id = $1",
                    zone_id,
                )
        except Exception as e:
            logger.warning("model fit: write zone=%s failed: %s", zone_id, e)
            return False
        self._zone_models[zone_id] = fit
        logger.info(
            "model fit zone=%s: a=%.1f%% b=%.1f%%/°C R²=%.2f n=%d",
            zone_id, fit.a_pct, fit.b_pct_per_c, fit.r2, fit.n,
        )
        return True


# ============================================================
# Module-level singleton (HeaterController)
# ============================================================

heater_controller = HeaterController()