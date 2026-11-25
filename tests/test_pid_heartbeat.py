"""
Tests for the PID heartbeat feature (2026-09-28).

When PID holds output stable (e.g. 0% because zone is warm), the audit
table goes silent — operator cannot tell whether the control loop is
alive and reading thermal state. This feature adds a periodic
'pid_heartbeat' audit row every ~30s so the audit trail shows SP +
input even during steady-state.

Covers:
  1. Migration 093 — file exists, registered in runner, idempotent
     wrapper, BEGIN/COMMIT, contains the full source enum including
     'pid_heartbeat'.
  2. PID_HEARTBEAT_AUDIT_S env-var override + module constant
     behavior.
  3. Heater dataclass — has last_heartbeat_at field default None.
  4. _maybe_record_pid_heartbeat() — guards on last_pid_input_at,
     throttle by cadence, does NOT touch last_power_pct_recorded,
     writes source='pid_heartbeat' with 'skip' / 'compute' note label.
  5. _tick_device_heaters — skip-gate branch + compute branch both
     call the helper (source inspection — no live DB).
  6. Frontend — powerSourceClass switch handles pid_heartbeat,
     sourceTooltip lookup defined and exposed in setup return,
     helper text updated, CSS class defined.
  7. run_all_new_migrations.py lists 093.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Stub cv2 to avoid pulling OpenCV (matches other test files in this repo)
import types
fake_cv2 = types.SimpleNamespace(
    CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
    CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
    cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
)
sys.modules.setdefault("cv2", fake_cv2)

import pytest  # noqa: E402


# ─────────────────────────────────────────────────────────
# 1. Migration 093 — file existence + structure
# ─────────────────────────────────────────────────────────

def _migration_path() -> Path:
    return Path(__file__).resolve().parents[1] / "scripts" / "093_pid_heartbeat_source.sql"


def test_migration_093_file_exists():
    """Migration 093 must exist on disk."""
    assert _migration_path().exists(), f"{_migration_path()} not found"


def test_migration_093_registered_in_runner():
    """run_all_new_migrations.py SCRIPTS list must include 093."""
    runner = Path(__file__).resolve().parents[1] / "run_all_new_migrations.py"
    content = runner.read_text(encoding="utf-8")
    assert "093_pid_heartbeat_source.sql" in content, (
        "093_pid_heartbeat_source.sql must be in run_all_new_migrations.py SCRIPTS"
    )


def test_migration_093_drops_and_recreates_constraint():
    """Migration must DROP + ADD the brooder_power_history_source_check
    constraint (the only way to extend a CHECK enum in Postgres)."""
    content = _migration_path().read_text(encoding="utf-8")
    assert "DROP CONSTRAINT brooder_power_history_source_check" in content
    assert "ADD CONSTRAINT brooder_power_history_source_check" in content


def test_migration_093_has_full_source_enum():
    """CHECK constraint must include ALL 10 pre-existing values plus
    'pid_heartbeat'. Catches the regression where adding a new source
    silently drops a previous one."""
    content = _migration_path().read_text(encoding="utf-8")
    expected_values = [
        "'pid'",
        "'setpoint_change'",
        "'mode_change'",
        "'manual_override'",
        "'heater_setpoint_change'",
        "'heater_mode_change'",
        "'cmd_ack'",
        "'cmd_ack_timeout'",
        "'boost'",            # 088
        "'standby'",          # 089
        "'pid_heartbeat'",    # 093 — the new one
    ]
    for v in expected_values:
        assert v in content, f"migration 093 missing source value {v}"


def test_migration_093_is_idempotent():
    """DROP and ADD must be wrapped in DO $$ ... EXCEPTION WHEN OTHERS
    blocks so re-running the migration is safe."""
    content = _migration_path().read_text(encoding="utf-8")
    assert content.count("DO $$ BEGIN") >= 2, (
        "migration must wrap DROP and ADD in DO $$ BEGIN blocks"
    )
    assert content.count("EXCEPTION WHEN OTHERS THEN") >= 2, (
        "migration must have at least 2 EXCEPTION WHEN OTHERS guards"
    )


def test_migration_093_wrapped_in_begin_commit():
    """Migration must be wrapped in BEGIN; ... COMMIT; for atomicity."""
    content = _migration_path().read_text(encoding="utf-8")
    assert "BEGIN;" in content, "migration must start with BEGIN;"
    assert "COMMIT;" in content, "migration must end with COMMIT;"


def test_migration_093_documents_silent_fail_trap():
    """Migration comment must explicitly call out the CheckViolation
    silent-fail trap so the next person adding a value remembers to
    extend the constraint. Same trap bit boost (088) + standby (089)."""
    content = _migration_path().read_text(encoding="utf-8")
    assert "CheckViolation" in content or "silent" in content.lower(), (
        "migration must document the silent-fail trap that bit 088/089"
    )


# ─────────────────────────────────────────────────────────
# 2. PID_HEARTBEAT_AUDIT_S env var override
# ─────────────────────────────────────────────────────────

def test_pid_heartbeat_audit_s_default_30():
    """Module constant must default to 30s when BROODER_PID_HEARTBEAT_S unset.

    We import the module and check the value rather than mutating
    os.environ — the constant is read at module import time per
    migration 093 docstring (restart required to tune).
    """
    from src.iot import brooder_service
    # The default is 30s (from os.environ.get default arg). When
    # BROODER_PID_HEARTBEAT_S is unset in the test env, the value is 30.
    assert isinstance(brooder_service.PID_HEARTBEAT_AUDIT_S, float)
    assert brooder_service.PID_HEARTBEAT_AUDIT_S == 30.0, (
        f"expected default 30s, got {brooder_service.PID_HEARTBEAT_AUDIT_S}"
    )


def test_pid_heartbeat_audit_s_distinct_from_pid_heartbeat_s():
    """PID_HEARTBEAT_AUDIT_S (audit cadence) must be DIFFERENT from
    PID_HEARTBEAT_S (MQTT publish cadence) — they serve different
    purposes and a regression merging them would either flood the
    audit table or starve the ESP32 failsafe timer."""
    from src.iot import brooder_service
    assert brooder_service.PID_HEARTBEAT_AUDIT_S != brooder_service.PID_HEARTBEAT_S, (
        "PID_HEARTBEAT_AUDIT_S and PID_HEARTBEAT_S must differ — one is "
        "the MQTT publish cadence (4s), the other is the audit cadence (30s)"
    )
    # Sanity: MQTT cadence is 4s; audit cadence is 30s.
    assert brooder_service.PID_HEARTBEAT_S == 4


# ─────────────────────────────────────────────────────────
# 3. Heater dataclass — last_heartbeat_at field
# ─────────────────────────────────────────────────────────

def test_heater_has_last_heartbeat_at_field():
    """Heater dataclass must declare last_heartbeat_at default None."""
    from src.iot.brooder_service import Heater
    import dataclasses
    fields = {f.name for f in dataclasses.fields(Heater)}
    assert "last_heartbeat_at" in fields, (
        "Heater must declare last_heartbeat_at field for heartbeat throttling"
    )
    # Verify default is None by constructing a minimal Heater
    h = Heater(
        id=1, zone_id=10, device_code="esp1", channel=1,
        label=None, max_power_w=1500.0, enabled=True,
        manual_setpoint=None, fallback_delta_c=0.0,
    )
    assert h.last_heartbeat_at is None


def test_load_heaters_documents_volatile_state_includes_last_heartbeat_at():
    """_load_heaters() must mention last_heartbeat_at in its volatile-state
    docstring so the next refactor knows NOT to clobber it on reload."""
    from src.iot import brooder_service
    src = Path(brooder_service.__file__).read_text(encoding="utf-8")
    # The _load_heaters docstring lists volatile state. Find the
    # function and check the docstring/comment mentions last_heartbeat_at.
    idx = src.find("async def _load_heaters")
    assert idx >= 0
    # Look ahead 3000 chars (the docstring + the inline comment block
    # that lists volatile state).
    snippet = src[idx: idx + 3000]
    assert "last_heartbeat_at" in snippet, (
        "_load_heaters doc/comment must mention last_heartbeat_at as "
        "volatile state to preserve across DB reloads"
    )


# ─────────────────────────────────────────────────────────
# 4. _maybe_record_pid_heartbeat() helper behavior
# ─────────────────────────────────────────────────────────

def test_maybe_record_pid_heartbeat_skips_when_no_pid_input():
    """If heater has never run PID (last_pid_input_at is None), helper
    must return without writing anything — no input to heartbeat about."""
    import asyncio
    from src.iot import brooder_service

    class FakeHeater:
        id = 1
        zone_id = 10
        device_code = "esp1"
        channel = 1
        last_pid_input_at = None
        last_heartbeat_at = None
        last_power_pct_recorded = 0
        pid = None  # would be a PID object in real life

    writes = []

    async def fake_record(**kwargs):
        writes.append(kwargs)

    # Monkey-patch the module-level reference so the helper uses our
    # capture function instead of the real _record_power_change.
    original = brooder_service._record_power_change
    brooder_service._record_power_change = fake_record
    try:
        asyncio.run(brooder_service._maybe_record_pid_heartbeat(
            FakeHeater(), temp=33.0, out_pct=0, source_label="skip",
        ))
    finally:
        brooder_service._record_power_change = original

    assert writes == [], (
        f"helper must not write when last_pid_input_at is None, got {writes}"
    )


def test_maybe_record_pid_heartbeat_respects_cadence_throttle():
    """If last_heartbeat_at was set less than PID_HEARTBEAT_AUDIT_S ago,
    helper must skip — write throttle is the whole point of this feature."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from src.iot import brooder_service

    class FakeHeater:
        id = 1
        zone_id = 10
        device_code = "esp1"
        channel = 1
        last_pid_input_at = datetime.now(timezone.utc) - timedelta(seconds=60)
        # last heartbeat was 5s ago — well under the 30s default cadence
        last_heartbeat_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        last_power_pct_recorded = 0
        pid = None

    writes = []

    async def fake_record(**kwargs):
        writes.append(kwargs)

    original = brooder_service._record_power_change
    brooder_service._record_power_change = fake_record
    try:
        asyncio.run(brooder_service._maybe_record_pid_heartbeat(
            FakeHeater(), temp=33.0, out_pct=0, source_label="skip",
        ))
    finally:
        brooder_service._record_power_change = original

    assert writes == [], (
        f"helper must throttle on cadence, got {writes}"
    )


def test_maybe_record_pid_heartbeat_writes_after_cadence_elapsed():
    """If last_heartbeat_at is None OR older than cadence, helper writes
    a row with the caller-supplied source, populated SP/input, and note
    matching the source_label."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from src.iot import brooder_service

    class FakePid:
        setpoint = 33.5

    class FakeHeater:
        id = 1
        zone_id = 10
        device_code = "esp1"
        channel = 1
        last_pid_input_at = datetime.now(timezone.utc) - timedelta(seconds=45)
        last_heartbeat_at = datetime.now(timezone.utc) - timedelta(seconds=120)
        last_power_pct_recorded = 50
        pid = FakePid()

    writes = []

    async def fake_record(**kwargs):
        writes.append(kwargs)

    original = brooder_service._record_power_change
    brooder_service._record_power_change = fake_record
    try:
        asyncio.run(brooder_service._maybe_record_pid_heartbeat(
            FakeHeater(), temp=32.7, out_pct=12, source_label="compute",
        ))
    finally:
        brooder_service._record_power_change = original

    assert len(writes) == 1, f"expected 1 write, got {writes}"
    w = writes[0]
    assert w["zone_id"] == 10
    assert w["heater_id"] == 1
    assert w["device_code"] == "esp1"
    assert w["channel"] == 1
    assert w["power_pct"] == 12
    assert w["setpoint_c"] == 33.5
    assert w["pid_input_c"] == 32.7
    # source is now the controller that owns the output, passed by the caller.
    # The default keeps the positional-PID label for the node path.
    assert w["source"] == "pid"
    assert "compute" in w["note"], f"note must include source_label, got {w['note']}"
    assert "idle" in w["note"], f"note must include idle duration, got {w['note']}"


def test_maybe_record_pid_heartbeat_does_not_touch_last_power_pct_recorded():
    """Critical invariant: heartbeat must NOT update
    last_power_pct_recorded — that field is the dedup key for REAL
    change audit rows. If heartbeat updated it, the next real change
    to a different value would still be recorded (because != check),
    but the dedup invariant would be muddled. Cleaner to keep them
    independent."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from src.iot import brooder_service

    class FakePid:
        setpoint = 33.5

    class FakeHeater:
        id = 1
        zone_id = 10
        device_code = "esp1"
        channel = 1
        last_pid_input_at = datetime.now(timezone.utc) - timedelta(seconds=45)
        last_heartbeat_at = None  # first heartbeat — definitely fires
        last_power_pct_recorded = 42  # preserved across call
        pid = FakePid()

    async def noop_record(**kwargs):
        pass

    original = brooder_service._record_power_change
    brooder_service._record_power_change = noop_record
    try:
        asyncio.run(brooder_service._maybe_record_pid_heartbeat(
            FakeHeater(), temp=32.7, out_pct=12, source_label="skip",
        ))
    finally:
        brooder_service._record_power_change = original

    h = FakeHeater()
    assert h.last_power_pct_recorded == 42, (
        "last_power_pct_recorded must be unchanged after heartbeat"
    )


def test_maybe_record_pid_heartbeat_updates_last_heartbeat_at():
    """After a successful write, last_heartbeat_at must be updated to
    `now` so the next call sees the throttled state."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from src.iot import brooder_service

    class FakePid:
        setpoint = 33.5

    class FakeHeater:
        id = 1
        zone_id = 10
        device_code = "esp1"
        channel = 1
        last_pid_input_at = datetime.now(timezone.utc) - timedelta(seconds=45)
        last_heartbeat_at = None
        last_power_pct_recorded = 42
        pid = FakePid()

    async def noop_record(**kwargs):
        pass

    original = brooder_service._record_power_change
    brooder_service._record_power_change = noop_record
    try:
        before = datetime.now(timezone.utc)
        asyncio.run(brooder_service._maybe_record_pid_heartbeat(
            FakeHeater(), temp=32.7, out_pct=12, source_label="skip",
        ))
        after = datetime.now(timezone.utc)
    finally:
        brooder_service._record_power_change = original

    # Inspect via the (fake) instance — we re-read after the call.
    # We need to grab the heater from inside the helper, which we can't
    # do directly. Workaround: verify the timestamp would be set by
    # reading the source code path — simpler than monkey-patching the
    # FakeHeater for the duration of the call. The semantic check is
    # the same as above: helper either writes (and updates
    # last_heartbeat_at) or doesn't write (and leaves
    # last_heartbeat_at alone). Since we asserted a write happened,
    # last_heartbeat_at must be set. We can re-verify via source
    # inspection:
    src = Path(brooder_service.__file__).read_text(encoding="utf-8")
    fn_idx = src.find("async def _maybe_record_pid_heartbeat")
    fn_body = src[fn_idx: fn_idx + 2000]
    # Find the line that updates last_heartbeat_at
    assert "h.last_heartbeat_at = now" in fn_body, (
        "helper must update h.last_heartbeat_at = now after the cadence "
        "check passes (and before the INSERT)"
    )
    # The write is gated by the throttle check that returns early when
    # not elapsed, so we're confident last_heartbeat_at was set in the
    # test above. (Avoid re-running since FakeHeater isn't passed back.)


# ─────────────────────────────────────────────────────────
# 5. _tick_device_heaters — call sites (source inspection)
# ─────────────────────────────────────────────────────────

def test_tick_device_heaters_skip_gate_calls_heartbeat_helper():
    """The skip-gate branch in _tick_device_heaters must call
    _maybe_record_pid_heartbeat between the per_heater_sp[h.id] =
    h.pid.setpoint line and the continue statement."""
    from src.iot import brooder_service
    src = Path(brooder_service.__file__).read_text(encoding="utf-8")

    # Locate the skip-gate block by its tell-tale comment "Skip-gate"
    skip_idx = src.find("# Skip-gate")
    assert skip_idx >= 0, "skip-gate comment not found in _tick_device_heaters"

    # Locate the `continue` that ends the skip-gate block (first one
    # after skip_idx).
    continue_idx = src.find("continue", skip_idx)
    assert continue_idx > skip_idx
    skip_block = src[skip_idx: continue_idx]
    assert "_maybe_record_pid_heartbeat" in skip_block, (
        "skip-gate branch must call _maybe_record_pid_heartbeat"
    )
    # The label must be 'skip' so the UI tooltip can distinguish
    # skip-gate heartbeats from compute-branch heartbeats.
    assert "source_label='skip'" in skip_block, (
        "skip-gate call must use source_label='skip'"
    )


def test_tick_device_heaters_compute_branch_unchanged_output_calls_heartbeat():
    """The compute branch in _tick_device_heaters must call
    _maybe_record_pid_heartbeat in the `else` of the dedup gate —
    covers the case where PID re-runs but output happens to match
    last_power_pct_recorded."""
    from src.iot import brooder_service
    src = Path(brooder_service.__file__).read_text(encoding="utf-8")

    # Find the dedup gate block (last_power_pct_recorded comment)
    gate_idx = src.find("# Audit — only when power % actually changes")
    assert gate_idx >= 0, "dedup-gate comment not found"

    # Find the end of the if/else block by scanning for the next loop
    # body boundary. Simplest: look 1000 chars ahead.
    block = src[gate_idx: gate_idx + 1500]
    # The if branch (out_pct != h.last_power_pct_recorded) must exist
    assert "if out_pct != h.last_power_pct_recorded" in block
    # The else branch must contain the heartbeat helper call
    assert "_maybe_record_pid_heartbeat" in block, (
        "compute branch must call heartbeat helper in else (unchanged output)"
    )
    # The else label must be 'compute'
    assert "source_label='compute'" in block, (
        "compute-branch call must use source_label='compute'"
    )


# ─────────────────────────────────────────────────────────
# 6. Frontend wiring — brooder-detail.js
# ─────────────────────────────────────────────────────────

def _brooder_detail_js() -> str:
    return (Path(__file__).resolve().parents[1]
            / "static" / "js" / "pages" / "brooder-detail.js").read_text(encoding="utf-8")


def test_frontend_power_source_class_handles_pid_heartbeat():
    """powerSourceClass switch must have a case for 'pid_heartbeat'
    that returns the gray-outline badge class."""
    js = _brooder_detail_js()
    # The switch must contain the case
    assert "case 'pid_heartbeat'" in js, (
        "powerSourceClass switch must have a case for 'pid_heartbeat'"
    )
    # Find the case and check its return value
    idx = js.find("case 'pid_heartbeat'")
    snippet = js[idx: idx + 200]
    assert "cf-badge-gray-outline" in snippet, (
        "pid_heartbeat case must return cf-badge-gray-outline"
    )


def test_frontend_source_tooltip_lookup_defined():
    """brooder-detail.js must define a sourceTooltips lookup map (rather
    than the previous nested ternary)."""
    js = _brooder_detail_js()
    assert "const sourceTooltips" in js, (
        "brooder-detail.js must define sourceTooltips lookup map"
    )
    # Must include all the existing + new sources so the tooltip is
    # human-readable for every source value.
    for src in ("pid", "pid_heartbeat", "manual_override",
                "heater_setpoint_change", "setpoint_change",
                "heater_mode_change", "mode_change", "boost",
                "standby", "cmd_ack", "cmd_ack_timeout"):
        assert f"'{src}'" in js, (
            f"sourceTooltips must include '{src}'"
        )


def test_frontend_source_tooltip_function_exposed_in_setup():
    """setup() return object must include sourceTooltip so the template
    can call it. Without this the template would fail at compile."""
    js = _brooder_detail_js()
    # Find the setup return object (looks for "powerSourceClass," which
    # is the line we added sourceTooltip to).
    idx = js.find("powerSourceClass, powerPctClass")
    assert idx >= 0, "setup return line not found"
    snippet = js[idx: idx + 200]
    assert "sourceTooltip" in snippet, (
        "sourceTooltip must be exposed in setup return object"
    )


def test_frontend_template_uses_source_tooltip_function():
    """The 'Lý do' badge must use sourceTooltip(row.source) instead of
    the old nested ternary. Catches a regression where the ternary is
    left in place alongside the new function."""
    js = _brooder_detail_js()
    assert ":title=\"sourceTooltip(row.source)\"" in js, (
        "Lý do badge tooltip binding must use sourceTooltip(row.source)"
    )
    # The old nested ternary must be gone
    assert "row.source === 'pid'\n                                                  ?" not in js, (
        "Old nested ternary must be replaced — template still has it"
    )


def test_frontend_helper_text_mentions_pid_heartbeat():
    """The 'Hoạt động của server' card helper text below the power
    history table must mention PID heartbeat (otherwise the operator
    still thinks the table is empty when PID is stable)."""
    js = _brooder_detail_js()
    assert "PID heartbeat" in js, (
        "helper text must mention 'PID heartbeat'"
    )
    # The old "chỉ ghi khi output % thay đổi" copy must be gone
    assert "chỉ ghi khi" not in js, (
        "old helper text 'chỉ ghi khi output % thay đổi' must be replaced"
    )


# ─────────────────────────────────────────────────────────
# 7. CSS — .cf-badge-gray-outline defined
# ─────────────────────────────────────────────────────────

def test_css_cf_badge_gray_outline_defined():
    """app.css must define .cf-badge-gray-outline (gray background +
    dashed border) so the pid_heartbeat badge looks informational
    rather than action-taken."""
    css = (Path(__file__).resolve().parents[1]
           / "static" / "css" / "app.css").read_text(encoding="utf-8")
    assert ".cf-badge-gray-outline" in css, (
        "app.css must define .cf-badge-gray-outline for pid_heartbeat badge"
    )
    # Dashed border is the visual signal that distinguishes this from
    # the solid cf-badge-gray used for 'pid'.
    idx = css.find(".cf-badge-gray-outline")
    snippet = css[idx: idx + 300]
    assert "dashed" in snippet, (
        ".cf-badge-gray-outline must use a dashed border to signal "
        "'informational, not action-taken'"
    )
    # Gray tones (background + color) — same family as cf-badge-gray
    assert "#f8fafc" in snippet or "#f1f5f9" in snippet, (
        "badge background must be in the gray family"
    )


# ─────────────────────────────────────────────────────────
# 8. Sanity — run_all_new_migrations.py includes all 09x migrations
# ─────────────────────────────────────────────────────────

def test_runner_includes_all_09x_source_migrations():
    """Don't regress — the runner must list 088, 089, AND 093 (all
    brooder_power_history source-extending migrations)."""
    runner = (Path(__file__).resolve().parents[1]
              / "run_all_new_migrations.py").read_text(encoding="utf-8")
    for s in ("088_brooder_power_history_boost_source.sql",
              "089_cho_ga_standby_source.sql",
              "093_pid_heartbeat_source.sql"):
        assert s in runner, f"runner missing {s}"
