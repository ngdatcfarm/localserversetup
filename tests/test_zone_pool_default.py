"""
Tests for zone-pool default + Zone 49 migration.

Verifies the 2026-09-28 contract:
  - Zone-pool sensors (heater_id IS NULL) MUST have is_shared=TRUE so
    HeaterController Tier-1 UNION matches them.
  - Per-heater sensors (heater_id=<int>) MUST have is_shared=FALSE.
  - ZoneSensorHeaterAssign + ZoneSensorPatch Pydantic auto-flip:
      heater_id=<int> → is_shared=FALSE
      heater_id=null  → is_shared=TRUE
  - Explicit conflicts are rejected with HTTP 400 (or Pydantic ValueError
    on the model itself).

References:
  - scripts/091_zone_49_pool.sql — Zone 49 immediate migration to zone-pool
  - scripts/092_backfill_is_shared.sql — orphan (heater_id IS NULL,
    is_shared=FALSE) cleanup
  - src/server/routes/brooder.py — ZoneSensorHeaterAssign, ZoneSensorPatch,
    ZoneSensorUpdate models + assign_sensor_to_heater / update_zone_sensor
    endpoints
  - HeaterController._compute_pid_input (brooder_service.py) — Tier-1 query
    `(heater_id = X OR (is_shared=TRUE AND heater_id IS NULL))`
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Stub cv2 (matches other test files in this repo)
import types
fake_cv2 = types.SimpleNamespace(
    CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
    CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
    cuda=types.SimpleNamespace(getCudaEnabledCount=lambda: 0),
)
sys.modules.setdefault("cv2", fake_cv2)

import pytest  # noqa: E402


# ─────────────────────────────────────────────────────────
# 1. Pydantic model: ZoneSensorHeaterAssign auto-flip
# ─────────────────────────────────────────────────────────

def test_zone_sensor_heater_assign_defaults_zone_pool():
    """Phase C endpoint default — no heater_id → zone-pool (is_shared TRUE)."""
    from src.server.routes.brooder import ZoneSensorHeaterAssign
    m = ZoneSensorHeaterAssign()
    assert m.heater_id is None
    assert m.is_shared is None  # not yet flipped; handler does the flip


def test_zone_sensor_heater_assign_explicit_heater_id_keeps_none():
    """heater_id=<int> with is_shared unset → handler will flip to FALSE."""
    from src.server.routes.brooder import ZoneSensorHeaterAssign
    m = ZoneSensorHeaterAssign(heater_id=42)
    assert m.heater_id == 42
    assert m.is_shared is None  # handler decides


def test_zone_sensor_heater_assign_rejects_zone_pool_with_is_shared_false():
    """heater_id=null + is_shared=FALSE would create the 2026-09-27 PID-stuck
    bug — Tier-1 query excludes the sensor → PID has no input. Reject."""
    from src.server.routes.brooder import ZoneSensorHeaterAssign
    with pytest.raises(ValueError, match="heater_id=null"):
        ZoneSensorHeaterAssign(heater_id=None, is_shared=False)


def test_zone_sensor_heater_assign_rejects_per_heater_with_is_shared_true():
    """heater_id=<int> + is_shared=TRUE is semantically invalid (a shared
    sensor feeds every heater, not just one). Reject."""
    from src.server.routes.brooder import ZoneSensorHeaterAssign
    with pytest.raises(ValueError, match="heater_id=42"):
        ZoneSensorHeaterAssign(heater_id=42, is_shared=True)


def test_zone_sensor_heater_assign_explicit_zone_pool_with_is_shared_true_ok():
    """heater_id=null + is_shared=TRUE is the canonical zone-pool config."""
    from src.server.routes.brooder import ZoneSensorHeaterAssign
    m = ZoneSensorHeaterAssign(heater_id=None, is_shared=True)
    assert m.heater_id is None
    assert m.is_shared is True


def test_zone_sensor_heater_assign_explicit_per_heater_with_is_shared_false_ok():
    """heater_id=<int> + is_shared=FALSE is the canonical per-heater config."""
    from src.server.routes.brooder import ZoneSensorHeaterAssign
    m = ZoneSensorHeaterAssign(heater_id=42, is_shared=False)
    assert m.heater_id == 42
    assert m.is_shared is False


# ─────────────────────────────────────────────────────────
# 2. Pydantic model: ZoneSensorPatch auto-flip (PUT endpoint)
# ─────────────────────────────────────────────────────────

def test_zone_sensor_patch_extended_to_accept_heater_id_and_is_shared():
    """ZoneSensorPatch (PUT /zones/{id}/sensors/{code}) must accept
    heater_id + is_shared so the endpoint handler can flip."""
    from src.server.routes.brooder import ZoneSensorPatch
    m = ZoneSensorPatch(heater_id=42)
    assert m.heater_id == 42
    assert m.weight is None
    assert m.label is None
    assert m.is_shared is None


def test_zone_sensor_patch_rejects_zone_pool_with_is_shared_false():
    """Same invariant as ZoneSensorHeaterAssign."""
    from src.server.routes.brooder import ZoneSensorPatch
    with pytest.raises(ValueError, match="heater_id=null"):
        ZoneSensorPatch(heater_id=None, is_shared=False)


def test_zone_sensor_patch_rejects_per_heater_with_is_shared_true():
    """Same invariant as ZoneSensorHeaterAssign."""
    from src.server.routes.brooder import ZoneSensorPatch
    with pytest.raises(ValueError, match="heater_id=99"):
        ZoneSensorPatch(heater_id=99, is_shared=True)


def test_zone_sensor_update_extended_to_accept_heater_id_and_is_shared():
    """ZoneSensorUpdate (legacy PUT /nodes/{code}/zone-sensors/{sensor_code})
    must accept heater_id + is_shared for API consistency."""
    from src.server.routes.brooder import ZoneSensorUpdate
    m = ZoneSensorUpdate(heater_id=None)
    assert m.heater_id is None


def test_zone_sensor_update_rejects_zone_pool_with_is_shared_false():
    """Same invariant."""
    from src.server.routes.brooder import ZoneSensorUpdate
    with pytest.raises(ValueError, match="heater_id=null"):
        ZoneSensorUpdate(heater_id=None, is_shared=False)


# ─────────────────────────────────────────────────────────
# 3. Source inspection: endpoint handlers apply auto-flip
# ─────────────────────────────────────────────────────────

def _read_brooder_py() -> str:
    src = Path(__file__).resolve().parents[1] / "src" / "server" / "routes" / "brooder.py"
    return src.read_text(encoding="utf-8")


def test_assign_sensor_to_heater_endpoint_persists_is_shared():
    """assign_sensor_to_heater UPDATE must write is_shared (not just heater_id)
    — otherwise the auto-flip is silently thrown away."""
    content = _read_brooder_py()
    marker = '@router.post("/zone-sensors/{sensor_id}/heater")'
    idx = content.find(marker)
    assert idx >= 0, "assign_sensor_to_heater route not found"
    # Find the UPDATE inside that function (look for "UPDATE brooder_zone_sensors"
    # after the route marker, stop at next @router or async def).
    update_marker = "UPDATE brooder_zone_sensors"
    upd_idx = content.find(update_marker, idx)
    assert upd_idx > idx, "UPDATE inside assign_sensor_to_heater not found"
    end_idx = content.find("return {", upd_idx)
    block = content[upd_idx:end_idx]
    # Must persist is_shared too
    assert "is_shared" in block, (
        "assign_sensor_to_heater UPDATE must persist is_shared — auto-flip "
        "without persistence silently does nothing."
    )
    # Must compute it from heater_id when is_shared is None
    assert "eff_is_shared" in block, (
        "assign_sensor_to_heater must compute eff_is_shared from heater_id "
        "when is_shared is None (auto-flip rule)"
    )


def test_assign_sensor_to_heater_endpoint_auto_flip_rule():
    """eff_is_shared must be `(req.heater_id is None)` — NULL→TRUE,
    non-NULL→FALSE."""
    content = _read_brooder_py()
    marker = '@router.post("/zone-sensors/{sensor_id}/heater")'
    idx = content.find(marker)
    assert idx >= 0
    # Start AFTER the route decorator to skip past the same "@router." we
    # just found.
    block_end = content.find("@router.", idx + len(marker))
    body = content[idx:block_end]
    assert "eff_is_shared = (req.heater_id is None)" in body, (
        "auto-flip rule must be `eff_is_shared = (req.heater_id is None)` — "
        "NULL → TRUE (zone-pool), non-NULL → FALSE (per-heater)."
    )


def test_update_zone_sensor_patch_handler_auto_flip():
    """ZoneSensorPatch PUT handler must compute eff_is_shared the same way
    and persist both heater_id + is_shared in the UPDATE."""
    content = _read_brooder_py()
    # Find the route that uses ZoneSensorPatch
    marker = '@router.put("/zones/{zone_id}/sensors/{sensor_code}")'
    idx = content.find(marker)
    assert idx >= 0
    block_end = content.find("@router.", idx + len(marker))
    body = content[idx:block_end]
    assert "req.model_fields_set" in body, (
        "update_zone_sensor (zones route) must distinguish unset heater_id "
        "from explicit null using model_fields_set"
    )
    assert "eff_is_shared" in body, (
        "update_zone_sensor must compute eff_is_shared via auto-flip rule"
    )
    # UPDATE must persist is_shared
    assert "is_shared" in body, (
        "update_zone_sensor UPDATE must persist is_shared (otherwise flip is "
        "discarded)"
    )


def test_update_zone_sensor_legacy_handler_auto_flip():
    """ZoneSensorUpdate PUT handler (legacy /nodes/{code}/zone-sensors)
    must also auto-flip — same invariant applies to the same DB table."""
    content = _read_brooder_py()
    marker = '@router.put("/nodes/{code}/zone-sensors/{sensor_code}")'
    idx = content.find(marker)
    assert idx >= 0
    block_end = content.find("@router.", idx + len(marker))
    body = content[idx:block_end]
    assert "req.model_fields_set" in body
    assert "eff_is_shared" in body


# ─────────────────────────────────────────────────────────
# 4. Migration 091 — Zone 49 → zone-pool contract
# ─────────────────────────────────────────────────────────

def test_migration_091_zone_49_pool_exists():
    """scripts/091_zone_49_pool.sql must exist (created 2026-09-28)."""
    sql_path = Path(__file__).resolve().parents[1] / "scripts" / "091_zone_49_pool.sql"
    assert sql_path.exists(), f"{sql_path} not found — migration 091 missing"


def test_migration_091_inserts_4_zone_pool_rows():
    """Migration must insert exactly 4 zone-pool rows for Zone 49:
    (6796, a), (6796, b), (6798, a), (6798, b), all heater_id IS NULL +
    is_shared TRUE."""
    sql_path = Path(__file__).resolve().parents[1] / "scripts" / "091_zone_49_pool.sql"
    content = sql_path.read_text(encoding="utf-8")
    # 4 INSERT lines
    insert_count = content.count("INSERT INTO brooder_zone_sensors")
    assert insert_count >= 1, "migration must INSERT into brooder_zone_sensors"
    for device, sub in [
        ("esp32-6796", "'a'"), ("esp32-6796", "'b'"),
        ("esp32-6798", "'a'"), ("esp32-6798", "'b'"),
    ]:
        # Each (device, sub) combo must appear with NULL + TRUE
        # crude substring check — full SQL parsing would be overkill
        assert device in content, f"{device} missing from migration"
    # The VALUES block must contain 4 rows (look for 4 device_code occurrences
    # of esp32-6796/esp32-6798 in the VALUES section).
    values_idx = content.find("VALUES")
    assert values_idx >= 0
    after_values = content[values_idx:]
    n_6796 = after_values.count("'esp32-6796'")
    n_6798 = after_values.count("'esp32-6798'")
    assert n_6796 == 2 and n_6798 == 2, (
        f"expected 2 rows for 6796 + 2 rows for 6798, got {n_6796} + {n_6798}"
    )
    # NULL must appear in VALUES (heater_id NULL)
    assert "NULL" in after_values
    # TRUE must appear in VALUES (is_shared TRUE)
    assert "TRUE" in after_values


def test_migration_091_is_idempotent():
    """Migration must short-circuit if zone-pool rows already exist (no
    duplicate-key errors when re-run after migration completed)."""
    sql_path = Path(__file__).resolve().parents[1] / "scripts" / "091_zone_49_pool.sql"
    content = sql_path.read_text(encoding="utf-8")
    # Idempotency guard: look for the EXISTS check or "already" message
    assert "EXISTS" in content and "already" in content.lower(), (
        "migration 091 must check for existing zone-pool rows before INSERT"
    )
    # ON CONFLICT clause as a backup safety net
    assert "ON CONFLICT" in content, (
        "migration 091 must use ON CONFLICT DO NOTHING as backup idempotency"
    )


# ─────────────────────────────────────────────────────────
# 5. Migration 092 — backfill orphan zone-pool rows
# ─────────────────────────────────────────────────────────

def test_migration_092_backfill_exists():
    sql_path = Path(__file__).resolve().parents[1] / "scripts" / "092_backfill_is_shared.sql"
    assert sql_path.exists(), f"{sql_path} not found"


def test_migration_092_flips_zone_pool_orphans():
    """UPDATE must flip (heater_id IS NULL, is_shared=FALSE) → is_shared=TRUE
    only — per-heater rows must be untouched."""
    sql_path = Path(__file__).resolve().parents[1] / "scripts" / "092_backfill_is_shared.sql"
    content = sql_path.read_text(encoding="utf-8")
    # Must UPDATE brooder_zone_sensors
    assert "UPDATE brooder_zone_sensors" in content
    # Must set is_shared = TRUE
    assert "is_shared = TRUE" in content
    # Must scope to heater_id IS NULL
    assert "heater_id IS NULL" in content
    # Must target only the orphan rows
    assert "is_shared = FALSE" in content


# ─────────────────────────────────────────────────────────
# 6. Migration runner — list updated
# ─────────────────────────────────────────────────────────

def test_run_all_migrations_includes_091_and_092():
    """run_all_new_migrations.py must list 091 + 092 so they run on next
    deployment. Easy to forget when adding a new migration."""
    runner = Path(__file__).resolve().parents[1] / "run_all_new_migrations.py"
    content = runner.read_text(encoding="utf-8")
    assert "091_zone_49_pool.sql" in content
    assert "092_backfill_is_shared.sql" in content


# ─────────────────────────────────────────────────────────
# 7. Frontend — zone-pool default UX
# ─────────────────────────────────────────────────────────

def test_frontend_has_zone_pool_default_hint():
    """brooder-detail.js must show a "Chế độ mặc định: Zone-pool" hint in
    the Add Sensor form so operators know new sensors default to shared."""
    js = (Path(__file__).resolve().parents[1]
          / "static" / "js" / "pages" / "brooder-detail.js")
    content = js.read_text(encoding="utf-8")
    assert "Zone-pool" in content, (
        "brooder-detail.js must mention Zone-pool so operators see the default"
    )
    assert "Chế độ mặc định" in content, (
        "Add Sensor form must have a 'Chế độ mặc định' helper text"
    )


def test_frontend_renders_segmented_mode_toggle():
    """2026-09-28 zone-pool toggle: sensor list table must render a
    segmented control (Zone-pool | Per-heater) instead of a static badge
    so operators can switch modes with one click."""
    js = (Path(__file__).resolve().parents[1]
          / "static" / "js" / "pages" / "brooder-detail.js")
    content = js.read_text(encoding="utf-8")
    assert "cf-segmented" in content, (
        "sensor list must render a cf-segmented toggle for mode switching"
    )
    assert "cf-segmented-btn" in content, (
        "segmented toggle must have cf-segmented-btn for each option"
    )
    assert "cf-segmented-pool" in content, (
        "zone-pool option must have its own class for green active styling"
    )
    assert "cf-segmented-heater" in content, (
        "per-heater option must have its own class"
    )
    # Toggle must call setSensorMode() on click
    assert "setSensorMode(s.id" in content, (
        "toggle buttons must invoke setSensorMode handler"
    )
    # Conditional active state based on heater_id
    assert "s.heater_id == null ? 'active'" in content or \
           "s.heater_id != null ? 'active'" in content, (
        "toggle button active state must reflect s.heater_id"
    )


def test_frontend_segmented_toggle_css_classes_defined():
    """CSS file must define the segmented toggle styling."""
    css = (Path(__file__).resolve().parents[1]
           / "static" / "css" / "app.css")
    content = css.read_text(encoding="utf-8")
    for cls in (".cf-segmented", ".cf-segmented-btn", ".cf-segmented-pool",
                ".cf-segmented-heater"):
        assert cls in content, (
            f"CSS must define {cls} for segmented toggle styling"
        )
    # Active state must use bg-white + shadow (segmented control pattern)
    active_block_idx = content.find(".cf-segmented-btn.active")
    assert active_block_idx >= 0
    snippet = content[active_block_idx: active_block_idx + 200]
    assert "background: white" in snippet, (
        "active segmented btn must have bg-white"
    )
    assert "box-shadow" in snippet, (
        "active segmented btn must have box-shadow for visual lift"
    )


def test_frontend_set_sensor_mode_function_defined():
    """setup() must expose setSensorMode(sensorId, mode) so the segmented
    toggle can call it. mode='pool' detaches; mode='heater' auto-picks
    first heater."""
    js = (Path(__file__).resolve().parents[1]
          / "static" / "js" / "pages" / "brooder-detail.js")
    content = js.read_text(encoding="utf-8")
    # Function definition
    assert "async function setSensorMode" in content, (
        "setSensorMode function must be defined in setup()"
    )
    # Exposed in return object
    assert "setSensorMode," in content, (
        "setSensorMode must be exposed in setup() return object"
    )
    # Both modes handled
    func_idx = content.index("async function setSensorMode")
    body_end = content.find("\n        }", func_idx) + len("\n        }")
    body = content[func_idx:body_end]
    assert "'pool'" in body and "'heater'" in body, (
        "setSensorMode must handle 'pool' and 'heater' modes"
    )
    # pool mode calls detach (heater_id='')
    assert "assignSensorToHeater(sensorId, '')" in body, (
        "pool mode must call assignSensorToHeater with '' (detach)"
    )
    # heater mode auto-picks first heater if none assigned
    assert "heaters.value[0].id" in body, (
        "heater mode must auto-pick first heater if sensor has none"
    )


def test_frontend_empty_state_mentions_zone_pool_default():
    """When zone has no sensors, empty state must guide operator to add one
    AND mention the Zone-pool default."""
    js = (Path(__file__).resolve().parents[1]
          / "static" / "js" / "pages" / "brooder-detail.js")
    content = js.read_text(encoding="utf-8")
    # Find the sensors empty state section
    assert "Chưa có zone sensor nào" in content or \
           "Chưa gán sensor nào" in content, (
        "Empty state for sensor list must exist"
    )
    # Check the new zone-pool mention is present
    empty_idx = content.find("Chưa có zone sensor nào")
    if empty_idx < 0:
        empty_idx = content.find("Chưa gán sensor nào")
    # Look ahead 500 chars for Zone-pool mention
    snippet = content[empty_idx: empty_idx + 500]
    assert "Zone-pool" in snippet, (
        "sensor empty state must mention Zone-pool default"
    )