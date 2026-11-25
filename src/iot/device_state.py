"""Shared device-state taxonomy for v1.4.6+ firmware (brooder + future types).

Houses the reset-reason and sensor-state vocabularies that firmware publishes
and server-side listeners consume. Lives outside mqtt_listener / brooder_service
so the constants aren't tangled with the listener's session/state machinery
and can be reused by any device controller.
"""

from __future__ import annotations

from dataclasses import dataclass


# Firmware publishes reset_reason as one of these short strings.
# Anything outside this set means the device booted abnormally (WDT,
# brownout, panic) and should be surfaced on the dashboard. Mirror this
# in migration 084's `idx_devices_abnormal_reset` predicate to keep alert
# sweeps consistent.
EXPECTED_RESET_REASONS = frozenset({"power_on", "external", "software"})


@dataclass
class DeviceStateCounters:
    """v1.4.6 device-state counters reported in every heartbeat.

    Bundled into a dataclass to avoid 11 positional parameters threading
    through _apply_heartbeat_update + 2 call sites + the auto-discovery
    INSERT. New counters added to firmware v1.4.7+ should extend this
    dataclass and the SQL helpers (`_apply_heartbeat_update`,
    `_insert_new_device`) — no signature changes elsewhere.

    Counter semantics:
      - Persistent counters (boot_count, wdt_reset_count, brownout_count,
        panic_count, max_uptime_s) live in firmware RTC memory and only
        grow over time. Server uses GREATEST() so out-of-order packets
        don't decrease the value.
      - Runtime counters (i2c_error_count, i2c_recovery_count,
        wifi_disconnect_count, mqtt_disconnect_count) live in firmware
        RAM and reset on power-cycle. A value going DOWN is legitimate,
        so server does direct assignment.
      - Discrete-state fields (reset_reason, sensor_state, heap_min) use
        COALESCE() so older firmware that omits them leaves the existing
        DB value intact.
    """
    reset_reason: str | None = None
    boot_count: int = 0
    wdt_reset_count: int = 0
    brownout_count: int = 0
    panic_count: int = 0
    max_uptime_s: int = 0
    i2c_error_count: int = 0
    i2c_recovery_count: int = 0
    wifi_disconnect_count: int = 0
    mqtt_disconnect_count: int = 0
    sensor_state: str | None = None
    heap_min: int | None = None


def extract_device_state(payload: dict) -> DeviceStateCounters:
    """Extract v1.4.6 device-state counters from a firmware heartbeat payload.

    Defensive against malformed payloads: missing fields → defaults,
    string values → clamped/truncated, integer values → coerced via int().
    Older firmware (pre-v1.4.6) returns the default zero/None values.
    """
    def _opt_str(value, max_len=32):
        if value is None:
            return None
        return str(value)[:max_len]

    def _opt_int(value):
        if value is None:
            return 0
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def _opt_int_nullable(value):
        # heap_min is nullable — firmware may omit on very first heartbeat
        # before any allocation has happened. Returns None in that case so
        # the COALESCE in SQL keeps the existing column value.
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    return DeviceStateCounters(
        reset_reason=_opt_str(payload.get("reset_reason")),
        boot_count=_opt_int(payload.get("boot_count")),
        wdt_reset_count=_opt_int(payload.get("wdt_reset_count")),
        brownout_count=_opt_int(payload.get("brownout_count")),
        panic_count=_opt_int(payload.get("panic_count")),
        max_uptime_s=_opt_int(payload.get("max_uptime_s")),
        i2c_error_count=_opt_int(payload.get("i2c_error_count")),
        i2c_recovery_count=_opt_int(payload.get("i2c_recovery_count")),
        wifi_disconnect_count=_opt_int(payload.get("wifi_disconnect_count")),
        mqtt_disconnect_count=_opt_int(payload.get("mqtt_disconnect_count")),
        sensor_state=_opt_str(payload.get("sensor_state")),
        heap_min=_opt_int_nullable(payload.get("heap_min")),
    )
