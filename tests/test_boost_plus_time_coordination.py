"""Tests for Boost + PLUS TIME coordination (Max-arbitration + bumpless transfer).

The dispatch chain now uses arithmetic max() when both Boost and PLUS TIME
are active. PLUS TIME PID state is synced to dispatched level each tick.
When Boost ends, PID errors are reset for clean handoff.

Coverage:
  1. Boost + PLUS TIME → dispatch = max(boost_pct, plus_time_pid_out)
  2. PLUS TIME PID state synced after Boost+PLUS TIME dispatch
  3. Boost always coordinates with PLUS TIME (no boost-only arm)
  4. Boost + no PLUS TIME PID → no error
  5. Boost end + PLUS TIME active → _reset_errors called
  6. Boost end + PLUS TIME NOT active → no reset needed
  7. IncrementalInverterController.sync_state_to_dispatched helper
  8. Standby + PLUS TIME unchanged (priority, no Max-arbitration)
"""

from pathlib import Path
import sys

# Make src/ importable
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.iot.inverter_temp_controller import IncrementalInverterController


# ─── Source-level tests (read dispatch logic from brooder_service.py) ────

def _read_brooder_service():
    p = ROOT / "src" / "iot" / "brooder_service.py"
    return p.read_text(encoding="utf-8")


def _dispatch_block():
    content = _read_brooder_service()
    start = content.index("# Dispatch — priority chain with Boost+PLUS TIME")
    end = content.index("h._was_plus_time = is_plus_time", start)
    return content[start:end]


def _top_boost_block():
    """The full `if boost_pct is not None:` branch up to the next top-level elif.

    Stops at `elif standby_pct is not None:` (16-space indent) — does NOT
    include the inner `else:` (24-space) inside the boost branch.
    """
    block = _dispatch_block()
    boost_idx = block.index("if boost_pct is not None:")
    top_elif = block.index("elif standby_pct is not None:", boost_idx)
    return block[boost_idx:top_elif]


def _controller_helpers():
    """The `_compute_controller` / `_sync_controller` closures.

    2026-10-01 (MANIFEST) factored the per-tick controller dispatch into two
    closures so the boost / standby / free-running branches all advance the
    SAME owning controller instead of each hard-coding PLUS TIME. The guards
    these tests care about moved into the closures, so they are asserted
    there — reading them back through the branch text is not possible any
    more, and dropping the assertion would silently un-guard them.
    """
    block = _dispatch_block()
    start = block.index("def _compute_controller(t: float)")
    end = block.index("if boost_pct is not None:", start)
    return block[start:end]


def test_1_max_arbitration_when_both_active():
    """Boost + controller → dispatch = max(boost_pct, ctrl_out).

    S3 note: THERMAL may honestly return None (no model AND no prior
    power) — boost then stands alone — but the max() arbitration itself
    must stay for MANIFEST/PLUS TIME outputs."""
    boost_block = _top_boost_block()
    assert "max(boost_pct, ctrl_out)" in boost_block, (
        "Expected max() arbitration in boost branch"
    )


def test_2_plus_time_pid_state_synced_after_dispatch():
    """PLUS TIME PID state synced after Boost+PLUS TIME dispatch.

    The boost branch must sync the owning controller to the value it actually
    dispatched — not to `boost_pct` — or the boost exit snaps. Both halves are
    asserted: the call in the branch, and that the sync targets the dispatched
    argument.
    """
    boost_block = _top_boost_block()
    assert "_sync_controller(out_pct, temp)" in boost_block, (
        "PLUS TIME PID state must be synced to dispatched level after max()"
    )
    helpers = _controller_helpers()
    assert "sync_state_to_dispatched(dispatched, t)" in helpers, (
        "_sync_controller must forward the dispatched value to the controller"
    )
    assert "h.plus_time_pid.sync_state_to_dispatched(dispatched, t)" in helpers, (
        "the PLUS TIME leg of _sync_controller must still exist"
    )


def test_3_boost_always_coordinating_with_plus_time():
    """Boost + PLUS TIME is now the only boost path.

    Before 2026-09-30 there was a "boost only" arm that skipped the PLUS TIME
    PID entirely (boost active, PLUS TIME toggled off) and defensively synced
    a latent controller. PLUS TIME is now always on, so that arm no longer
    exists: every boost tick also advances the owning controller and syncs it
    to the dispatched level.
    """
    boost_block = _top_boost_block()
    assert "_compute_controller(temp)" in boost_block, (
        "boost must always advance the owning controller — there is no boost-only arm"
    )
    assert "_sync_controller(boost_pct, temp)" not in boost_block, (
        "the latent-sync path is dead now that PLUS TIME cannot be toggled off"
    )


def test_4_boost_only_no_plus_time_pid_no_error():
    """Boost only + no PLUS TIME PID → dispatch still works.

    When h.plus_time_pid is None, dispatch must NOT crash. The sync calls
    must be guarded by None-checks.
    """
    helpers = _controller_helpers()
    assert helpers.count("is not None:") >= 2, (
        "PLUS TIME and MANIFEST PID accesses must be guarded with None-check"
    )
    assert "elif h.plus_time_pid is not None:" in helpers, (
        "the PLUS TIME leg of _sync_controller must be a None-guarded branch"
    )


def test_5_boost_end_with_plus_time_resets_errors():
    """Boost end + PLUS TIME active → _reset_errors called.

    When was_boosting and now no boost, AND plus_time is still active,
    call _reset_errors on the PLUS TIME PID so it starts with a clean slate.
    """
    content = _read_brooder_service()
    # Find the boost_just_ended block before the dispatch
    marker = "boost_just_ended = ("
    idx = content.index(marker)
    window = content[idx:idx + 800]
    assert "h.plus_time_pid._reset_errors(temp)" in window, (
        "Boost-end transition must call _reset_errors on PLUS TIME PID"
    )


def test_6_boost_end_without_plus_time_no_reset():
    """Boost end + PLUS TIME NOT active → no _reset_errors needed.

    The transition block should be guarded with `is_plus_time` check so
    we don't reset a non-existent PLUS TIME PID's errors.
    """
    content = _read_brooder_service()
    marker = "boost_just_ended = ("
    idx = content.index(marker)
    window = content[idx:idx + 800]
    # The condition must check is_plus_time
    assert "and is_plus_time" in window, (
        "boost_just_ended reset must be guarded by is_plus_time"
    )


def test_7_sync_state_to_dispatched_helper():
    """IncrementalInverterController.sync_state_to_dispatched snaps state.

    Helper sets _current_output = dispatched_pct and _sp_internal = current_temp.
    _last_error is NOT touched (only _reset_errors zeros error history).
    """
    ctrl = IncrementalInverterController(setpoint=33.5)
    # Bootstrap manually to a known state
    ctrl._current_output = 50.0
    ctrl._sp_internal = 25.0
    ctrl._last_error = 10.0
    ctrl._prev_error = 8.0
    ctrl._last_temp = 24.0

    ctrl.sync_state_to_dispatched(dispatched_pct=85.0, current_temp=27.5)

    assert ctrl._current_output == 85.0, (
        f"_current_output should be 85.0, got {ctrl._current_output}"
    )
    assert ctrl._sp_internal == 27.5, (
        f"_sp_internal should be 27.5, got {ctrl._sp_internal}"
    )
    # _last_error should be unchanged (helper does NOT zero errors)
    assert ctrl._last_error == 10.0, (
        f"_last_error must be unchanged (10.0), got {ctrl._last_error}"
    )
    # _prev_error should be unchanged
    assert ctrl._prev_error == 8.0, (
        f"_prev_error must be unchanged (8.0), got {ctrl._prev_error}"
    )


def test_7b_sync_state_helper_handles_none_current_output():
    """sync_state_to_dispatched should set _current_output even when None.

    Before any compute, _current_output can be None (bootstrap state).
    After sync, it should hold the dispatched_pct (no longer None).
    """
    ctrl = IncrementalInverterController(setpoint=33.5)
    assert ctrl._current_output is None

    ctrl.sync_state_to_dispatched(dispatched_pct=75.0, current_temp=29.0)
    assert ctrl._current_output == 75.0
    assert ctrl._sp_internal == 29.0


def test_7c_sync_state_helper_coerces_types():
    """sync_state_to_dispatched coerces inputs via float().

    Accepts int values without TypeError (used in dispatch with raw
    boost_pct which may be int).
    """
    ctrl = IncrementalInverterController(setpoint=33.5)
    ctrl.sync_state_to_dispatched(dispatched_pct=100, current_temp=30)
    assert ctrl._current_output == 100.0
    assert isinstance(ctrl._current_output, float)
    assert ctrl._sp_internal == 30.0
    assert isinstance(ctrl._sp_internal, float)


def test_8_standby_plus_time_no_max_arbitration():
    """Standby + PLUS TIME → priority chain unchanged (no Max).

    Per operator decision (2026-09-30), Standby does NOT coordinate with
    PLUS TIME via max-arbitration. Standby still wins outright.
    """
    block = _dispatch_block()
    # Standby branch starts after the boost branch ends
    boost_idx = block.index("if boost_pct is not None:")
    top_elif = block.index("elif standby_pct is not None:", boost_idx)
    standby_idx = top_elif  # standby branch starts where boost ends
    # Standby branch ends at the default else (PLUS TIME branch)
    standby_end = block.index("else:", standby_idx)
    standby_block = block[standby_idx:standby_end]

    # Standby must NOT use max()
    assert "max(" not in standby_block, (
        "Standby branch must NOT use max() arbitration"
    )
    # Standby must sync the owning controller to the standby level so the
    # exit is bumpless — it just isn't *arbitrated*, it overrides.
    assert "_sync_controller(standby_pct, temp)" in standby_block
    # Standby must still advance the owning controller state each tick
    assert "_compute_controller(temp)" in standby_block, (
        "Standby branch must still advance the owning controller state"
    )


# ─── Integration test: max() arithmetic with realistic values ──────────

def test_max_arbitration_arithmetic():
    """Verify max() yields the correct dispatched value for several scenarios.

    Boost typically 95-100% during cold-start. PLUS TIME ramps slowly
    from a low base. We test:
      - Boost=100, PLUS_TIME=10 → dispatch=100 (Boost wins)
      - Boost=50,  PLUS_TIME=80 → dispatch=80 (PLUS TIME wins)
      - Boost=80,  PLUS_TIME=80 → dispatch=80 (tie)
      - Boost=0,   PLUS_TIME=60 → dispatch=60 (PLUS TIME wins; rare in practice)
    """
    scenarios = [
        (100, 10, 100),
        (50, 80, 80),
        (80, 80, 80),
        (0, 60, 60),
    ]
    for boost, plus_time, expected in scenarios:
        assert max(boost, plus_time) == expected


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))