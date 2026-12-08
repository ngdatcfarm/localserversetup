"""Tests for hot-reloadable PLUS TIME tuning (migration 095, 2026-09-30).

The 10 PLUS TIME tuning weights (Kp, Ki, Kd, deadband, slew cap, output
limits, zone thresholds, ramp rate) used to live as module-level floats in
src/iot/brooder_service.py. Changing them required a server restart +
zone re-toggle. With this change they're loaded from the singleton row in
brooder_plus_time_tuning (sourced from scripts/095_plus_time_tuning.sql)
and hot-reloaded via POST /api/brooder/plus-time/tuning.

Coverage:
    - Migration 095 file exists with seed values matching module defaults
    - Singleton constraint + singleton row guards
    - run_all_new_migrations.py lists 095 in SCRIPTS
    - Backend: defaults + bounds dicts, _tuning_hash, _plus_time_tuning,
      load_plus_time_tuning_from_db, update_plus_time_tuning
    - update_plus_time_tuning: range validation, unknown-key rejection,
      cache refresh
    - Heater.compute_power_plus_time recreates controller when hash changes
    - BrooderNode.compute_power_plus_time mirrors same behavior
    - Routes registered (GET + POST /api/brooder/plus-time/tuning)
    - PlusTimeTuningRequest Pydantic model with Field(ge=..., le=...) on all 10 fields
    - Frontend: API client methods plusTimeTuning + plusTimeTuningUpdate
    - Frontend: tuning card, save + apply-now handlers, reactive state
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


# ─── Migration 095 ──────────────────────────────────────────────────────
def test_migration_095_file_exists():
    """Migration file must exist at scripts/095_plus_time_tuning.sql."""
    p = Path(__file__).resolve().parents[1] / "scripts" / "095_plus_time_tuning.sql"
    assert p.exists(), f"missing: {p}"
    content = p.read_text(encoding="utf-8")
    # Must create the singleton table
    assert "brooder_plus_time_tuning" in content
    # Idempotent wrapper (DO/EXCEPTION) — same pattern as 089, 093
    assert "DO $$ BEGIN" in content
    assert "EXCEPTION WHEN duplicate_table" in content
    assert "EXCEPTION WHEN duplicate_object" in content


def test_migration_095_seed_matches_defaults():
    """Seed values must match PLUS_TIME_TUNING_DEFAULTS in brooder_service.py."""
    p = Path(__file__).resolve().parents[1] / "scripts" / "095_plus_time_tuning.sql"
    content = p.read_text(encoding="utf-8")
    # All 10 seed values must appear
    for needle in (
        "14.0", "0.03", "20.0", "0.12", "5.0",
        "0.0", "95.0", "1.0", "0.5", "0.4",
    ):
        assert needle in content, (
            f"migration 095 seed must contain default value {needle!r}"
        )


def test_migration_095_singleton_constraint():
    """Migration adds singleton_id_check constraint id=1."""
    p = Path(__file__).resolve().parents[1] / "scripts" / "095_plus_time_tuning.sql"
    content = p.read_text(encoding="utf-8")
    assert "singleton_id_check" in content
    assert "CHECK (id = 1)" in content


def test_run_all_new_migrations_includes_095():
    """run_all_new_migrations.py SCRIPTS list must include 095."""
    p = Path(__file__).resolve().parents[1] / "run_all_new_migrations.py"
    content = p.read_text(encoding="utf-8")
    assert "095_plus_time_tuning.sql" in content


# ─── Backend: defaults, bounds, hash, cache ─────────────────────────────
def test_brooder_service_exposes_tuning_defaults():
    """PLUS_TIME_TUNING_DEFAULTS must have all 10 keys with float values."""
    p = Path(__file__).resolve().parents[1] / "src" / "iot" / "brooder_service.py"
    content = p.read_text(encoding="utf-8")
    assert "PLUS_TIME_TUNING_DEFAULTS" in content
    # Find the dict literal
    start = content.index("PLUS_TIME_TUNING_DEFAULTS:")
    body = content[start:start + 800]
    for key in (
        "kp", "ki", "kd", "deadband_c", "max_delta_per_cycle",
        "min_output_pct", "max_output_pct", "t_band_c", "t_over_c",
        "ramp_rate_c_per_min",
    ):
        assert key in body, f"PLUS_TIME_TUNING_DEFAULTS missing key {key!r}"


def test_brooder_service_exposes_tuning_bounds():
    """PLUS_TIME_TUNING_BOUNDS must have (lo, hi) tuples for all 10 keys."""
    p = Path(__file__).resolve().parents[1] / "src" / "iot" / "brooder_service.py"
    content = p.read_text(encoding="utf-8")
    assert "PLUS_TIME_TUNING_BOUNDS" in content
    start = content.index("PLUS_TIME_TUNING_BOUNDS:")
    body = content[start:start + 800]
    for key in (
        "kp", "ki", "kd", "deadband_c", "max_delta_per_cycle",
        "min_output_pct", "max_output_pct", "t_band_c", "t_over_c",
        "ramp_rate_c_per_min",
    ):
        assert key in body, f"PLUS_TIME_TUNING_BOUNDS missing key {key!r}"


def test_brooder_service_has_tuning_hash():
    """_tuning_hash() helper exists and is deterministic."""
    # Load the module to call _tuning_hash directly
    import types
    fake_cv2 = types.SimpleNamespace(
        CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
        CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
        cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
    )
    sys.modules.setdefault("cv2", fake_cv2)
    from src.iot.brooder_service import _tuning_hash
    # Determinism: same dict → same hash
    d1 = {"kp": 14.0, "ki": 0.03, "kd": 20.0}
    d2 = {"kp": 14.0, "ki": 0.03, "kd": 20.0}
    assert _tuning_hash(d1) == _tuning_hash(d2)
    # Change detection: different value → different hash
    d3 = {"kp": 18.0, "ki": 0.03, "kd": 20.0}
    assert _tuning_hash(d1) != _tuning_hash(d3)
    # Key ordering independent
    d4 = {"kd": 20.0, "kp": 14.0, "ki": 0.03}
    assert _tuning_hash(d1) == _tuning_hash(d4)


def test_plus_time_tuning_returns_defaults_when_cache_empty():
    """When the module-level cache is empty (e.g. first call before startup
    finished), _plus_time_tuning() returns a copy of the defaults — never
    raises."""
    import types
    fake_cv2 = types.SimpleNamespace(
        CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
        CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
        cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
    )
    sys.modules.setdefault("cv2", fake_cv2)
    import src.iot.brooder_service as bs
    # Force empty cache
    bs._plus_time_tuning_cache.clear()
    t = bs._plus_time_tuning()
    assert isinstance(t, dict)
    # All 10 keys present
    for k in (
        "kp", "ki", "kd", "deadband_c", "max_delta_per_cycle",
        "min_output_pct", "max_output_pct", "t_band_c", "t_over_c",
        "ramp_rate_c_per_min",
    ):
        assert k in t
    # Must NOT be the same dict object as the defaults (so callers can't
    # mutate the cache by accident).
    assert t is not bs.PLUS_TIME_TUNING_DEFAULTS
    # And the module-level defaults are intact
    assert bs.PLUS_TIME_TUNING_DEFAULTS["kp"] == 14.0


def test_load_and_update_tuning_helpers_exist():
    """load_plus_time_tuning_from_db() + update_plus_time_tuning() must be
    defined and async-callable."""
    import inspect
    import types
    fake_cv2 = types.SimpleNamespace(
        CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
        CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
        cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
    )
    sys.modules.setdefault("cv2", fake_cv2)
    from src.iot import brooder_service as bs
    assert hasattr(bs, "load_plus_time_tuning_from_db")
    assert inspect.iscoroutinefunction(bs.load_plus_time_tuning_from_db)
    assert hasattr(bs, "update_plus_time_tuning")
    assert inspect.iscoroutinefunction(bs.update_plus_time_tuning)


def test_update_plus_time_tuning_rejects_unknown_key():
    """Unknown keys raise ValueError before any DB write."""
    import types
    fake_cv2 = types.SimpleNamespace(
        CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
        CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
        cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
    )
    sys.modules.setdefault("cv2", fake_cv2)
    import src.iot.brooder_service as bs

    # Monkey-patch db.execute to a no-op so we never hit the real DB
    class _FakeDB:
        async def execute(self, *args, **kwargs):
            raise AssertionError("db.execute should not be called for unknown key")
        async def fetchrow(self, *args, **kwargs):
            return None

    bs.db = _FakeDB()
    bs._plus_time_tuning_cache.clear()
    try:
        bs._plus_time_tuning()
        # Synchronous Validation via a tiny shim — the actual function is async
        import asyncio
        async def _call():
            return await bs.update_plus_time_tuning({"bogus_field": 1.0})
        try:
            asyncio.run(_call())
        except ValueError as e:
            assert "Unknown tuning field" in str(e)
        else:
            raise AssertionError("expected ValueError for unknown key")
    finally:
        bs._plus_time_tuning_cache.clear()


def test_update_plus_time_tuning_rejects_out_of_range():
    """Out-of-range values raise ValueError before any DB write."""
    import types
    fake_cv2 = types.SimpleNamespace(
        CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
        CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
        cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
    )
    sys.modules.setdefault("cv2", fake_cv2)
    import src.iot.brooder_service as bs

    class _FakeDB:
        async def execute(self, *args, **kwargs):
            raise AssertionError("db.execute should not be called for OOR value")
        async def fetchrow(self, *args, **kwargs):
            return None

    bs.db = _FakeDB()
    bs._plus_time_tuning_cache.clear()
    try:
        bs._plus_time_tuning()
        import asyncio
        async def _call():
            # kp upper bound is 100.0 — 9999.0 must fail
            return await bs.update_plus_time_tuning({"kp": 9999.0})
        try:
            asyncio.run(_call())
        except ValueError as e:
            assert "out of range" in str(e)
        else:
            raise AssertionError("expected ValueError for out-of-range kp")
    finally:
        bs._plus_time_tuning_cache.clear()


# ─── Backend: controller recreation on hash change ──────────────────────
def test_heater_compute_power_plus_time_uses_cache_and_recreates():
    """Heater.compute_power_plus_time must read tuning from cache, set
    _init_tuning_hash on the controller, and recreate when hash changes."""
    p = Path(__file__).resolve().parents[1] / "src" / "iot" / "brooder_service.py"
    content = p.read_text(encoding="utf-8")
    # Method body
    assert "def compute_power_plus_time(self, current_temp" in content
    # Reads tuning from cache
    assert "tuning = _plus_time_tuning()" in content
    # Detects hash mismatch → recreates
    assert "_tuning_hash(tuning)" in content
    assert "_init_tuning_hash" in content
    # Seeds output from last published value (bumpless transfer)
    assert "self.plus_time_pid._current_output = float(self.last_power_pct)" in content
    # Constructor call uses cache values, not removed module constants
    assert "Kp=tuning[" in content or "Kp=tuning[\"kp\"]" in content


def test_brooder_node_compute_power_plus_time_uses_cache_and_recreates():
    """BrooderNode.compute_power_plus_time mirrors Heater behavior."""
    p = Path(__file__).resolve().parents[1] / "src" / "iot" / "brooder_service.py"
    content = p.read_text(encoding="utf-8")
    # Find BrooderNode class block (between class BrooderNode and next class)
    start = content.index("class BrooderNode")
    end = content.index("\nclass ", start + 1)
    body = content[start:end]
    assert "def compute_power_plus_time(self, current_temp" in body
    assert "tuning = _plus_time_tuning()" in body
    assert "_tuning_hash(tuning)" in body
    assert "_init_tuning_hash" in body


def test_incremental_inverter_controller_has_init_tuning_hash():
    """IncrementalInverterController.__init__ must initialize _init_tuning_hash."""
    p = Path(__file__).resolve().parents[1] / "src" / "iot" / "inverter_temp_controller.py"
    content = p.read_text(encoding="utf-8")
    assert "self._init_tuning_hash: str = \"\"" in content


def test_old_module_constants_removed():
    """The 10 old module-level constants (PLUS_TIME_KP, etc.) must be gone
    from brooder_service.py — they're now cached from DB."""
    p = Path(__file__).resolve().parents[1] / "src" / "iot" / "brooder_service.py"
    content = p.read_text(encoding="utf-8")
    for token in (
        "PLUS_TIME_KP =", "PLUS_TIME_KI =", "PLUS_TIME_KD =",
        "PLUS_TIME_DEADBAND_C =", "PLUS_TIME_MAX_DELTA_PER_CYCLE =",
        "PLUS_TIME_MIN_OUTPUT_PCT =", "PLUS_TIME_MAX_OUTPUT_PCT =",
        "PLUS_TIME_T_BAND_C =", "PLUS_TIME_T_OVER_C =",
        "PLUS_TIME_RAMP_RATE_C_PER_MIN =",
    ):
        assert token not in content, (
            f"obsolete module constant still present: {token}"
        )


# ─── Routes ─────────────────────────────────────────────────────────────
def test_routes_brooder_registers_tuning_endpoints():
    """brooder.py router must register both GET and POST /plus-time/tuning."""
    p = Path(__file__).resolve().parents[1] / "src" / "server" / "routes" / "brooder.py"
    content = p.read_text(encoding="utf-8")
    assert '@router.get("/plus-time/tuning")' in content
    assert '@router.post("/plus-time/tuning")' in content


def test_routes_brooder_documents_tuning_in_route_index():
    """Route index comment block must list /plus-time/tuning."""
    p = Path(__file__).resolve().parents[1] / "src" / "server" / "routes" / "brooder.py"
    content = p.read_text(encoding="utf-8")
    assert "/plus-time/tuning" in content


def test_plus_time_tuning_request_pydantic_model():
    """PlusTimeTuningRequest must declare Field(ge=..., le=...) on all 10 fields."""
    p = Path(__file__).resolve().parents[1] / "src" / "server" / "routes" / "brooder.py"
    content = p.read_text(encoding="utf-8")
    assert "class PlusTimeTuningRequest" in content
    start = content.index("class PlusTimeTuningRequest")
    body = content[start:start + 2000]
    for field in (
        "kp", "ki", "kd", "deadband_c", "max_delta_per_cycle",
        "min_output_pct", "max_output_pct", "t_band_c", "t_over_c",
        "ramp_rate_c_per_min",
    ):
        assert f"{field}:" in body, f"PlusTimeTuningRequest missing field {field!r}"
        assert f"ge=" in body, f"PlusTimeTuningRequest fields must use Field(ge=...)"
    # Bounds must mirror server-side constants
    # kp: 0..100, ki: 0..5, kd: 0..100, etc.
    for needle in ("ge=0.0, le=100.0", "ge=0.0, le=5.0", "ge=0.0, le=10.0"):
        assert needle in body, f"PlusTimeTuningRequest bounds missing {needle!r}"


def test_routes_brooder_calls_update_plus_time_tuning():
    """POST route must call update_plus_time_tuning() with the updated_by user."""
    p = Path(__file__).resolve().parents[1] / "src" / "server" / "routes" / "brooder.py"
    content = p.read_text(encoding="utf-8")
    assert "update_plus_time_tuning" in content
    assert "updated_by=" in content


# ─── Frontend: API client ───────────────────────────────────────────────
def test_api_js_has_tuning_client_methods():
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "api.js"
    content = p.read_text(encoding="utf-8")
    assert "plusTimeTuning()" in content
    assert "plusTimeTuningUpdate(updates)" in content
    # Endpoint paths
    assert "'/api/brooder/plus-time/tuning'" in content


# ─── Frontend: brooder-detail page ──────────────────────────────────────
def test_brooder_detail_has_tuning_state():
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    # Reactive state
    assert "const plusTimeTuning = reactive({})" in content
    assert "const plusTimeTuningBusy = ref(false)" in content
    assert "const plusTimeTuningSavedAt = ref(null)" in content
    assert "const plusTimeTuningNote = ref('')" in content
    # Field catalog with all 10 keys
    assert "PLUS_TIME_FIELDS" in content
    for k in (
        "kp", "ki", "kd", "deadband_c", "max_delta_per_cycle",
        "min_output_pct", "max_output_pct", "t_band_c", "t_over_c",
        "ramp_rate_c_per_min",
    ):
        assert f"'{k}'" in content or f'"{k}"' in content


def test_brooder_detail_has_tuning_handlers():
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    assert "async function loadPlusTimeTuning()" in content
    assert "async function savePlusTimeTuning()" in content


def test_brooder_detail_setup_returns_tuning_handlers():
    """setup() return object must expose the tuning state + handlers."""
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    for token in (
        "PLUS_TIME_FIELDS,",
        "plusTimeTuning, plusTimeTuningBusy,",
        "plusTimeTuningSavedAt, plusTimeTuningNote,",
        "savePlusTimeTuning,",
    ):
        assert token in content, (
            f"setup() return must include {token!r}"
        )


def test_brooder_detail_calls_load_tuning_in_fetch_all():
    """loadPlusTimeTuning() must be reachable from the page so the tuning
    inputs mount with current server-side values (S5: lazy via
    onAdvTuningToggle when the <details> opens, not per-mount)."""
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    assert "loadPlusTimeTuning()" in content


def test_brooder_detail_template_has_tuning_card():
    """S5 (2026-12-07): the standalone PLUS TIME Tuning *card* became a
    lazy <details> ("Tham số nâng cao") inside the consolidated controller
    card — weight inputs, Save button and saved-at indicator must still be
    there. There is no separate "Áp dụng ngay" button: the server
    hot-reloads tuning on every compute."""
    p = Path(__file__).resolve().parents[1] / "static" / "js" / "pages" / "brooder-detail.js"
    content = p.read_text(encoding="utf-8")
    # Section title (now lowercase, inside <details>) + lazy-fetch hook
    assert "PLUS TIME tuning" in content
    assert '@toggle="onAdvTuningToggle"' in content
    # Loop over fields
    assert 'v-for="f in PLUS_TIME_FIELDS"' in content
    # Number input bound to plusTimeTuning[f.key]
    assert 'v-model.number="plusTimeTuning[f.key]"' in content
    # Save button
    assert "@click=\"savePlusTimeTuning\"" in content
    assert "Lưu" in content
    assert "applyPlusTimeTuningNow" not in content


# ─── Startup hook ───────────────────────────────────────────────────────
def test_main_py_loads_tuning_at_startup():
    """main.py startup_event must call load_plus_time_tuning_from_db()
    after the DB pool is ready, before the brooder controller starts."""
    p = Path(__file__).resolve().parents[1] / "src" / "server" / "main.py"
    content = p.read_text(encoding="utf-8")
    assert "load_plus_time_tuning_from_db" in content
    # Must come before brooder_controller.start()
    load_idx = content.index("load_plus_time_tuning_from_db")
    brooder_idx = content.index("await brooder_controller.start()")
    assert load_idx < brooder_idx, (
        "tuning load must precede brooder controller start so first "
        "compute_power_plus_time call sees cached values"
    )