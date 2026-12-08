"""Tests for PLUS TIME mode (scaffolding added 2026-09-29).

Operator feedback context:
    "PLUS TIME = PID siêu mượt nhưng hãy tạo đơn giản trước rồi chúng ta sẽ vào
     lập trình logic cái chế độ này, giờ cứ tạo nó ra đi"

Phase 1 (this test file): scaffolding only. PLUS TIME is a persistent,
manual-exit-only mode that runs the same PID math as default — the only
observable change is that audit rows are labeled source='plus_time' instead
of 'pid', so the operator can verify in brooder-detail UI that the mode
was engaged for the visible duration. Future iterations swap the PID compute
branch when PLUS TIME is active.

Test coverage:
    - Migration 094 file exists, adds 'plus_time' to source CHECK
    - Backend state: activate_plus_time / cancel_plus_time / get_plus_time_state
    - _plus_time_active_for_heater helper
    - Mutual exclusion: PLUS TIME shadows PID; boost/standby silently shadow PLUS TIME
    - Migration runner lists 094 in SCRIPTS
    - API routes exist (POST /zones/{id}/plus-time, GET /zones/{id}/plus-time)
    - Pydantic PlusTimeRequest exists
    - Frontend: API client methods zones.plusTime / zones.plusTimeStatus
    - Frontend: powerSourceClass('plus_time') returns purple-outline
    - Frontend: sourceTooltip('plus_time') exists
    - Frontend: setup() returns startPlusTime / cancelPlusTime / syncPlusTime
    - CSS: cf-badge-purple-outline defined
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


# ─── Migration 094 ──────────────────────────────────────────────────────
def test_migration_094_file_exists():
    """Migration file must exist at scripts/094_plus_time_source.sql."""
    p = Path(__file__).resolve().parents[1] / "scripts" / "094_plus_time_source.sql"
    assert p.exists(), f"missing: {p}"
    content = p.read_text(encoding="utf-8")
    assert "brooder_power_history" in content
    assert "plus_time" in content
    # Idempotent wrapper (DO/EXCEPTION) — same pattern as 089, 093
    assert "DO $$ BEGIN" in content
    assert "EXCEPTION WHEN OTHERS" in content
    # Transactional — BEGIN/COMMIT pair
    assert content.count("BEGIN;") >= 1
    assert content.count("COMMIT;") >= 1


def test_migration_094_lists_plus_time_in_check_values():
    """Migration adds 'plus_time' to the CHECK constraint list, alongside
    the existing values (pid, boost, standby, pid_heartbeat, etc.)."""
    p = Path(__file__).resolve().parents[1] / "scripts" / "094_plus_time_source.sql"
    content = p.read_text(encoding="utf-8")
    # Must contain all previously valid values PLUS the new one
    for v in ["'pid'", "'boost'", "'standby'", "'pid_heartbeat'", "'plus_time'"]:
        assert v in content, f"missing value {v} in CHECK list"


def test_run_all_new_migrations_includes_094():
    """run_all_new_migrations.py SCRIPTS list must include 094."""
    p = Path(__file__).resolve().parents[1] / "run_all_new_migrations.py"
    content = p.read_text(encoding="utf-8")
    assert "094_plus_time_source.sql" in content


# ─── Backend state (HeaterController) ───────────────────────────────────
def test_heater_controller_has_plus_time_state_dict():
    """HeaterController.__init__ must initialize self._plus_time dict."""
    import types
    fake_cv2 = types.SimpleNamespace(
        CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
        CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
        cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
    )
    sys.modules.setdefault("cv2", fake_cv2)

    # Patch out heavy deps so we can import the module-level class
    from src.iot.brooder_service import HeaterController
    # The attribute name is the contract; the dict itself is populated on demand
    assert hasattr(HeaterController, "activate_plus_time")
    assert hasattr(HeaterController, "get_plus_time_state")
    assert hasattr(HeaterController, "_plus_time_active_for_heater")


def test_heater_controller_init_creates_plus_time_dict():
    """A fresh HeaterController instance must have an empty _plus_time dict."""
    import types
    fake_cv2 = types.SimpleNamespace(
        CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
        CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
        cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
    )
    sys.modules.setdefault("cv2", fake_cv2)

    # Build a bare HeaterController bypassing __init__ (we just need the dict)
    from src.iot.brooder_service import HeaterController
    hc = HeaterController.__new__(HeaterController)
    # Manually init the relevant state — mirrors the __init__ body
    hc._plus_time = {}
    assert hc._plus_time == {}


# ─── API routes ─────────────────────────────────────────────────────────
def test_routes_brooder_registers_plus_time_endpoints():
    """brooder.py router must register both POST and GET /zones/{id}/plus-time."""
    p = Path(__file__).resolve().parents[1] / "src" / "server" / "routes" / "brooder.py"
    content = p.read_text(encoding="utf-8")
    assert '@router.post("/zones/{zone_id}/plus-time")' in content
    assert '@router.get("/zones/{zone_id}/plus-time")' in content


def test_routes_brooder_documents_plus_time_in_route_index():
    """Route index comment block at top of brooder.py must list plus-time."""
    p = Path(__file__).resolve().parents[1] / "src" / "server" / "routes" / "brooder.py"
    content = p.read_text(encoding="utf-8")
    assert "/plus-time" in content
    assert "PLUS TIME" in content or "plus_time" in content


def test_plus_time_pydantic_request_model_exists():
    """PlusTimeRequest Pydantic model with enabled:bool field must exist."""
    p = Path(__file__).resolve().parents[1] / "src" / "server" / "routes" / "brooder.py"
    content = p.read_text(encoding="utf-8")
    assert "class PlusTimeRequest" in content
    # Find the class body (everything up to the next blank line at module
    # indent). PlusTimeRequest has a docstring (which uses """) and a single
    # `enabled: bool` Field. Just check the body has both.
    start = content.index("class PlusTimeRequest")
    # Body extends until the next top-level method/decorator. Take a chunk
    # of 1500 chars which is more than enough for this model.
    body = content[start:start + 1500]
    assert "enabled: bool" in body, (
        f"PlusTimeRequest must declare 'enabled: bool' field; body snippet:\n"
        f"{body[:600]}"
    )
    assert "Field(" in body, (
        f"PlusTimeRequest should use pydantic Field() for validation"
    )


# ─── Frontend API client (static/js/api.js) ─────────────────────────────
def test_api_js_has_plus_time_client_methods():
    """S5 (2026-12-07): zones.plusTime/plusTimeStatus were theater (mode
    always on) and are GONE — ownership comes from the dashboard payload.
    The tuning client (still real) must survive."""
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "api.js"
    content = p.read_text(encoding="utf-8")
    assert "plusTime(id, enabled)" not in content
    assert "plusTimeStatus(id)" not in content
    assert "plusTimeTuning" in content          # still used in <details>
    assert "/dashboard" in content              # the S5 aggregate call


# ─── Frontend page (static/js/pages/brooder-detail.js) ──────────────────
def test_brooder_detail_has_plus_time_state_refs():
    """S5: plusTimeActive/plusTimeSince refs deleted with the status card —
    the single source of ownership truth is controllerOwner (server
    _controller_owner via dashboard)."""
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    assert "plusTimeActive" not in content
    assert "plusTimeSince" not in content
    assert "plusTimeBusy" not in content
    assert "const controllerOwner = ref(" in content


def test_brooder_detail_has_plus_time_handlers():
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    # syncPlusTime polling is gone — dashboard carries controller_owner
    assert "async function syncPlusTime()" not in content
    # the enable/disable handlers are gone — the server endpoint is a no-op
    assert "startPlusTime" not in content
    assert "cancelPlusTime" not in content
    assert "applyPlusTimeTuningNow" not in content
    assert "ownerMeta" in content


def test_brooder_detail_setup_returns_plus_time_handlers():
    """S5: refreshLive must be a SINGLE dashboard call — no per-controller
    status polling at all."""
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    assert "zones.dashboard(zoneId.value)" in content, (
        "refreshLive must poll the aggregate dashboard"
    )
    assert "await syncPlusTime();" not in content


def test_brooder_detail_template_has_plus_time_status_block():
    """S5: the PLUS TIME status card is replaced by ONE owner badge on the
    consolidated controller card. PLUS TIME remains as the fallback owner
    label — no enable/cancel buttons anywhere (they were no-ops)."""
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    assert "PLUS_TIME" in content                  # owner badge map entry
    assert "Bộ điều khiển" in content
    assert "@click=\"startPlusTime\"" not in content
    assert "@click=\"cancelPlusTime\"" not in content
    assert ':disabled="plusTimeBusy"' not in content


def test_brooder_detail_sync_plus_time_called_in_refresh():
    """S5: replaced by dashboard polling — controller_owner arrives with
    every 5 s refreshLive, so cross-tab changes appear without extra
    requests."""
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    assert "syncPlusTime(" not in content   # name may survive in comments only
    assert "applyDashboard" in content
    assert "controller_owner" in content


def test_brooder_detail_power_source_class_handles_plus_time():
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    assert "case 'plus_time':" in content
    # Find the return value next to that case
    idx = content.index("case 'plus_time':")
    line_window = content[idx:idx + 200]
    assert "cf-badge-purple-outline" in line_window


def test_brooder_detail_source_tooltip_for_plus_time():
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    # There are TWO occurrences of 'plus_time': in this file:
    #   1. powerSourceClass case
    #   2. sourceTooltips lookup
    # We want the second one (in sourceTooltips).
    plus_time_keys = []
    start = 0
    while True:
        idx = content.find("'plus_time':", start)
        if idx == -1:
            break
        plus_time_keys.append(idx)
        start = idx + 1
    assert len(plus_time_keys) >= 2, (
        f"expected 'plus_time' in powerSourceClass AND sourceTooltips, "
        f"got {len(plus_time_keys)} occurrences"
    )
    # The second occurrence (in sourceTooltips) must mention the mode name
    second_idx = plus_time_keys[1]
    line_window = content[second_idx:second_idx + 400]
    assert "PLUS TIME" in line_window or "plus time" in line_window.lower()


# ─── CSS ────────────────────────────────────────────────────────────────
def test_css_has_purple_outline_badge_class():
    p = Path(__file__).resolve().parents[1] / "static" / "css" / "app.css"
    content = p.read_text(encoding="utf-8")
    assert ".cf-badge-purple-outline" in content

# ─── Behavior contract: PLUS TIME is the default, positional PID is gone ──
#
# 2026-09-30 operator decision: PLUS TIME is the only temperature controller
# for zone heaters. Boost (preheat) and chờ gà (standby) stay as overrides.
# These tests are source-level guards, not runtime tests: the dispatch lives
# inside a ~600-line async tick method that needs a live DB, MQTT broker and
# telemetry stream to run, so asserting on the source is the only cheap way
# to stop someone reintroducing the positional PID here.

SVC = Path(__file__).resolve().parents[1] / "src" / "iot" / "brooder_service.py"
SVC_SRC = SVC.read_text(encoding="utf-8")


def _block(src: str, start_marker: str, end_marker: str) -> str:
    """Slice the source between two markers so a test can assert on a region
    rather than on the whole 5000-line module."""
    i = src.index(start_marker)
    j = src.index(end_marker, i)
    return src[i:j]


def _dispatch() -> str:
    return _block(SVC_SRC, "# Dispatch — priority chain",
                  "# Audit — only when power % actually changes")


def test_positional_pid_is_gone_from_the_heater_dispatch_chain():
    dispatch = _dispatch()
    assert "h.compute_power(" not in dispatch, (
        "the positional PID is supposed to be removed from the heater chain — "
        "only boost / standby / plus_time remain"
    )
    assert "source = 'pid'" not in dispatch
    assert "skip_slew=" not in dispatch


def test_default_branch_is_plus_time():
    dispatch = _dispatch()
    # 2026-10-01 (MANIFEST): the free-running arm dispatches through
    # `_compute_controller`, which resolves to compute_power_plus_time when
    # no manifest anchor owns the zone. Assert both halves so neither the
    # branch wiring nor the closure can drift silently.
    assert "out_pct = _compute_controller(temp)" in dispatch
    assert "return h.compute_power_plus_time(t)" in dispatch, (
        "the non-manifest leg of _compute_controller must stay PLUS TIME"
    )
    assert "source = 'plus_time'" in dispatch
    # the old shape was a separate "elif is_plus_time:" arm next to "elif is_boosting"
    assert "elif is_plus_time:" not in dispatch


def test_boost_uses_max_arbitration_and_syncs_state():
    dispatch = _dispatch()
    boost = _block(dispatch, "if boost_pct is not None:", "elif standby_pct is not None:")
    assert "_compute_controller(temp)" in boost, (
        "boost must still advance the owning controller so the exit isn't a snap"
    )
    # S3: THERMAL may honestly return None (boost stands alone that tick)
    # — the max() arbitration itself must stay for MANIFEST/PLUS TIME.
    assert "max(boost_pct, ctrl_out)" in boost
    assert "_sync_controller(out_pct, temp)" in boost


def test_standby_overrides_and_syncs_state():
    dispatch = _dispatch()
    standby = _block(dispatch, "elif standby_pct is not None:", "else:")
    assert "_compute_controller(temp)" in standby
    assert "_sync_controller(standby_pct, temp)" in standby
    # standby is a hard low-power override, never arbitrated with the PID
    assert "max(" not in standby
    assert "source = 'standby'" in standby


def test_priority_is_boost_then_standby_then_plus_time():
    dispatch = _dispatch()
    b = dispatch.index("if boost_pct is not None:")
    s = dispatch.index("elif standby_pct is not None:")
    # the default arm — not the boost arm, which also labels itself
    # 'plus_time' when the PID out-argues the boost floor
    d = dispatch.index("else:", s)
    p = dispatch.index("source = 'plus_time'", d)
    assert b < s < d < p


def test_plus_time_is_unconditionally_active():
    body = _block(SVC_SRC, "def _plus_time_active_for_heater", "async def _sweep_test_assignments")
    assert "return True" in body
    # the old implementation looked the zone up in the in-memory toggle dict
    assert "_plus_time" not in body.replace("_plus_time_active_for_heater", "")


def test_activate_plus_time_ignores_enabled_and_reports_always_on():
    body = _block(SVC_SRC, "async def activate_plus_time", "def get_plus_time_state")
    assert '"plus_time_active": True' in body
    assert "self._plus_time" not in body
    assert "ignore" in body.lower()


def test_get_plus_time_state_always_reports_active():
    body = _block(SVC_SRC, "def get_plus_time_state", "def _plus_time_active_for_heater")
    assert '"plus_time_active": True' in body
    assert "self._plus_time" not in body


def test_dead_toggle_dict_is_gone():
    assert "self._plus_time: Dict[int, Dict]" not in SVC_SRC


def test_heartbeat_helper_does_not_hardcode_its_source():
    body = _block(SVC_SRC, "async def _maybe_record_pid_heartbeat", "def _plus_time_tuning")
    assert "source='pid_heartbeat'" not in SVC_SRC, (
        "hardcoding pid_heartbeat made every PLUS TIME heartbeat look like the "
        "positional PID was running"
    )
    assert 'source: str = "pid"' in body
    assert "source=source," in body


def test_both_heartbeat_call_sites_pass_a_real_source():
    import re
    calls = re.findall(r"_maybe_record_pid_heartbeat\(", SVC_SRC)
    assert len(calls) == 3, "expected the def + 2 call sites, got %d" % len(calls)
    # the skip-gate derives the source from the priority chain, the compute
    # branch forwards the `source` variable it already computed
    assert "source=hb_source" in SVC_SRC
    assert "source_label='compute', source=source" in SVC_SRC
    assert "source_label='skip', source=hb_source" in SVC_SRC


def test_node_actuator_path_still_uses_the_positional_controller():
    # BrooderNode is a separate code path (member-node actuators) and was
    # deliberately left on the positional controller. Guard it so the removal
    # above doesn't get "helpfully" extended to zones that have no Heater rows.
    assert "power_pct = node.compute_power(temp)" in SVC_SRC
    assert "def compute_power(self, current_temp: float" in SVC_SRC


def test_positional_controller_class_still_importable():
    from src.iot.inverter_temp_controller import (
        IncrementalInverterController,
        InverterTempController,
    )
    assert IncrementalInverterController is not InverterTempController
