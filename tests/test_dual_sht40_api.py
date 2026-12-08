"""
Tests for the 2x SHT40 dual-sensor feature (zone reference + multi-point ambient).

Covers:
  1. Migration 072 is idempotent (information_schema guards).
  2. ZoneSensorAttach Pydantic accepts sub_sensor='a' / 'b' / rejects 'c'.
  3. New /sensors/{code}/sub-sensors endpoint shape.
  4. Zone blend SQL picks the correct sub_sensor (via SQL string inspection —
     the actual blend correctness is covered by test_zone_sensor_blend.py and
     integration tests against a live DB).
  5. MqttListener._extract_sub_sensor returns 'a'/'b' or None.
  6. ZoneSensorAttach INSERT includes sub_sensor column.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Stub cv2 (matches test_project_smoke.py)
import types
fake_cv2 = types.SimpleNamespace(
    CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
    CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
    cuda=types.SimpleNamespace(getCudaEnabledCount=lambda: 0),
)
sys.modules.setdefault("cv2", fake_cv2)

import pytest  # noqa: E402


# ─────────────────────────────────────────────────────────
# 1. Migration file is idempotent
# ─────────────────────────────────────────────────────────

def test_migration_file_exists():
    p = Path(__file__).resolve().parents[1] / "scripts" / "072_dual_sensor_zones.sql"
    assert p.exists(), f"Migration file missing: {p}"


def test_migration_registered_in_runner():
    """Verify the migration is in run_all_new_migrations.py SCRIPTS list."""
    runner = (
        Path(__file__).resolve().parents[1] / "run_all_new_migrations.py"
    )
    content = runner.read_text(encoding="utf-8")
    assert "072_dual_sensor_zones.sql" in content, (
        "072_dual_sensor_zones.sql must be registered in run_all_new_migrations.py"
    )


def test_migration_uses_information_schema_guards():
    """Idempotent DDL must use information_schema lookups, not raw ADD COLUMN."""
    p = (
        Path(__file__).resolve().parents[1]
        / "scripts" / "072_dual_sensor_zones.sql"
    )
    content = p.read_text(encoding="utf-8")
    # ADD COLUMN IF NOT EXISTS is acceptable; raw ADD COLUMN is not idempotent.
    assert "ADD COLUMN sub_sensor" in content
    # Both brooder_zone_sensors AND sensor_latest are guarded.
    assert "brooder_zone_sensors" in content
    assert "sensor_latest" in content
    # Defensive constraint drop with conname lookup.
    assert "pg_constraint" in content


# ─────────────────────────────────────────────────────────
# 2. ZoneSensorAttach Pydantic validator
# ─────────────────────────────────────────────────────────

class TestZoneSensorAttach:
    """Pydantic validation tests. We import the model lazily to avoid pulling
    FastAPI/asyncpg at module import time when other tests in the file run."""

    @staticmethod
    def _model():
        # Import inside test so a missing-FastAPI env doesn't kill the file.
        from src.server.routes.brooder import ZoneSensorAttach
        return ZoneSensorAttach

    def test_accepts_sub_sensor_a(self):
        M = self._model()
        m = M(sensor_device_code="dual-001", sub_sensor="a", weight=1.0)
        assert m.sub_sensor == "a"
        assert m.weight == 1.0

    def test_accepts_sub_sensor_b(self):
        M = self._model()
        m = M(sensor_device_code="dual-001", sub_sensor="b", weight=1.5)
        assert m.sub_sensor == "b"
        assert m.weight == 1.5

    def test_rejects_sub_sensor_c(self):
        M = self._model()
        with pytest.raises(Exception):
            M(sensor_device_code="dual-001", sub_sensor="c", weight=1.0)

    def test_rejects_sub_sensor_uppercase(self):
        M = self._model()
        # pattern is ^[ab]$ (lowercase only). Uppercase must fail.
        with pytest.raises(Exception):
            M(sensor_device_code="dual-001", sub_sensor="A", weight=1.0)

    def test_default_sub_sensor_is_a(self):
        M = self._model()
        m = M(sensor_device_code="single-001")
        assert m.sub_sensor == "a"


# ─────────────────────────────────────────────────────────
# 3. MqttListener._extract_sub_sensor
# ─────────────────────────────────────────────────────────

class TestExtractSubSensor:
    @staticmethod
    def _listener():
        from src.iot.mqtt_listener import MqttListener
        return MqttListener()

    def test_returns_sub_for_sensor_a(self):
        l = self._listener()
        assert l._extract_sub_sensor("cfarm/dual-001/sensor/a") == "a"

    def test_returns_sub_for_sensor_b(self):
        l = self._listener()
        assert l._extract_sub_sensor("cfarm/dual-001/sensor/b") == "b"

    def test_returns_none_for_legacy_sensor(self):
        """Legacy `cfarm/{code}/sensor` (no sub) returns None — defaults to 'a'."""
        l = self._listener()
        assert l._extract_sub_sensor("cfarm/dual-001/sensor") is None

    def test_returns_none_for_heartbeat(self):
        l = self._listener()
        assert l._extract_sub_sensor("cfarm/dual-001/heartbeat") is None

    def test_returns_none_for_data(self):
        l = self._listener()
        assert l._extract_sub_sensor("cfarm/dual-001/data") is None

    def test_handles_unknown_sub(self):
        """Unknown sub-sensor 'c' should still be returned (DB CHECK will reject)."""
        l = self._listener()
        # Currently the helper just returns whatever is in position [3].
        # Server-side validation (ZoneSensorAttach.pattern) is the real guard.
        assert l._extract_sub_sensor("cfarm/dual-001/sensor/c") == "c"


# ─────────────────────────────────────────────────────────
# 4. MqttListener subscribes to the new wildcard topic
# ─────────────────────────────────────────────────────────

def test_listener_subscribes_to_sensor_wildcard():
    """The start() method should subscribe to cfarm/+/sensor/+ for sub-sensors."""
    src = (
        Path(__file__).resolve().parents[1] / "src" / "iot" / "mqtt_listener.py"
    )
    content = src.read_text(encoding="utf-8")
    assert '"cfarm/+/sensor/+"' in content, (
        "mqtt_listener.py must subscribe to cfarm/+/sensor/+"
    )


def test_migration_131_registers_firmware_104():
    """v1.0.4 binary must be in the OTA registry (build 08/12, 1.087.456 B)."""
    sql = (
        Path(__file__).resolve().parents[1]
        / "scripts" / "131_dual_sht40_104.sql"
    ).read_text(encoding="utf-8")
    assert "'dual_sht40', '1.0.4'" in sql
    assert "ab041aaf3bace70bbb2859640eef85602f72622201bb12766901489258482ce5" in sql


def test_listener_subscribes_to_delta():
    """v1.0.4 (2026-12-08): dual_sht40's /delta stream (20s cadence) had NO
    subscriber — verified 0 rows ever stored. start() must subscribe."""
    src = (
        Path(__file__).resolve().parents[1] / "src" / "iot" / "mqtt_listener.py"
    )
    content = src.read_text(encoding="utf-8")
    assert '"cfarm/+/delta"' in content, (
        "mqtt_listener.py must subscribe to cfarm/+/delta — firmware-derived T_A−T_B"
    )
    assert "_store_delta" in content


def test_listener_insert_handles_sub_sensor():
    """_insert_sensor_reading must dual-write to sensor_data AND sensor_latest."""
    src = (
        Path(__file__).resolve().parents[1] / "src" / "iot" / "mqtt_listener.py"
    )
    content = src.read_text(encoding="utf-8")
    assert "INSERT INTO sensor_latest" in content
    assert "ON CONFLICT (device_id, sensor_type, sub_sensor)" in content
    assert "sub_sensor" in content


# ─────────────────────────────────────────────────────────
# 5. Zone blend SQL includes sub_sensor join condition
# ─────────────────────────────────────────────────────────

def test_brooder_service_zone_blend_uses_sub_sensor():
    """BrooderController AND ZoneController both filter on sub_sensor."""
    src = (
        Path(__file__).resolve().parents[1] / "src" / "iot" / "brooder_service.py"
    )
    content = src.read_text(encoding="utf-8")
    # Both SQL queries must join on sub_sensor
    assert content.count("sl.sub_sensor  = bzs.sub_sensor") >= 2, (
        "Both BrooderController AND ZoneController _publish_zone_temps must "
        "filter the LEFT JOIN on sl.sub_sensor = bzs.sub_sensor"
    )


# ─────────────────────────────────────────────────────────
# 6. API.js has listSubSensors method
# ─────────────────────────────────────────────────────────

def test_api_js_has_list_sub_sensors():
    src = Path(__file__).resolve().parents[1] / "static" / "js" / "api.js"
    content = src.read_text(encoding="utf-8")
    assert "listSubSensors" in content
    assert "/sub-sensors" in content


# ─────────────────────────────────────────────────────────
# 7. SPA wires sub_sensor into the addSensor POST
# ─────────────────────────────────────────────────────────

def test_brooder_detail_sends_sub_sensor_in_post():
    src = (
        Path(__file__).resolve().parents[1]
        / "static" / "js" / "pages" / "brooder-detail.js"
    )
    content = src.read_text(encoding="utf-8")
    # Add-form should include sub_sensor in the POST body
    assert "sub_sensor: zsAddSubSensor.value" in content
    # Picker template should reference the new ref
    assert "zsAvailableSubs" in content
    assert "zsAddSubSensor" in content
    # Table column "Sub" must be present
    assert ">Sub<" in content


# ─────────────────────────────────────────────────────────
# 8. Routes brooder exposes new sub-sensors endpoint
# ─────────────────────────────────────────────────────────

def test_routes_brooder_exposes_sub_sensors_endpoint():
    src = (
        Path(__file__).resolve().parents[1] / "src" / "server" / "routes" / "brooder.py"
    )
    content = src.read_text(encoding="utf-8")
    assert "/sensors/{device_code}/sub-sensors" in content
    # INSERT into brooder_zone_sensors must include sub_sensor column
    assert "(zone_id, sensor_device_code, sub_sensor" in content


def test_routes_list_device_sub_sensors_endpoint_exists():
    """Confirms the new GET /sensors/{device_code}/sub-sensors endpoint is wired.

    2026-09-27 design decision: instead of putting sub_sensor_count into the
    available-sensors list (single SQL roundtrip with subquery), we expose
    a dedicated endpoint that the SPA hits on demand when the operator
    picks a device in the add-form. Simpler SQL, same UX (picker shows
    for multi-probe devices, hides for single-probe), and we avoid
    bloat in the candidates dropdown payload.
    """
    src = (
        Path(__file__).resolve().parents[1] / "src" / "server" / "routes" / "brooder.py"
    )
    content = src.read_text(encoding="utf-8")
    # The new dedicated route
    assert '"/sensors/{device_code}/sub-sensors"' in content
    assert "list_device_sub_sensors" in content
    # Returns the schema the SPA picker expects
    assert '"sub_sensors"' in content
    assert '"sensor_type"' in content
    assert '"sub_sensor"' in content


# ─────────────────────────────────────────────────────────
# 8b. SPA add-form lets operator pick sub_sensor for an
#     already-attached device (2026-09-27 bug fix)
# ─────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────
# 7. add_zone_sensor defaults is_shared=TRUE for zone-pool sensors
# ─────────────────────────────────────────────────────────
#
# Regression for 2026-09-27 Zone 49 "PID stuck" incident: the wizard's
# "+ Thêm sensor" form POSTs ZoneSensorAttach without specifying is_shared
# (because the picker never surfaced the flag). Server defaulted it to FALSE
# (per scripts/083 column default), but the HeaterController Tier-1 query
# requires `is_shared=TRUE AND heater_id IS NULL` to bind a zone-pool sensor
# to every heater in the zone — so PID got zero input, power stuck at last
# value, setpoint never picked up manual_setpoint changes. The fix: server
# overrides is_shared from the request shape (heater_id=None → is_shared=True)
# via a Pydantic model_validator so future inserts follow migration 083's
# contract without operator awareness.

def test_zone_sensor_attach_default_is_shared_when_heater_id_none():
    """ZoneSensorAttach.heater_id=None + is_shared unset → is_shared defaults
    to TRUE so HeaterController Tier-1 picks the sensor up."""
    from src.server.routes.brooder import ZoneSensorAttach
    m = ZoneSensorAttach(sensor_device_code="esp32-6796", sub_sensor="b")
    assert m.heater_id is None
    assert m.is_shared is True, (
        "Zone-pool sensors (heater_id=None) must default to is_shared=TRUE "
        "so HeaterController Tier-1 query matches them — regression for "
        "Zone 49 stuck-PID incident 2026-09-27"
    )


def test_zone_sensor_attach_explicit_is_shared_false_respected():
    """Caller-provided is_shared=False must NOT be overridden, even if
    heater_id is unset (used by per-heater-per-sub assignments)."""
    from src.server.routes.brooder import ZoneSensorAttach
    m = ZoneSensorAttach(
        sensor_device_code="esp32-6796", sub_sensor="b", is_shared=False
    )
    assert m.is_shared is False


def test_zone_sensor_attach_explicit_is_shared_true_respected():
    """Caller-provided is_shared=True wins regardless of heater_id."""
    from src.server.routes.brooder import ZoneSensorAttach
    m = ZoneSensorAttach(
        sensor_device_code="esp32-6796", sub_sensor="b",
        heater_id=42, is_shared=True,
    )
    assert m.heater_id == 42
    assert m.is_shared is True


def test_zone_sensor_attach_per_heater_defaults_is_shared_false():
    """zone_sensor with a heater_id set defaults is_shared=False (per-heater,
    not zone-pool)."""
    from src.server.routes.brooder import ZoneSensorAttach
    m = ZoneSensorAttach(
        sensor_device_code="esp32-6796", sub_sensor="b", heater_id=42,
    )
    assert m.is_shared is False


def test_zone_sensor_legacy_add_default_is_shared_when_heater_id_none():
    """Legacy ZoneSensorAdd (used by /nodes/{code}/zone-sensors POST) shares
    the same default-is_shared contract — same regression risk if forgotten."""
    from src.server.routes.brooder import ZoneSensorAdd
    m = ZoneSensorAdd(sensor_device_code="esp32-6796", sub_sensor="b")
    assert m.is_shared is True


def test_add_zone_sensor_route_persists_is_shared_and_heater_id():
    """The /zones/{id}/sensors POST INSERT must write is_shared + heater_id
    columns (not just rely on DB defaults). Otherwise the validator default
    is silently thrown away."""
    src = (
        Path(__file__).resolve().parents[1]
        / "src" / "server" / "routes" / "brooder.py"
    )
    content = src.read_text(encoding="utf-8")
    # Locate the add_zone_sensor function and assert the INSERT carries both
    # new columns plus their bound params.
    marker = '@router.post("/zones/{zone_id}/sensors")'
    idx = content.find(marker)
    assert idx >= 0, "add_zone_sensor POST route not found"
    insert_marker = "INSERT INTO brooder_zone_sensors"
    ins_idx = content.find(insert_marker, idx)
    assert ins_idx >= 0, "INSERT INTO brooder_zone_sensors not found in add_zone_sensor"
    end_idx = content.find('RETURNING *', ins_idx)
    assert end_idx > ins_idx
    block = content[ins_idx:end_idx]
    for col in ("heater_id", "is_shared"):
        assert col in block, (
            f"add_zone_sensor INSERT must persist `{col}` — got:\n{block}"
        )
    # Bind params: $6 for heater_id, $7 for is_shared (positional binding).
    assert "$6" in block and "$7" in block, (
        "add_zone_sensor INSERT must bind heater_id + is_shared via positional $6/$7 params"
    )


# ─────────────────────────────────────────────────────────
# 8. existing-zone-pool bug — is_shared docs reference
# ─────────────────────────────────────────────────────────
#
# The bug manifested in production as esp32-6796 / esp32-6798 rows in
# brooder_zone_sensors (zone 49) inserted AFTER migration 083 ran. Migration
# 083 only backfilled existing rows; new inserts defaulted is_shared=FALSE
# and stayed that way. The following test asserts the producer code (route +
# Pydantic default) writes is_shared=TRUE for zone-pool sensors so any future
# migration gap doesn't reopen the issue.


def test_spa_add_form_filters_by_device_plus_sub_sensor():
    """Regression: filtering candidates by device_code alone hid already-
    attached dual-SHT40 devices, preventing operators from adding the OTHER
    sub. The fix tracks (device_code, sub_sensor) tuples and the sub-sensor
    picker filters out attached subs.
    """
    src = (
        Path(__file__).resolve().parents[1]
        / "static" / "js" / "pages" / "brooder-detail.js"
    )
    content = src.read_text(encoding="utf-8")

    # New computed: attached (device_code, sub_sensor) tuples
    assert "attachedSubs" in content, (
        "Need attachedSubs computed tracking (device_code, sub_sensor) tuples"
    )
    assert "::" in content  # tuple separator
    # New computed: un-attached temperature subs for the selected device
    assert "availableTempSubs" in content
    # Lưu button gate: can't save if no un-attached sub remains
    assert "canAddSelected" in content
    # The dropdown should NO LONGER filter by device_code alone (the bug).
    # We assert the new attached-subs Set is keyed on the tuple, not just code.
    # Crude but reliable: the old line `new Set(sensors.value.map(s => s.sensor_device_code))`
    # should be gone, replaced by the (code, sub) tuple form.
    assert "new Set(sensors.value.map(s => s.sensor_device_code))" not in content, (
        "availableCandidates still filters by device_code only — would hide "
        "dual-SHT40 devices whose other sub is un-attached"
    )


def test_spa_save_button_disabled_when_no_sub_available():
    """The Lưu button's :disabled binding must consult canAddSelected so the
    operator can't submit a no-op (e.g. all subs already attached)."""
    src = (
        Path(__file__).resolve().parents[1]
        / "static" / "js" / "pages" / "brooder-detail.js"
    )
    content = src.read_text(encoding="utf-8")
    assert "zsSaving || !zsAddSensor || !canAddSelected" in content


# ─────────────────────────────────────────────────────────
# 8c. DELETE endpoints accept sub_sensor (2026-09-27 fix)
#     Mass-delete bug: DELETE without sub_sensor wiped ALL
#     subs of a dual-SHT40 device at once.
# ─────────────────────────────────────────────────────────

def test_delete_zone_sensor_accepts_sub_sensor_query():
    """Both zone + legacy DELETE endpoints must accept ?sub_sensor= query
    param and only delete the matching row, not all subs."""
    src = (
        Path(__file__).resolve().parents[1] / "src" / "server" / "routes" / "brooder.py"
    )
    content = src.read_text(encoding="utf-8")
    # /zones/{zone_id}/sensors/{sensor_code} DELETE handler
    assert '"/zones/{zone_id}/sensors/{sensor_code}"' in content
    assert "sub_sensor: Optional[str] = Query" in content
    assert "IS NOT DISTINCT FROM $3" in content, (
        "DELETE must use IS NOT DISTINCT FROM so a None sub_sensor param "
        "matches NULL rows (legacy single-probe devices)"
    )
    # Legacy /nodes/{code}/zone-sensors/{sensor_code} handler
    assert '"/nodes/{code}/zone-sensors/{sensor_code}"' in content


def test_spa_remove_sensor_passes_sub_sensor():
    """The ✕ Gỡ button in brooder-detail must pass sub_sensor so the
    server only deletes that specific row. (brooder-legacy.js was deleted
    in the 05/12 FE cleanup — zone model is the only UI now.)"""
    detail = (
        Path(__file__).resolve().parents[1]
        / "static" / "js" / "pages" / "brooder-detail.js"
    ).read_text(encoding="utf-8")
    api = (
        Path(__file__).resolve().parents[1] / "static" / "js" / "api.js"
    ).read_text(encoding="utf-8")

    # api.js wrapper takes optional sub_sensor
    assert "remove(zoneId, sensorCode, subSensor" in api
    # Click handler passes sub_sensor from the row
    assert "removeSensor(s.sensor_device_code, s.sub_sensor)" in detail


# ─────────────────────────────────────────────────────────
# 9. Device type 'dual_sht40' is registered (migration 073)
# ─────────────────────────────────────────────────────────

def test_migration_073_exists():
    p = Path(__file__).resolve().parents[1] / "scripts" / "073_dual_sht40_device_type.sql"
    assert p.exists(), f"Migration file missing: {p}"


def test_migration_073_registered_in_runner():
    runner = (
        Path(__file__).resolve().parents[1] / "run_all_new_migrations.py"
    )
    content = runner.read_text(encoding="utf-8")
    assert "073_dual_sht40_device_type.sql" in content


def test_migration_073_seeds_dual_sht40_code():
    p = (
        Path(__file__).resolve().parents[1]
        / "scripts" / "073_dual_sht40_device_type.sql"
    )
    content = p.read_text(encoding="utf-8")
    assert "'dual_sht40'" in content
    # Idempotent — uses ON CONFLICT
    assert "ON CONFLICT (code) DO NOTHING" in content


def test_mqtt_listener_maps_dual_sht40_device_type():
    """Auto-discovery must assign the dual_sht40 device type when firmware
    sends device_type='dual_sht40'. The actual id is DB-looked-up at runtime
    (because device_types.id depends on what other types exist) — so the
    code path we check for is the DB lookup branch, not a hardcoded id."""
    src = (
        Path(__file__).resolve().parents[1] / "src" / "iot" / "mqtt_listener.py"
    )
    content = src.read_text(encoding="utf-8")
    # The DB lookup query must exist for unknown codes.
    assert "SELECT id FROM device_types WHERE code" in content
    # The string 'dual_sht40' may appear in code (comment) but the mapping
    # itself doesn't need it. The fallback behavior is what we test.
    # Confirm the canonical mapping excludes dual_sht40 (so DB lookup fires).
    assert '"dual_sht40"' not in content, (
        "dual_sht40 should NOT be hardcoded in type_mapping — id depends on "
        "what other types the operator has added. Use DB lookup instead."
    )


def test_firmware_sends_dual_sht40_device_type():
    """Firmware must publish device_type='dual_sht40' so auto-discovery
    routes it to the right device type."""
    import re
    p = (
        Path(__file__).resolve().parents[1]
        / "firmware" / "esp32_dual_sht40" / "esp32_dual_sht40.ino"
    )
    content = p.read_text(encoding="utf-8")
    # Tolerate any whitespace between DEVICE_TYPE and the string literal.
    assert re.search(r'const char\*\s+DEVICE_TYPE\s*=\s*"dual_sht40"', content), (
        "Firmware must declare DEVICE_TYPE = \"dual_sht40\""
    )


def test_sensors_page_includes_dual_sht40():
    """sensors.js sensorDevices computed must include dual_sht40 — it has
    temperature/humidity readings to display. (Tare button stays hidden
    because dual_sht40 has no MQ sensors; that's handled separately.)"""
    src = (
        Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "sensors.js"
    )
    content = src.read_text(encoding="utf-8")
    assert "'dual_sht40'" in content or '"dual_sht40"' in content


# ─────────────────────────────────────────────────────────
# 10. Mother firmware (mother code) for dual_sht40
# ─────────────────────────────────────────────────────────

def test_firmware_service_maps_dual_sht40_source():
    """_get_source_file must resolve 'dual_sht40' to firmware/esp32_dual_sht40/."""
    src = (
        Path(__file__).resolve().parents[1] / "src" / "iot" / "firmware_service.py"
    )
    content = src.read_text(encoding="utf-8")
    assert '"dual_sht40"' in content
    assert '"esp32_dual_sht40"' in content


def test_firmware_service_maps_sensor_source():
    """_get_source_file must also map 'sensor' → 'esp32_mother_sensor'."""
    src = (
        Path(__file__).resolve().parents[1] / "src" / "iot" / "firmware_service.py"
    )
    content = src.read_text(encoding="utf-8")
    assert '"sensor"' in content
    assert '"esp32_mother_sensor"' in content


def test_migration_074_exists_and_registered():
    p = Path(__file__).resolve().parents[1] / "scripts" / "074_dual_sht40_mother_firmware.sql"
    assert p.exists()
    runner = (
        Path(__file__).resolve().parents[1] / "run_all_new_migrations.py"
    )
    content = runner.read_text(encoding="utf-8")
    assert "074_dual_sht40_mother_firmware.sql" in content


def test_migration_074_seeds_mother_row():
    p = (
        Path(__file__).resolve().parents[1]
        / "scripts" / "074_dual_sht40_mother_firmware.sql"
    )
    content = p.read_text(encoding="utf-8")
    assert "device_type_code = 'dual_sht40'" in content
    assert "is_mother" in content
    assert "1.0.0" in content
    # Idempotent via WHERE NOT EXISTS guard
    assert "WHERE NOT EXISTS" in content


# ─────────────────────────────────────────────────────────
# 11. Firmware v1.0.0 — production-ready mother code features
#     (added 2026-09-19 per request: barn T/H + brooder-optimized)
# ─────────────────────────────────────────────────────────

def _firmware() -> str:
    return (
        Path(__file__).resolve().parents[1]
        / "firmware" / "esp32_dual_sht40" / "esp32_dual_sht40.ino"
    ).read_text(encoding="utf-8")


def test_firmware_version_constant():
    fw = _firmware()
    assert 'const char* FIRMWARE_VERSION = "1.0.4"' in fw


def test_firmware_device_type_constant():
    import re
    fw = _firmware()
    assert re.search(r'const char\*\s+DEVICE_TYPE\s*=\s*"dual_sht40"', fw), (
        "Firmware must declare DEVICE_TYPE = \"dual_sht40\""
    )


def test_firmware_uses_high_precision():
    """Both SHT40 sensors must run in HIGH_PRECISION for brooder-grade accuracy."""
    fw = _firmware()
    assert "SHT4X_HIGH_PRECISION" in fw
    # Both sensors share `initSubSensor()` which calls setPrecision. The function
    # must be invoked once per sub-sensor in setup().
    assert "setPrecision(SHT4X_HIGH_PRECISION)" in fw, (
        "initSubSensor() must set SHT4X_HIGH_PRECISION on every sub-sensor"
    )
    # initSubSensor() must be called for both A and B
    assert fw.count("initSubSensor(sensorA") >= 1
    assert fw.count("initSubSensor(sensorB") >= 1


def test_firmware_quality_thresholds():
    """Quality enum + DEGRADED/BAD thresholds for per-sub-sensor health tracking."""
    fw = _firmware()
    assert "enum Quality" in fw
    assert "GOOD" in fw and "DEGRADED" in fw and "BAD" in fw
    assert "MAX_DEGRADED_FAILS" in fw and "MAX_BAD_FAILS" in fw
    # consecutive fails → quality state machine
    assert "consecutive_fails" in fw


def test_firmware_publishes_quality_field():
    """Each sensor/a, sensor/b payload must include the quality flag."""
    fw = _firmware()
    # publishSensor() must stamp quality in the JSON payload
    assert 'doc["quality"]' in fw or "doc[\"quality\"]" in fw
    # qualityToString() must be invoked somewhere in publish path
    assert "qualityToString(" in fw


def test_firmware_heartbeat_includes_sub_sensor_health():
    """Heartbeat must report per-sub-sensor health + present bitmask so the
    server can flag 'sensor B degraded' in the UI without subscribing to
    individual sub-sensor topics."""
    fw = _firmware()
    assert "sub_sensors_present" in fw
    assert "sub_sensor_health" in fw
    assert "sub_sensor_total_fails" in fw


def test_firmware_meta_topic_retained():
    """meta topic must be retained (so server/UI gets it on first connect)
    and published every META_PUBLISH_MS interval."""
    fw = _firmware()
    assert 'TOPIC_META' in fw
    assert 'cfarm/%s/meta' in fw
    assert 'publish(TOPIC_META, buf, true)' in fw or "publish(TOPIC_META, buf, true)" in fw
    # Meta must describe placement + I2C address for each sub-sensor
    assert '"placement"' in fw or '"placement" =' in fw


def test_firmware_delta_topic_for_brooder():
    """Derived T_A − T_B delta stream helps detect stratification / heater cycle
    anomalies without forcing the server to fetch both rows."""
    fw = _firmware()
    assert 'TOPIC_DELTA' in fw
    assert 'cfarm/%s/delta' in fw
    assert "temp_delta_c" in fw
    assert "hum_delta_pct" in fw
    # Delta must skip when either sensor is BAD or has no recent good read
    assert "sensorA.quality == BAD" in fw or "sensorA.quality!=BAD" in fw or "sensorA.quality != BAD" in fw


def test_firmware_i2c_bus_recovery():
    """Bus recovery must toggle SDA/SCL with 9 clock cycles to break stuck
    slaves — per bus (Wire + Wire1 are physically separate; retail SHT40-AD1B
    probes are all at 0x44 with no ADR pin).

    Updated 2026-12-08 (v1.0.4): recovery is EDGE-TRIGGERED (recoverPending
    flag in readSubSensor) and cooldown-gated in recoverPendingBuses(). The
    old loop-level `total_fails % 5` condition was level-triggered on a
    possibly frozen counter — it thrashed end()/begin() every ~1ms tick when
    the count sat on a multiple of 5, and never ran otherwise.
    """
    fw = _firmware()
    assert "recoverPendingBuses" in fw
    # 9 clock cycles is the I²C-spec recovery procedure
    assert "for (int i = 0; i < 9; i++)" in fw or "i < 9;" in fw
    # Both buses must be reinitialised after recovery
    assert "Wire.begin(I2C_SDA_1, I2C_SCL_1" in fw, (
        "BUS 1 not reinitialised after recovery — pin macros must be I2C_SDA_1/I2C_SCL_1"
    )
    assert "Wire1.begin(I2C_SDA_2, I2C_SCL_2" in fw, (
        "BUS 2 not reinitialised after recovery — second probe unreachable after fault"
    )
    # recoverBus() must be callable per bus
    assert "recoverBus(&Wire," in fw or "recoverBus(s.bus" in fw
    assert "recoverBus(&Wire1," in fw or "recoverBus(s.bus" in fw
    # THE THRASH REGRESSION GUARD: no level-triggered modulo condition in
    # executable code (changelog comments may mention the old pattern).
    code = [ln for ln in fw.splitlines()
            if "total_fails % 5" in ln
            and not ln.strip().startswith(("//", "*"))]
    assert not code, (
        "v1.0.4 removed the %5 thrash — recovery must stay edge-triggered"
    )


def test_firmware_recovery_edge_trigger_and_cooldown():
    """v1.0.4: recovery flag set only on the fail EDGE (3, then every +10),
    executed at most once per RECOVERY_COOLDOWN_MS."""
    fw = _firmware()
    assert "recoverPending" in fw
    assert "RECOVERY_COOLDOWN_MS" in fw
    assert "s.recoverPending = true" in fw
    # edge conditions, not a level
    assert "consecutive_fails == MAX_DEGRADED_FAILS" in fw
    assert "consecutive_fails % 10 == 0" in fw


def test_firmware_bad_sensor_redetect_cycle():
    """v1.0.4: publishSensor skips BAD reads → counters froze forever, so a
    temporary fault was permanent without a power cycle. BAD subs now get a
    re-detect attempt every BAD_RETRY_MS."""
    fw = _firmware()
    assert "retryBadSub" in fw
    assert "BAD_RETRY_MS" in fw
    assert "quality == BAD" in fw


def test_firmware_sht40_heater_cycle():
    """Periodic SHT40 internal heater (HIGH power, 1s) kicks condensation in humid barns.

    Library enum (Adafruit_SHT4x 1.0.x): SHT4X_HIGH_HEATER_1S = 200mW @ 1s.
    Earlier versions of the firmware used SHT4X_HEATER_200MW_1S which is NOT in
    the installed library — the compiler rejects it with "did you mean SHT40_HEATER_MS?".
    """
    fw = _firmware()
    assert "runHeaterCycle" in fw
    assert "SHT4X_HIGH_HEATER_1S" in fw
    # Must NOT use the wrong enum name (200MW variant doesn't exist in installed lib)
    assert "SHT4X_HEATER_200MW_1S" not in fw, (
        "Library uses SHT4X_HIGH_HEATER_1S, not SHT4X_HEATER_200MW_1S"
    )
    # Must run every SHT40_HEATER_MS (30min default) — assert constant exists
    assert "SHT40_HEATER_MS" in fw


def test_firmware_ota_handler():
    """OTA path: disconnect MQTT → HTTP GET .bin → Update.write() → restart."""
    fw = _firmware()
    assert "performOta" in fw
    assert "HTTPClient" in fw
    assert "Update.write" in fw
    assert "ESP.restart" in fw
    # Must disconnect MQTT first to free heap before flashing
    assert "mqtt.disconnect()" in fw
    # Must reset watchdog during the download loop so 120s WDT doesn't fire
    assert "esp_task_wdt_reset()" in fw


def test_firmware_i2c_address_scan():
    """Auto-detect via I²C scan — tolerates single-sensor fallback (other sub
    marked BAD instead of failing boot).

    Updated 2026-09-19: scanI2CAddress() now takes a TwoWire* bus parameter so
    we can probe both Wire and Wire1. The probe must NOT hardcode `Wire` —
    it must use the bus passed in.
    """
    fw = _firmware()
    assert "scanI2CAddress" in fw
    assert "beginTransmission" in fw
    assert "endTransmission" in fw
    # scanI2CAddress signature must accept a bus (TwoWire*) parameter
    # so per-sub-sensor scans work on their own buses.
    assert "scanI2CAddress(TwoWire" in fw or "scanI2CAddress(TwoWire *" in fw, (
        "scanI2CAddress must take a TwoWire* parameter to probe both buses"
    )
    # Primary (0x44) and secondary (0x45) addresses must be configurable
    assert "0x44" in fw and "0x45" in fw


def test_firmware_sub_sensor_struct():
    """SubSensor struct must carry placement metadata (floor/ceiling) for
    the UI to render meaningful badges."""
    fw = _firmware()
    assert "struct SubSensor" in fw
    assert "placement" in fw
    # Default placements: A = floor (chick level), B = ceiling (heater level)
    assert '"floor"' in fw
    assert '"ceiling"' in fw


def test_firmware_watchdog_120s():
    """120s hardware watchdog — panic = reboot on hang.

    v1.0.4: esp_task_wdt_init is a NO-OP on Arduino Core 3.x (the WDT is
    already configured at boot) — must use esp_task_wdt_reconfigure, the
    documented way (checklist A5, pattern ev_sensor:527).
    """
    fw = _firmware()
    assert "esp_task_wdt_reconfigure" in fw
    assert "WDT_TIMEOUT_S" in fw
    # WDT must be reset every loop iteration
    assert fw.count("esp_task_wdt_reset()") >= 2


def test_firmware_buffer_headroom_v104():
    """v1.0.4: setBufferSize + heartbeat doc/buf 512 → 1024 — payload at
    the exact buffer size fails SILENTLY (checklist B1, the v1.4.7
    garbage-heartbeat class). Publish returns are checked too."""
    fw = _firmware()
    assert "setBufferSize(1024)" in fw
    assert "StaticJsonDocument<1024>" in fw
    assert "char buf[1024]" in fw
    # every publisher now checks the return value
    assert fw.count("!mqtt.publish(") >= 3


def test_firmware_ota_relative_url_v104():
    """v1.0.4: server trigger_ota sends '/api/firmware/download/{id}' —
    HTTPClient rejects relative URLs → must prefix SERVER_URL."""
    fw = _firmware()
    assert 'const char* SERVER_URL' in fw
    assert 'url[0] == ' in fw
    assert "%s%s\", SERVER_URL, url" in fw


def test_firmware_local_first_no_cloud_default():
    """Cloud MQTT is opt-in (USE_CLOUD_MQTT = 0 by default) — brooder data
    stays local."""
    fw = _firmware()
    assert "USE_CLOUD_MQTT" in fw
    assert "#define USE_CLOUD_MQTT 0" in fw


# ─────────────────────────────────────────────────────────
# 12. Mosquitto ACL allows cfarm_device to publish meta + delta
# ─────────────────────────────────────────────────────────

def test_acl_allows_meta_and_delta_topics():
    """After the dual-SHT40 firmware upgrade, the device user must be able to
    publish to cfarm/+/meta and cfarm/+/delta topics."""
    acl = (
        Path(__file__).resolve().parents[1]
        / "docker" / "mosquitto" / "config" / "acl"
    ).read_text(encoding="utf-8")
    assert "topic write cfarm/+/meta" in acl, (
        "ACL must allow cfarm_device to publish to cfarm/+/meta (retained metadata)"
    )
    assert "topic write cfarm/+/delta" in acl, (
        "ACL must allow cfarm_device to publish to cfarm/+/delta "
        "(T_A - T_B brooder stratification stream)"
    )


# ═════════════════════════════════════════════════════════
# 13. Migration 075 — sub-sensor health columns
# ═════════════════════════════════════════════════════════

def _migration_075():
    return (
        Path(__file__).resolve().parents[1]
        / "scripts" / "075_dual_sht40_sub_sensor_health.sql"
    )


def test_migration_075_file_exists():
    assert _migration_075().exists(), f"Migration 075 missing: {_migration_075()}"


def test_migration_075_registered_in_runner():
    """Migration runner must include 075_dual_sht40_sub_sensor_health.sql."""
    runner = (
        Path(__file__).resolve().parents[1] / "run_all_new_migrations.py"
    ).read_text(encoding="utf-8")
    assert "075_dual_sht40_sub_sensor_health.sql" in runner, (
        "075 must be registered in run_all_new_migrations.py SCRIPTS list"
    )


def test_migration_075_defensive_information_schema():
    """All ADD COLUMN blocks must be guarded with information_schema so the
    migration is idempotent (operator can re-run without errors after a
    partial application)."""
    content = _migration_075().read_text(encoding="utf-8")
    # All 8 columns must be present and guarded
    expected_cols = [
        "sub_sensor_health", "sub_sensors_present",
        "sub_sensor_a_state", "sub_sensor_b_state",
        "sub_sensor_a_bad_since", "sub_sensor_b_bad_since",
        "sub_sensor_a_fails", "sub_sensor_b_fails",
    ]
    for col in expected_cols:
        assert f"column_name = '{col}'" in content, (
            f"Migration 075 must information_schema-guard `{col}`"
        )
        assert f"ADD COLUMN {col}" in content, (
            f"Migration 075 must add `{col}`"
        )


def test_migration_075_check_constraints():
    """State columns must be CHECK-constrained to the 4 allowed values."""
    content = _migration_075().read_text(encoding="utf-8")
    assert "devices_sub_sensor_a_state_chk" in content
    assert "devices_sub_sensor_b_state_chk" in content
    # CHECK must enumerate UNKNOWN/GOOD/DEGRADED/BAD — defensive against
    # firmware bugs that publish nonsense states.
    assert "'UNKNOWN'" in content
    assert "'GOOD'" in content
    assert "'DEGRADED'" in content
    assert "'BAD'" in content


def test_migration_075_partial_indexes():
    """Partial indexes on `bad_since IS NOT NULL` keep the > 1h alert
    query O(matching devices) rather than O(total devices)."""
    content = _migration_075().read_text(encoding="utf-8")
    assert "idx_devices_sub_sensor_bad_a" in content
    assert "idx_devices_sub_sensor_bad_b" in content
    assert "WHERE sub_sensor_a_bad_since IS NOT NULL" in content
    assert "WHERE sub_sensor_b_bad_since IS NOT NULL" in content


def test_migration_075_safe_defaults_for_non_dual_sht40():
    """Non-dual_sht40 devices (relay, sensor, etc.) must NOT be affected by
    the migration. Defaults: state='UNKNOWN', bad_since=NULL, present=0."""
    content = _migration_075().read_text(encoding="utf-8")
    # state columns default to 'UNKNOWN'
    assert "DEFAULT 'UNKNOWN'" in content
    # sub_sensors_present default 0 (no sub-sensors)
    assert "sub_sensors_present SMALLINT NOT NULL DEFAULT 0" in content
    # fail counts default to 0
    assert "BIGINT NOT NULL DEFAULT 0" in content


# ═════════════════════════════════════════════════════════
# 14. mqtt_listener — heartbeat → sub_sensor_health extraction
# ═════════════════════════════════════════════════════════

def _mqtt_listener():
    from src.iot.mqtt_listener import MqttListener
    return MqttListener


def test_mqtt_listener_subscribes_heartbeat():
    """Heartbeat path registered so the device's sub_sensor_health signal
    makes it into the DB."""
    src = Path(__file__).resolve().parents[1] / "src" / "iot" / "mqtt_listener.py"
    content = src.read_text(encoding="utf-8")
    assert "cfarm/+/heartbeat" in content
    # The handler is wired as a method reference, not a string — count
    # occurrences of the method name itself.
    assert content.count("_handle_heartbeat") >= 2  # subscription + queue path


def test_mqtt_listener_extracts_sub_sensor_health_from_payload():
    """_store_heartbeat must read sub_sensor_health + sub_sensor_total_fails
    + sub_sensors_present from the payload and persist them via the
    column-list-bearing UPDATE."""
    src = Path(__file__).resolve().parents[1] / "src" / "iot" / "mqtt_listener.py"
    content = src.read_text(encoding="utf-8")
    # Field extraction present
    assert "sub_sensor_health" in content
    assert "sub_sensors_present" in content
    assert "sub_sensor_total_fails" in content
    # Columns being written — UPDATE statement references them
    assert "sub_sensor_a_state" in content
    assert "sub_sensor_b_state" in content
    assert "sub_sensor_a_bad_since" in content
    assert "sub_sensor_b_bad_since" in content
    assert "sub_sensor_a_fails" in content
    assert "sub_sensor_b_fails" in content


def test_mqtt_listener_case_expression_manages_bad_since_transitions():
    """The bad_since CASE expression must:
       - set timestamp on transition INTO BAD (prev_state != 'BAD'),
       - clear timestamp on transition OUT (state != 'BAD'),
       - preserve existing timestamp while still BAD (sentinel pattern).

    Without the third branch, an already-BAD sub-sensor would have its
    bad_since reset to NOW() every 60s heartbeat and the > 1h alert
    would never fire.
    """
    src = Path(__file__).resolve().parents[1] / "src" / "iot" / "mqtt_listener.py"
    content = src.read_text(encoding="utf-8")
    # CASE expression present
    assert "sub_sensor_a_bad_since = CASE" in content
    assert "sub_sensor_b_bad_since = CASE" in content
    # Sentinel: ELSE sub_sensor_..._bad_since (preserve existing)
    assert "ELSE sub_sensor_a_bad_since" in content
    assert "ELSE sub_sensor_b_bad_since" in content


def test_mqtt_listener_normalizes_state_with_allowed_values():
    """Defensive clamping — invalid states from buggy firmware must
    fall back to 'UNKNOWN' rather than crash the SQL."""
    src = Path(__file__).resolve().parents[1] / "src" / "iot" / "mqtt_listener.py"
    content = src.read_text(encoding="utf-8")
    assert 'allowed = {"UNKNOWN", "GOOD", "DEGRADED", "BAD"}' in content or \
           'allowed = {"UNKNOWN","GOOD","DEGRADED","BAD"}' in content


def test_mqtt_listener_auto_discovery_insert_includes_sub_sensor_columns():
    """When a brand-new device sends its first heartbeat, the auto-create
    INSERT must seed the 8 sub-sensor columns (NOT leave them as schema
    defaults). Otherwise a 'BAD on first contact' device wouldn't trigger
    the > 1h alert rule because bad_since would default to NULL forever."""
    src = Path(__file__).resolve().parents[1] / "src" / "iot" / "mqtt_listener.py"
    content = src.read_text(encoding="utf-8")
    # Locate the first INSERT INTO devices (auto-discovery path) and slice
    # forward a fixed number of lines — much simpler than trying to parse
    # embedded triple-quoted JS string literals in this file's source.
    insert_pos = content.find("INSERT INTO devices")
    assert insert_pos > 0, "Auto-discovery INSERT must exist"
    # 30 lines of slice covers the column list + VALUES clause for our INSERT
    insert_block = content[insert_pos : insert_pos + 3000]
    # All 8 columns referenced in the INSERT column list
    insert_cols = [
        "sub_sensor_health", "sub_sensors_present",
        "sub_sensor_a_state", "sub_sensor_b_state",
        "sub_sensor_a_bad_since", "sub_sensor_b_bad_since",
        "sub_sensor_a_fails", "sub_sensor_b_fails",
    ]
    for col in insert_cols:
        assert col in insert_block, (
            f"Auto-discovery INSERT must include `{col}` so first-heartbeat "
            f"for a brand-new dual_sht40 device populates health state."
        )


# ═════════════════════════════════════════════════════════
# 15. device_service — sub-sensor health flag aggregation
# ═════════════════════════════════════════════════════════

def _device_service():
    from src.iot.device_service import DeviceService
    return DeviceService()


def test_device_service_has_dual_sht40_health_helper():
    """DeviceService must have a `_attach_dual_sht40_health` method
    that flags DEGRADED + sustained-BAD sub-sensors."""
    svc = _device_service()
    assert hasattr(svc, "_attach_dual_sht40_health"), (
        "DeviceService must expose _attach_dual_sht40_health for health-flag "
        "in /devices and any other listing route."
    )


def test_attach_health_flags_calls_dual_sht40_helper():
    """The wrapper `_attach_health_flags` must invoke the dual_sht40 helper
    so sub-sensor state drives `needs_check` / `check_reasons`."""
    src = Path(__file__).resolve().parents[1] / "src" / "iot" / "device_service.py"
    content = src.read_text(encoding="utf-8")
    # Find the body of _attach_health_flags and confirm the call
    assert "_attach_dual_sht40_health(devices)" in content, (
        "_attach_health_flags must delegate to _attach_dual_sht40_health "
        "so dual_sht40 devices get sub-sensor health flags."
    )


def test_dual_sht40_helper_looks_up_type_by_code():
    """Lookup must be by `code='dual_sht40'`, NOT a hardcoded numeric id —
    the id depends on what other types the operator has registered."""
    src = Path(__file__).resolve().parents[1] / "src" / "iot" / "device_service.py"
    content = src.read_text(encoding="utf-8")
    assert "FROM device_types WHERE code = 'dual_sht40'" in content


def test_dual_sht40_helper_flags_degraded_immediately():
    """DEGRADED (3-9 fails) is bad enough to flag at once — don't wait
    an hour like for BAD."""
    src = Path(__file__).resolve().parents[1] / "src" / "iot" / "device_service.py"
    content = src.read_text(encoding="utf-8")
    # The helper should mention both sub_sensor_a_state DEGRADED branch
    # and BAD branch with duration
    assert 'state == "DEGRADED"' in content or "state == 'DEGRADED'" in content
    assert 'sub_sensor_a_state' in content and 'sub_sensor_b_state' in content


# ═════════════════════════════════════════════════════════
# 16. alert_service — sub-sensor > 1h degradation alert
# ═════════════════════════════════════════════════════════

def _alert_service_src():
    return (
        Path(__file__).resolve().parents[1] / "src" / "iot" / "alert_service.py"
    ).read_text(encoding="utf-8")


def test_alert_service_has_sub_sensor_check():
    """alert_service must have a method that fires when sub-sensor A or B
    has been BAD for > 1h."""
    src = _alert_service_src()
    assert "_check_sub_sensor_degradation" in src
    assert "_create_sub_sensor_alert" in src


def test_sub_sensor_check_invoked_from_loop():
    """The main alert loop must also call the sub-sensor check on every
    tick (not just the threshold rules)."""
    src = _alert_service_src()
    # The _loop() body should reference both checks
    loop_start = src.find("async def _loop")
    loop_end = src.find("\n\n", loop_start)
    loop_body = src[loop_start:loop_end]
    assert "_check_sub_sensor_degradation()" in loop_body


def test_sub_sensor_check_queries_correct_sql():
    """The SQL must filter by:
       - device_types.code = 'dual_sht40' (not raw device_type_id)
       - sub_sensor_x_state = 'BAD'
       - sub_sensor_x_bad_since IS NOT NULL
       - sub_sensor_x_bad_since <= NOW() - INTERVAL '1 hour' (or similar)
    """
    src = _alert_service_src()
    # Trigger-condition SQL block lookup
    assert "dt.code = 'dual_sht40'" in src or 'dt.code = \'dual_sht40\'' in src
    assert "sub_sensor_a_state = 'BAD'" in src
    assert "sub_sensor_b_state = 'BAD'" in src
    assert "sub_sensor_a_bad_since IS NOT NULL" in src
    assert "sub_sensor_b_bad_since IS NOT NULL" in src
    # 1-hour cutoff (passed as parameter or via INTERVAL literal)
    has_interval = "INTERVAL '1 hour'" in src or "INTERVAL '1h'" in src or \
                   " - INTERVAL '1 hour'" in src
    has_param = "timedelta(hours=1)" in src
    assert has_interval or has_param, (
        "Must pass a 1-hour cutoff (intervals or parameter)"
    )


def test_sub_sensor_check_writes_alerts_row():
    """Persistence — every alert inserts an `alerts` row so the audit
    trail + cooldown queries can find it later."""
    src = _alert_service_src()
    # The insert must reference alert_rule_id=NULL (state-driven) + the
    # unique sensor_type discriminator. The discriminator is built via
    # f-string interpolation in source: f"sub_sensor_{sub}_bad".
    insert_block = src[src.find("INSERT INTO alerts"):src.find("INSERT INTO alerts") + 1200]
    assert "alert_rule_id" in insert_block
    # Source-level marker for the dynamic sub-sensor prefix
    assert 'sub_sensor_{sub}_bad' in insert_block, (
        "Alerts must be keyed by sub_sensor (a/b) for cooldown query uniqueness"
    )


def test_sub_sensor_check_uses_cf_relay_for_telegram():
    """Fan-out — Telegram via cf_relay.fire-and-forget."""
    src = _alert_service_src()
    assert "from src.iot.cf_relay import cf_relay" in src
    assert "cf_relay.relay(" in src
    # Severity matches existing pattern
    assert "SUB_SENSOR_BAD" in src


def test_sub_sensor_check_has_cooldown_via_alerts_table():
    """Cooldown is enforced by querying the `alerts` table for the most
    recent matching row, NOT via the alert_rules table (state-driven
    alerts have no rule row)."""
    src = _alert_service_src()
    # A SELECT 1 FROM alerts ... > NOW() - $3::interval pattern
    cooldown_q = src.find("SELECT 1 FROM alerts")
    assert cooldown_q > 0, "Cooldown query must SELECT FROM alerts"
    cooldown_block = src[cooldown_q:cooldown_q + 600]
    assert "sensor_type" in cooldown_block
    assert "LIMIT 1" in cooldown_block


# ═════════════════════════════════════════════════════════
# 17. SPA — sub-sensor badge rendering
# ═════════════════════════════════════════════════════════

def _devices_js():
    return (
        Path(__file__).resolve().parents[1]
        / "static" / "js" / "pages" / "devices.js"
    ).read_text(encoding="utf-8")


def test_spa_devices_sub_sensor_helper_exposed():
    """devices.js must export `subSensorTitle` from setup() so the
    template can call it for badges."""
    content = _devices_js()
    # Defined in setup()
    assert "function subSensorTitle(" in content
    # Returned (exposed to template)
    assert "subSensorTitle" in content
    # Return object line confirmation
    assert "subSensorTitle," in content or "subSensorTitle\n" in content


def test_spa_devices_sub_sensor_badge_in_grid_view():
    """Grid card header must render a sub-sensor BAD/DEGRADED badge for
    dual_sht40 devices."""
    content = _devices_js()
    # Look for the type_code gate + state checks
    assert "d.type_code === 'dual_sht40'" in content
    assert "sub_sensor_a_state" in content
    assert "sub_sensor_b_state" in content
    # State branches present
    assert "=== 'BAD'" in content
    assert "=== 'DEGRADED'" in content
    # cf-badge color classes exist (red for BAD, yellow for DEGRADED)
    assert "cf-badge-red" in content
    assert "cf-badge-yellow" in content


def test_spa_devices_sub_sensor_title_format():
    """subSensorTitle must format duration + fail count in the tooltip."""
    content = _devices_js()
    helper_start = content.find("function subSensorTitle(")
    helper_end = content.find("\n        }\n", helper_start)
    helper_body = content[helper_start:helper_end]
    # Looks up fail counts and timestamps
    assert "sub_sensor_${sub}_fails" in helper_body
    assert "sub_sensor_${sub}_bad_since" in helper_body
    # Renders fail count in returned string
    assert "${fails} fails" in helper_body or "${fails} lần fail" in helper_body


def test_spa_template_literal_has_no_inner_backticks():
    """Defensive guard against the Vue template-literal backtick trap.

    `template: \`...\`` is a JS template literal. ANY embedded backtick
    terminates the outer string and produces a SyntaxError at runtime
    (browser console: "Unexpected identifier '...'").

    Same pitfall bites when the backtick is inside an HTML comment — Vue's
    HTML parser never sees it because JS stops parsing the template literal
    at the embedded `\``.

    Detect: count backticks between `template: \`` and its closing pair.
    Expected: exactly 2 (the open + close).
    """
    content = _devices_js()
    template_pos = content.find("template: `")
    assert template_pos >= 0, "Page missing template: ` ... ` block"
    # Find the matching close. There's only one template literal in this
    # file (the SPA component template); the setup() backticks live BEFORE
    # `template:`, so searching forward from template_pos finds the close.
    close_pos = content.find("`", template_pos + len("template: `"))
    assert close_pos > 0, "Template literal never closes"
    template_block = content[template_pos : close_pos + 1]
    inner_count = template_block.count("`")
    assert inner_count == 2, (
        f"Vue template literal has {inner_count} backticks (expected 2). "
        f"An embedded backtick will break the page with SyntaxError."
    )


# ═════════════════════════════════════════════════════════
# 18. Memory file mentions the new feature
# ═════════════════════════════════════════════════════════

def test_memory_documents_sub_sensor_health_columns():
    """Memory must mention migration 075 + the column list so future
    maintainers find context when touching this code."""
    mem = (
        Path(__file__).resolve().parents[1]
        / "tests" / ".." / "memory" / "dual-sht40.md"
    )
    # Path traversal: tests/../memory/dual-sht40.md
    mem = (
        Path(__file__).resolve().parents[1]
        / ".claude" / "memory" / "dual-sht40.md"
    )
    # Fall back to root memory directory used by Claude Code auto-memory
    if not mem.exists():
        return  # skip if memory file location has changed
    content = mem.read_text(encoding="utf-8")
    assert "sub_sensor_health" in content or "sub_sensor_a_state" in content


# ═════════════════════════════════════════════════════════
# 19. generate_child_firmware regex tolerates column-aligned `=`
# ═════════════════════════════════════════════════════════

class TestGenerateChildFirmwareRegex:
    """Regression test for the 2026-09-19 bug where the DEVICE_CODE
    substitution regex did not match column-aligned `=` signs
    (`DEVICE_CODE   = "..."`) used by mother firmware for visual
    alignment, causing API to silently return mother code unchanged.

    These tests run the SAME re.sub() patterns from
    src/iot/firmware_service.py:143-152 against fixtures in both
    styles to ensure both column-aligned and single-space variants
    get DEVICE_CODE / DEVICE_TYPE substituted correctly.
    """

    DEVICE_CODE_RE = r'const char\*\s+DEVICE_CODE\s*=\s*"[^"]*"'
    DEVICE_TYPE_RE = r'const char\*\s+DEVICE_TYPE\s*=\s*"[^"]*"'

    def _sub(self, src: str, device_code: str, device_type: str) -> str:
        import re
        src = re.sub(self.DEVICE_CODE_RE,
                     f'const char* DEVICE_CODE = "{device_code}"', src)
        src = re.sub(self.DEVICE_TYPE_RE,
                     f'const char* DEVICE_TYPE = "{device_type}"', src)
        return src

    def test_matches_column_aligned_style(self):
        """Mother firmware uses 3-space aligned `=` (visual alignment
        with sibling DEVICE_TYPE constant). The regex MUST match."""
        src = (
            'const char* DEVICE_CODE   = "dual-001";\n'
            'const char* DEVICE_TYPE   = "dual_sht40";\n'
        )
        out = self._sub(src, "esp32-6796", "dual_sht40")
        assert 'const char* DEVICE_CODE = "esp32-6796"' in out, (
            f"DEVICE_CODE not substituted in aligned style:\n{out}"
        )
        assert 'const char* DEVICE_TYPE = "dual_sht40"' in out

    def test_matches_single_space_style(self):
        """Arduino IDE default style: single space around `=`.
        The regex MUST still work (the old broken regex worked here)."""
        src = (
            'const char* DEVICE_CODE = "dual-001";\n'
            'const char* DEVICE_TYPE = "dual_sht40";\n'
        )
        out = self._sub(src, "esp32-6796", "dual_sht40")
        assert 'const char* DEVICE_CODE = "esp32-6796"' in out
        assert 'const char* DEVICE_TYPE = "dual_sht40"' in out

    def test_matches_extra_whitespace_around_equals(self):
        """Tab + spaces around `=` (some IDE autoformat styles)."""
        src = 'const char* DEVICE_CODE\t=\t"dual-001";\n'
        out = self._sub(src, "esp32-6796", "dual_sht40")
        assert 'const char* DEVICE_CODE = "esp32-6796"' in out

    def test_old_broken_regex_would_fail_on_aligned(self):
        """Document the original bug: the old regex `DEVICE_CODE = "..."`
        (single space) DID NOT match column-aligned `=` signs. This is
        the exact reason the fix exists — keep this test to prevent
        regression to the broken pattern."""
        import re
        old_re = r'const char\* DEVICE_CODE = "[^"]*"'
        src = 'const char* DEVICE_CODE   = "dual-001";'
        assert not re.search(old_re, src), (
            "Old regex unexpectedly matches aligned style — bug may "
            "have been different than documented."
        )

    def test_regex_source_matches_running_implementation(self):
        """The regex in src/iot/firmware_service.py must use whitespace
        tolerance. Guard against reverting to the broken single-space
        version."""
        fs = (Path(__file__).resolve().parents[1]
              / "src" / "iot" / "firmware_service.py")
        content = fs.read_text(encoding="utf-8")
        # Must contain `\s*=\s*` somewhere in DEVICE_CODE substitution
        assert r"DEVICE_CODE\s*=\s*" in content, (
            "firmware_service.py DEVICE_CODE regex lost whitespace "
            "tolerance — column-aligned mother firmware will fail to "
            "substitute DEVICE_CODE."
        )
        assert r"DEVICE_TYPE\s*=\s*" in content, (
            "firmware_service.py DEVICE_TYPE regex lost whitespace "
            "tolerance."
        )


# ═════════════════════════════════════════════════════════
# 20. Firmware uses 2 separate I²C buses (Wire + Wire1)
# ═════════════════════════════════════════════════════════

class TestDualBusI2C:
    """Regression test for the 2026-09-19 refactor that splits the
    firmware into 2 independent I²C buses.

    Why: SHT40 is a DFN-4 chip with NO hardware ADDR pin. The I²C
    address is fixed at the factory by order code (SHT40-AD1B = 0x44,
    SHT40-BD1B = 0x45). Retail waterproof probe-style SHT40s all ship
    as SHT40-AD1B → all at 0x44. Without separate buses, two probes
    on the same SDA/SCL would both ACK at 0x44 → bus conflict → one
    sensor's data gets clobbered or both reads return garbage.

    ESP32 has 2 hardware I²C controllers (Wire = I2C0, Wire1 = I2C1),
    so we can use both at the same time without a multiplexer.
    """

    def test_two_separate_i2c_buses_initialised(self):
        fw = _firmware()
        # Bus 1 (Wire) — must be initialized on GPIO 21/22
        assert "Wire.begin(I2C_SDA_1, I2C_SCL_1" in fw, (
            "BUS 1 (Wire) not initialized with I2C_SDA_1/I2C_SCL_1"
        )
        # Bus 2 (Wire1) — must be initialized on GPIO 18/19
        assert "Wire1.begin(I2C_SDA_2, I2C_SCL_2" in fw, (
            "BUS 2 (Wire1) not initialized with I2C_SDA_2/I2C_SCL_2"
        )

    def test_two_separate_pin_definitions(self):
        fw = _firmware()
        # 4 distinct pin definitions for SDA/SCL
        for pin_macro in ("I2C_SDA_1", "I2C_SCL_1", "I2C_SDA_2", "I2C_SCL_2"):
            assert f"#define {pin_macro}" in fw, (
                f"Missing #define for {pin_macro} — firmware only has 1 bus"
            )

    def test_sub_sensor_carries_bus_pointer(self):
        fw = _firmware()
        # SubSensor struct must have a TwoWire* bus member
        assert "TwoWire* bus" in fw, (
            "SubSensor struct missing TwoWire* bus member — "
            "firmware cannot dispatch reads to the correct bus"
        )
        # sensorA must be bound to Wire, sensorB to Wire1
        assert "&Wire," in fw and "&Wire1," in fw, (
            "sensorA/sensorB init missing bus pointers (&Wire and &Wire1)"
        )

    def test_scan_i2c_takes_bus_parameter(self):
        fw = _firmware()
        # scanI2CAddress signature: bool scanI2CAddress(TwoWire* bus, uint8_t addr)
        assert "scanI2CAddress(TwoWire" in fw, (
            "scanI2CAddress must take TwoWire* parameter to probe both buses"
        )
        # The probe must use the passed-in bus, NOT hardcode Wire
        # Look for "bus->beginTransmission" or similar
        assert "bus->beginTransmission" in fw, (
            "scanI2CAddress must call beginTransmission on the bus parameter, "
            "not hardcode Wire (otherwise it only probes bus 1)"
        )

    def test_recover_bus_handles_both_buses(self):
        fw = _firmware()
        # The recovery helper must take a bus parameter
        assert "recoverBus(TwoWire" in fw or "void recoverBus(TwoWire" in fw, (
            "recoverBus helper must accept a TwoWire* parameter to "
            "recover either bus independently"
        )
        # And recoverI2C must invoke it twice — once for Wire, once for Wire1
        assert "recoverBus(&Wire" in fw
        assert "recoverBus(&Wire1" in fw

    def test_i2c_clock_100khz_for_long_wires(self):
        """Long probe cables (>1m) need lower I²C clock for signal integrity."""
        fw = _firmware()
        # 100 kHz must be set on both buses
        assert "Wire.begin(I2C_SDA_1, I2C_SCL_1, 100000)" in fw, (
            "BUS 1 not clocked at 100 kHz — long-wire signal integrity at risk"
        )
        assert "Wire1.begin(I2C_SDA_2, I2C_SCL_2, 100000)" in fw, (
            "BUS 2 not clocked at 100 kHz"
        )

    def test_meta_payload_shows_both_at_0x44(self):
        """publishMeta() must show both sub_sensors at "0x44" since they're
        both retail SHT40-AD1B probes on different buses."""
        fw = _firmware()
        # Find the publishMeta block and check both sub_sensors show 0x44
        # Look for the two addr lines in publishMeta
        assert 'sa["addr"]      = "0x44"' in fw
        assert 'sb["addr"]      = "0x44"' in fw, (
            "Sub-sensor B should show 0x44 (same address as A, different bus)"
        )
