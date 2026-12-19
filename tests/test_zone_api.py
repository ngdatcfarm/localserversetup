"""
Tests for the zone API surface.

We focus on what's testable without a live database:
  1. Pydantic schema validation (the wire contract for POST/PUT payloads)
  2. Route registration (paths + methods + handler names) so a renamed
     endpoint fails CI before it ships.

The full CRUD roundtrip needs a live TimescaleDB + MQTT broker and is
covered by manual smoke tests in docs/ and the verification plan in
the implementation plan.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Stub cv2 to avoid pulling OpenCV (matches test_project_smoke.py)
import types
fake_cv2 = types.SimpleNamespace(
    CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
    CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
    cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
)
sys.modules.setdefault("cv2", fake_cv2)

import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from src.server.routes.brooder import (  # noqa: E402
    ZoneCreate, ZoneUpdate, HeaterCreate, HeaterUpdate,
    ZoneSensorAttach, ZoneSensorPatch, MemberAttach,
    SetpointSet, FallbackDeltaSet,
    ZoneSensorHeaterAssign,
)


# ─── ZoneCreate ────────────────────────────────────────────────
def test_zone_create_minimal_required_field():
    z = ZoneCreate(name="Zone A")
    assert z.barn_id is None
    assert z.name == "Zone A"
    assert z.manual_setpoint is None
    assert z.fallback_delta_c == 0.0
    assert z.max_total_w is None
    assert z.enabled is True
    assert z.notes is None


def test_zone_create_full_payload():
    z = ZoneCreate(
        barn_id="barn-04", name="Trại 4 - Zone A",
        manual_setpoint=33.5, fallback_delta_c=1.5,
        max_total_w=6000.0, enabled=True, notes="Day-old chicks",
    )
    assert z.barn_id == "barn-04"
    assert z.manual_setpoint == 33.5


def test_zone_create_rejects_empty_name():
    with pytest.raises(ValidationError) as exc:
        ZoneCreate(name="")
    assert "name" in str(exc.value)


def test_zone_create_rejects_oversized_name():
    with pytest.raises(ValidationError):
        ZoneCreate(name="x" * 101)


def test_zone_create_rejects_setpoint_out_of_range():
    # 45°C is the absolute hardware thermostat cap; below 0 is impossible
    with pytest.raises(ValidationError):
        ZoneCreate(name="Z", manual_setpoint=46.0)
    with pytest.raises(ValidationError):
        ZoneCreate(name="Z", manual_setpoint=-1.0)


def test_zone_create_rejects_fallback_delta_out_of_range():
    with pytest.raises(ValidationError):
        ZoneCreate(name="Z", fallback_delta_c=6.0)
    with pytest.raises(ValidationError):
        ZoneCreate(name="Z", fallback_delta_c=-6.0)


def test_zone_create_accepts_boundary_values():
    # Boundary checks — ge/le should accept the exact bounds.
    # F1 (2026-12-05): manual_setpoint now sits in the operator band
    # 28–35 °C (scripts/122_manual_setpoint_band.sql + Pydantic ge/le).
    ZoneCreate(name="Z", manual_setpoint=28.0)
    ZoneCreate(name="Z", manual_setpoint=35.0)
    ZoneCreate(name="Z", fallback_delta_c=-5.0)
    ZoneCreate(name="Z", fallback_delta_c=5.0)
    with pytest.raises(ValidationError):
        ZoneCreate(name="Z", manual_setpoint=27.9)
    with pytest.raises(ValidationError):
        ZoneCreate(name="Z", manual_setpoint=35.1)


# ─── ZoneUpdate ────────────────────────────────────────────────
def test_zone_update_all_fields_optional():
    z = ZoneUpdate()
    assert z.name is None
    assert z.manual_setpoint is None
    assert z.fallback_delta_c is None
    assert z.max_total_w is None
    assert z.enabled is None
    assert z.is_active is None
    assert z.notes is None


def test_zone_update_partial():
    z = ZoneUpdate(name="New name", enabled=False)
    assert z.name == "New name"
    assert z.enabled is False
    # Unset fields stay None
    assert z.manual_setpoint is None


def test_zone_update_validates_ranges_when_present():
    # Note: ZoneUpdate.manual_setpoint is intentionally unconstrained
    # (None means "clear override" — back to day-age auto).
    # Only fallback_delta_c carries a range guard.
    with pytest.raises(ValidationError):
        ZoneUpdate(fallback_delta_c=10.0)  # > 5
    with pytest.raises(ValidationError):
        ZoneUpdate(fallback_delta_c=-10.0)  # < -5


def test_zone_update_clear_manual_setpoint_with_none():
    """Pydantic distinguishes 'omit' (None field) from 'set to None' — but
    manual_setpoint is Optional[float] with no validator, so passing
    None explicitly is allowed. The route handler interprets None as
    'clear override' (back to day-age auto)."""
    z = ZoneUpdate(manual_setpoint=None)
    assert z.manual_setpoint is None


# ─── HeaterCreate ──────────────────────────────────────────────
def test_heater_create_channel_must_be_1_or_2():
    h = HeaterCreate(device_code="esp-brooder-01", channel=1)
    assert h.channel == 1
    h2 = HeaterCreate(device_code="esp-brooder-01", channel=2)
    assert h2.channel == 2
    with pytest.raises(ValidationError):
        HeaterCreate(device_code="esp", channel=0)
    with pytest.raises(ValidationError):
        HeaterCreate(device_code="esp", channel=3)


def test_heater_create_default_max_power():
    h = HeaterCreate(device_code="esp", channel=1)
    assert h.max_power_w == 1500.0
    assert h.enabled is True
    assert h.label is None


def test_heater_create_rejects_zero_or_negative_wattage():
    with pytest.raises(ValidationError):
        HeaterCreate(device_code="esp", channel=1, max_power_w=0)
    with pytest.raises(ValidationError):
        HeaterCreate(device_code="esp", channel=1, max_power_w=-100)


def test_heater_create_rejects_oversized_wattage():
    # 10000W is the documented hard cap (industrial heaters go higher
    # but we don't have that hardware)
    with pytest.raises(ValidationError):
        HeaterCreate(device_code="esp", channel=1, max_power_w=10001.0)


def test_heater_create_accepts_boundary_wattage():
    HeaterCreate(device_code="esp", channel=1, max_power_w=10000.0)


# ─── HeaterUpdate ──────────────────────────────────────────────
def test_heater_update_all_optional():
    u = HeaterUpdate()
    assert u.label is None
    assert u.max_power_w is None
    assert u.enabled is None


def test_heater_update_partial():
    u = HeaterUpdate(label="Chảo chính", enabled=False)
    assert u.label == "Chảo chính"
    assert u.enabled is False


def test_heater_update_max_power_must_be_positive():
    with pytest.raises(ValidationError):
        HeaterUpdate(max_power_w=0)


# ─── ZoneSensorAttach / Patch ──────────────────────────────────
def test_zone_sensor_attach_weight_default():
    s = ZoneSensorAttach(sensor_device_code="sensor-01")
    assert s.weight == 1.0
    assert s.label is None


def test_zone_sensor_attach_weight_range():
    # ge=0 (operator can disable by setting 0), le=10
    ZoneSensorAttach(sensor_device_code="s", weight=0.0)
    ZoneSensorAttach(sensor_device_code="s", weight=10.0)
    with pytest.raises(ValidationError):
        ZoneSensorAttach(sensor_device_code="s", weight=-1.0)
    with pytest.raises(ValidationError):
        ZoneSensorAttach(sensor_device_code="s", weight=11.0)


def test_zone_sensor_patch_all_optional():
    p = ZoneSensorPatch()
    assert p.weight is None
    assert p.label is None


# ─── MemberAttach ──────────────────────────────────────────────
def test_member_attach_role_default():
    m = MemberAttach(device_code="esp-brooder-01")
    assert m.role == "member"


def test_member_attach_role_must_be_member_or_lead():
    MemberAttach(device_code="esp", role="member")
    MemberAttach(device_code="esp", role="lead")
    with pytest.raises(ValidationError):
        MemberAttach(device_code="esp", role="primary")  # not in pattern


def test_member_attach_device_code_required():
    with pytest.raises(ValidationError):
        MemberAttach()


# ─── SetpointSet / FallbackDeltaSet (shared with legacy) ───────
def test_setpoint_set_accepts_null_to_clear_override():
    s = SetpointSet(setpoint=None, note="clearing manual override")
    assert s.setpoint is None


def test_setpoint_set_validates_range():
    # F1: manual override clamped to the operator band 28–35 °C — colder/
    # warmer regimes belong to the automatic profile path, not a manual
    # override. None (clear) is covered by
    # test_setpoint_set_accepts_null_to_clear_override.
    SetpointSet(setpoint=30.0)
    SetpointSet(setpoint=28.0)
    SetpointSet(setpoint=35.0)
    with pytest.raises(ValidationError):
        SetpointSet(setpoint=35.1)
    with pytest.raises(ValidationError):
        SetpointSet(setpoint=27.9)


def test_fallback_delta_set_required_field():
    with pytest.raises(ValidationError):
        FallbackDeltaSet()
    f = FallbackDeltaSet(fallback_delta_c=1.5)
    assert f.fallback_delta_c == 1.5


def test_fallback_delta_set_range():
    FallbackDeltaSet(fallback_delta_c=-5.0)
    FallbackDeltaSet(fallback_delta_c=5.0)
    with pytest.raises(ValidationError):
        FallbackDeltaSet(fallback_delta_c=6.0)


# ─── BoostRequest (S4, 2026-12-06; 2026-12-15 widened 4h → 12h) ──
def test_boost_request_allows_12h_and_continuous():
    from src.server.routes.brooder import BoostRequest
    # Old 4h cap is now inside envelope — still valid.
    BoostRequest(duration_s=14400, power_pct=95)
    # New 12h cap must validate.
    b = BoostRequest(duration_s=43200, power_pct=95)
    assert b.continuous is False
    BoostRequest(duration_s=43200, power_pct=95, continuous=True)
    # 12h + 1s must reject.
    with pytest.raises(ValidationError):
        BoostRequest(duration_s=43201)
    # The old ≤60s cap is gone — 3600 must validate now.
    BoostRequest(duration_s=3600)


# ─── Route registration ────────────────────────────────────────
def _get_brooder_routes():
    """Return list of (method, path, handler_name) for brooder router.

    The router is mounted under /api/brooder in main.py; we strip that
    prefix here so the assertions stay readable and decoupled from the
    mount path.
    """
    from src.server.routes.brooder import router
    PREFIX = "/api/brooder"
    out = []
    for r in router.routes:
        methods = sorted(r.methods - {"HEAD"})
        for m in methods:
            path = r.path
            if path.startswith(PREFIX):
                path = path[len(PREFIX):]
            out.append((m, path, r.name))
    return out


def test_all_zone_routes_registered():
    """If a route gets renamed or removed, the frontend's API namespace
    breaks — fail CI here, not at runtime in the browser."""
    expected = {
        ("GET",   "/zones"),
        ("GET",   "/zones/{zone_id}"),
        ("POST",  "/zones"),
        ("PUT",   "/zones/{zone_id}"),
        ("DELETE", "/zones/{zone_id}"),
        ("GET",   "/zones/{zone_id}/heaters"),
        ("POST",  "/zones/{zone_id}/heaters"),
        ("GET",   "/zones/{zone_id}/heaters/power"),
        ("PUT",   "/heaters/{heater_id}"),
        ("DELETE", "/heaters/{heater_id}"),
        ("GET",   "/zones/{zone_id}/sensors"),
        ("POST",  "/zones/{zone_id}/sensors"),
        ("PUT",   "/zones/{zone_id}/sensors/{sensor_code}"),
        ("DELETE", "/zones/{zone_id}/sensors/{sensor_code}"),
        ("GET",   "/zones/{zone_id}/members"),
        ("POST",  "/zones/{zone_id}/members"),
        ("DELETE", "/zones/{zone_id}/members/{device_code}"),
        ("GET",   "/zones/{zone_id}/members/available"),
        ("POST",  "/zones/{zone_id}/setpoint"),
        ("POST",  "/zones/{zone_id}/fallback-delta"),
        ("GET",   "/zones/{zone_id}/setpoint-history"),
        ("GET",   "/zones/{zone_id}/telemetry"),
        # Phase C — heater-first PID endpoints (2026-09-21)
        ("POST",  "/heaters/{heater_id}/setpoint"),
        ("POST",  "/heaters/{heater_id}/fallback-delta"),
        # per-heater setpoint-history GET removed in the 2026-12 FE tidy —
        # zone-level /zones/{id}/setpoint-history is the audit source now.
        ("POST",  "/zone-sensors/{sensor_id}/heater"),
        # S4 (2026-12-06) — emergency powers
        ("POST",  "/zones/{zone_id}/boost/ack"),
        ("POST",  "/zones/{zone_id}/emergency-stop"),
        ("GET",   "/zones/{zone_id}/emergency-stop"),
        ("POST",  "/zones/{zone_id}/emergency-stop/release"),
        # S2 (2026-12-06) — open-loop test mode + env verdict
        ("POST",  "/zones/{zone_id}/test-mode"),
        ("GET",   "/zones/{zone_id}/test-mode"),
        ("GET",   "/zones/{zone_id}/env"),
        # 140 (2026-12-16) — cai nhiệt (weaning ramp → 0 hold + resume)
        ("POST",  "/zones/{zone_id}/wean"),
        ("GET",   "/zones/{zone_id}/wean"),
        # S3 — unified thermal controller
        ("GET",   "/zones/{zone_id}/thermal"),
        ("POST",  "/zones/{zone_id}/thermal"),
        ("GET",   "/thermal/tuning"),
        ("POST",  "/thermal/tuning"),
        # S5 (2026-12-07) — aggregate dashboard (1 call thay 10 poll chain)
        ("GET",   "/zones/{zone_id}/dashboard"),
    }
    actual = {(m, p) for (m, p, _name) in _get_brooder_routes()}
    missing = expected - actual
    assert not missing, f"Missing zone routes: {missing}"


# ─── _controller_owner (S5 — chuỗi ưu tiên dashboard badge) ──────
def test_controller_owner_priority_chain():
    """estop > boost > standby > test > THERMAL > MANIFEST > PLUS TIME.
    The FE renders exactly one badge from this — the chain lives here,
    not in the template."""
    from src.server.routes.brooder import _controller_owner
    on = lambda k: {k: True}
    zone_on = {"thermal_enabled": True}
    zone_off = {"thermal_enabled": False}
    # 1. estop thắng mọi thứ
    assert _controller_owner(zone_on, on("boost_active"), on("standby_active"),
                             on("emergency_stop"), on("test_mode_active"),
                             on("manifest_active")) == "ESTOP"
    # 2. boost thắng standby/test/thermal/manifest
    assert _controller_owner(zone_on, on("boost_active"), on("standby_active"),
                             None, on("test_mode_active"),
                             on("manifest_active")) == "BOOST"
    # 3. standby thắng test/thermal/manifest
    assert _controller_owner(zone_on, None, on("standby_active"),
                             None, on("test_mode_active"),
                             on("manifest_active")) == "STANDBY"
    # 4. test thắng wean/thermal/manifest
    assert _controller_owner(zone_on, None, None, None,
                             on("test_mode_active"),
                             on("manifest_active"),
                             on("wean_active")) == "TEST"
    # 4b. wean (140) thắng thermal/manifest nhưng thua test
    assert _controller_owner(zone_on, None, None, None, None,
                             on("manifest_active"),
                             on("wean_active")) == "WEAN"
    # 5. thermal_enabled thắng manifest (không có override)
    assert _controller_owner(zone_on, None, None, None, None,
                             on("manifest_active")) == "THERMAL"
    # 6. manifest khi thermal tắt
    assert _controller_owner(zone_off, None, None, None, None,
                             on("manifest_active")) == "MANIFEST"
    # 7. mặc định + payload None bất kỳ → PLUS_TIME
    assert _controller_owner(zone_off, None, None, None, None, None) == "PLUS_TIME"
    assert _controller_owner(None, {}, {}, {}, {}, {}) == "PLUS_TIME"


def test_legacy_node_routes_still_present():
    """Backward compat — the legacy /nodes/{code}/... routes must remain
    registered. The frontend legacy page depends on them and the
    delegation guards in routes/brooder.py depend on them."""
    legacy = {
        ("GET",   "/nodes"),
        ("GET",   "/nodes/{code}"),
        ("POST",  "/nodes"),
        ("PUT",   "/nodes/{code}"),
        ("DELETE", "/nodes/{code}"),
        ("POST",  "/nodes/{code}/setpoint"),
        ("POST",  "/nodes/{code}/fallback-delta"),
        ("GET",   "/nodes/{code}/telemetry"),
        ("GET",   "/nodes/{code}/setpoint-history"),
        ("GET",   "/nodes/{code}/zone-sensors"),
        ("POST",  "/nodes/{code}/zone-sensors"),
        ("PUT",   "/nodes/{code}/zone-sensors/{sensor_code}"),
        ("DELETE", "/nodes/{code}/zone-sensors/{sensor_code}"),
        ("GET",   "/zone-sensors/available"),
    }
    actual = {(m, p) for (m, p, _name) in _get_brooder_routes()}
    missing = legacy - actual
    assert not missing, f"Missing legacy routes: {missing}"


# ─── ZoneSensorHeaterAssign (Phase C — heater-first PID, 2026-09-21) ──
def test_zone_sensor_heater_assign_default_detach():
    """heater_id defaults to None → detach sensor (zone-level pool only)."""
    a = ZoneSensorHeaterAssign()
    assert a.heater_id is None


def test_zone_sensor_heater_assign_accepts_int():
    a = ZoneSensorHeaterAssign(heater_id=42)
    assert a.heater_id == 42


def test_zone_sensor_heater_assign_rejects_string():
    with pytest.raises(ValidationError):
        ZoneSensorHeaterAssign(heater_id="abc")


# ─── Per-heater setpoint / fallback_delta (Phase C → dedicated routes) ──
# PUT /heaters/{id} (HeaterUpdate) no longer carries manual_setpoint /
# fallback_delta_c — those moved to POST /heaters/{id}/setpoint
# (SetpointSet) and POST /heaters/{id}/fallback-delta (FallbackDeltaSet)
# in the 2026-12 tidy, both delegating to heater_controller.
def test_heater_setpoint_clears_with_none():
    """Passing None means 'clear' — not '0°C'. Schema accepts None."""
    s = SetpointSet(setpoint=None)
    assert s.setpoint is None


def test_heater_setpoint_range():
    SetpointSet(setpoint=30.5)
    SetpointSet(setpoint=28.0)
    SetpointSet(setpoint=35.0)
    with pytest.raises(ValidationError):
        SetpointSet(setpoint=35.1)
    with pytest.raises(ValidationError):
        SetpointSet(setpoint=27.9)


def test_heater_fallback_delta_range():
    FallbackDeltaSet(fallback_delta_c=0.0)
    FallbackDeltaSet(fallback_delta_c=-5.0)
    FallbackDeltaSet(fallback_delta_c=5.0)
    with pytest.raises(ValidationError):
        FallbackDeltaSet(fallback_delta_c=5.5)
    with pytest.raises(ValidationError):
        FallbackDeltaSet(fallback_delta_c=-5.5)


# ─── S6 (2026-12-07): env verdict có nhãn tiếng Việt ─────────────────
def test_thermal_state_env_block_has_vietnamese_label():
    """_thermal_state must attach ENV_LABELS_VN label to the env block —
    the FE badge renders plain language ('BÌNH THƯỜNG'), not the raw
    env_class slug. grep-source pattern (no live controller needed)."""
    import inspect
    from src.server.routes import brooder as brooder_routes
    from src.iot.thermal_model import ENV_LABELS_VN
    src = inspect.getsource(brooder_routes._thermal_state)
    assert "ENV_LABELS_VN" in src, (
        "_thermal_state must import ENV_LABELS_VN for env.label"
    )
    assert '"label"' in src, "env block must carry a 'label' key"
    # Every classifier output class has a label (FE never shows a bare slug)
    for cls in ("env_hot", "capacity_gap", "control_error",
                "sensor_stale", "ok"):
        assert cls in ENV_LABELS_VN, f"ENV_LABELS_VN missing {cls}"


def test_brooder_detail_s6_language_layer():
    """S6 re-org: the page must expose the plain-language layer
    (statusSentence / ENV_BADGE / thermalModelSentence) and keep exactly
    three action cards in section 8."""
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    for token in (
        "const statusSentence = computed(",
        "const ENV_BADGE = {",
        "function thermalModelSentence(",
        "statusSentence, ENV_BADGE,",      # exposed in setup() return
        "thermalModelSentence, thermalModelTooltip,",
    ):
        assert token in content, f"S6 language layer missing: {token!r}"
    # Three action cards — old standalone cards must be gone
    assert "Bộ điều khiển</span>" in content
    assert "Thí nghiệm &amp; Khẩn cấp" in content
    assert "Cấu hình nâng cao" in content
    assert "Manual Override (toàn zone)" not in content   # old card title
    assert "Gia nhiệt nhanh (sấy trấu)" not in content   # old card title
    assert "Chờ gà (giữ nhiệt thấp)" not in content      # old card title
    # Fallback delta moved INTO the advanced card (still wired)
    assert "@click=\"saveFallbackDelta\"" in content
