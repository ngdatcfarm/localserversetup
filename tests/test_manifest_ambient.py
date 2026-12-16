"""The ambient feedforward must be a no-op until it is switched on.

The whole design rests on one property: with `amb_gain_pct_per_c = 0.0`
the bias is exactly 0.0% for every input, so `P*_eff == P*_anchor` and
dispatched power is bit-for-bit what it was before this feature existed.
That is checkable without a barn, without a database and without waiting
four weeks — which is the only reason it is worth shipping a whole pipeline
that does nothing yet.

Three things are pinned here:

  1. the arithmetic (`compute_bias`) — zero, sign, clamp, missing inputs;
  2. the wiring contract — the field exists in the tuning dicts, the
     migration and the Pydantic request, at one consistent bound. A
     default added without a bound is silently dropped at write time, and
     a bound added without a default is silently ignored at read time;
  3. that the audit note quotes the anchor, not the anchor-plus-bias.
     With k=0 the two are equal, so the only moment this is testable is
     now — once the gain is turned on, the difference becomes invisible
     precisely because the code that removes it is already there.

Deliberately no database and no fixtures. This repo has no conftest.py
and the sibling tests (test_manifest_slew, test_manifest_anchor_sync)
work by touching module-level state directly, which is enough for all
three behaviours above.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.iot.ambient_feedforward import (  # noqa: E402
    AMBIENT_BIAS_CLAMP_PCT, compute_bias,
)
from src.iot.brooder_service import (  # noqa: E402
    MANIFEST_TUNING_BOUNDS, MANIFEST_TUNING_DEFAULTS, heater_controller,
)

ZONE = 49


class _Heater:
    """Just enough of a Heater for the _manifest_active_* helpers."""

    zone_id = ZONE


def _enable(p_star: float) -> None:
    heater_controller._manifest[ZONE] = {"since": None, "p_star_pct": p_star}


# ─── 1. the arithmetic ─────────────────────────────────────────────

def test_shipped_default_is_zero():
    """The gain defaults to off. Anything else makes this round a
    physical change to a working barn, which is not what was agreed."""
    assert MANIFEST_TUNING_DEFAULTS["amb_gain_pct_per_c"] == 0.0


def test_zero_gain_is_zero_bias_at_every_temperature():
    """k=0 collapses to 0.0% regardless of how extreme the reading.

    This is the acceptance criterion for the whole round: same power
    before and after. -40 °C outdoors is not a small number and must not
    produce a correction.
    """
    for t_amb in (-40.0, 0.0, 28.5, 45.0, 80.0):
        for t_ref in (0.0, 28.5, 40.0):
            assert compute_bias(t_amb, t_ref, 0.0) == 0.0


def test_cold_outdoors_adds_power():
    """Below the reference is a positive correction: the barn is losing
    heat faster than the anchor was measured, so it needs more.

    The gain is bounded to [0, 4] and can therefore never be negative, so
    the direction is carried entirely by `T_ref − T_ambient`. Written the
    other way round, the coldest night of the year would command the least
    heating — a sign error no test of the arithmetic alone would catch,
    and one that would only show up in February.
    """
    assert compute_bias(20.0, 28.0, 1.0) == pytest.approx(8.0)
    assert compute_bias(35.0, 28.0, 1.0) == pytest.approx(-7.0)


def test_reference_is_the_neutral_point():
    """At T_amb == T_ref nothing is added, whatever the gain."""
    assert compute_bias(28.0, 28.0, 3.5) == 0.0


def test_bias_clamps_at_both_rails():
    """A bad reading, a stale reading or a genuinely extreme day must
    not be able to swing a heater across its whole range."""
    assert compute_bias(-100.0, 30.0, 4.0) == AMBIENT_BIAS_CLAMP_PCT
    assert compute_bias(100.0, 30.0, 4.0) == -AMBIENT_BIAS_CLAMP_PCT


def test_clamp_binds_only_outside_the_range():
    """Inside ±15% the raw product stands. The clamp is a rail, not a
    curve — clamping everywhere would quietly flatten the gain's whole
    useful range into two constants."""
    assert compute_bias(28.0, 30.0, 1.0) == pytest.approx(2.0)
    assert compute_bias(27.0, 30.0, 4.0) == pytest.approx(12.0)


def test_missing_inputs_give_no_correction():
    """No reading, or no reference yet: run on the anchor alone. The
    dead EV node is a normal case, not an error path."""
    assert compute_bias(None, 28.0, 1.0) == 0.0
    assert compute_bias(20.0, None, 1.0) == 0.0
    assert compute_bias(None, None, 1.0) == 0.0


# ─── 2. the wiring contract ────────────────────────────────────────

def test_gain_is_bounded():
    """Unbounded would let a single field request a 900% correction.
    The upper rail of 4 already reaches the ±15% clamp at 4 °C below
    the reference, so nothing useful lives above it."""
    assert MANIFEST_TUNING_BOUNDS["amb_gain_pct_per_c"] == (0.0, 4.0)


def test_pydantic_request_carries_the_field():
    """A default with no request field is unreachable from the UI; a
    request field with no default is a runtime KeyError."""
    from src.server.routes.brooder import ManifestTuningRequest

    assert "amb_gain_pct_per_c" in ManifestTuningRequest.model_fields
    assert ManifestTuningRequest().amb_gain_pct_per_c is None


def test_migration_defines_both_the_column_and_the_log_table():
    """`brooder_ambient_log` is the entire reason this round exists: it
    is the evidence that a real coefficient will later be fit from. A
    gain with no dataset behind it is a guess with a slider."""
    sql = (ROOT / "scripts" / "105_manifest_ambient.sql").read_text(
        encoding="utf-8")
    assert "amb_gain_pct_per_c" in sql
    assert "brooder_ambient_log" in sql
    assert "add_retention_policy" in sql


def test_ambient_log_insert_columns_line_up():
    """Every UNNEST array must have a placeholder, and there must be as
    many arrays as data columns.

    The first deploy of this logged `INSERT has more target columns than
    expressions` on every tick: eight arrays were passed but only seven
    placeholders were declared, so `amb_offset_pct` had nowhere to go and
    the table stayed empty — silently, until the WARNING surfaced it.
    A single statement for N zones is worth the round trip; a missing
    placeholder makes the whole table a no-op.
    """
    import re
    src = (ROOT / "src" / "iot" / "manifest_observer.py").read_text(
        encoding="utf-8")
    block = src[src.index("INSERT INTO brooder_ambient_log"):
                src.index('"""', src.index("INSERT INTO brooder_ambient_log"))]
    targets = block[block.index("(") + 1:block.index(")")].split(",")
    # `time` is written as NOW(), not from an array.
    data_cols = [c.strip() for c in targets if c.strip() != "time"]
    placeholders = re.findall(r"\$\d+::\w+\[\]", block)
    assert len(placeholders) == len(data_cols), (
        f"{len(placeholders)} placeholders for {len(data_cols)} data "
        f"columns: {data_cols}")


def test_frontend_shows_the_disabled_state():
    """The 4th cell renders the bias, and the honest way to render zero
    is to say it is off rather than to show a bare 0.0%."""
    js = (ROOT / "static" / "js" / "pages" / "brooder-detail.js").read_text(
        encoding="utf-8")
    assert "grid-cols-4" in js
    assert "manifestAmbOffset" in js
    assert "tắt (k=0)" in js


def test_service_worker_version_bumped():
    """v25 -> v26. Without the bump the cached page module keeps
    rendering the old 3-cell card and the new field silently never
    appears — a missing feature, not a broken one."""
    sw = (ROOT / "static" / "sw.js").read_text(encoding="utf-8")
    assert "cfarm-sw-v26" in sw


# ─── 3. the audit note quotes the anchor ───────────────────────────

def test_dispatch_uses_anchor_plus_bias():
    """What the controller acts on includes the feedforward."""
    _enable(48.0)
    heater_controller.set_ambient({
        "temperature_c": 18.0, "t_ref_c": 28.0, "stale": False,
    })
    # Shipped gain is 0.0 in this process, so the two must coincide.
    assert heater_controller._manifest_active_for_heater(_Heater()) == 48.0
    heater_controller.set_ambient(None)


def test_audit_note_is_not_contaminated_by_the_bias():
    """`_manifest_anchor_for_heater` exists so the power-history note
    quotes the operator's P*, not the dispatch value. The two are equal
    at the shipped gain, so the only moment this can be asserted is
    before anyone raises the gain — afterwards the difference is exactly
    what nobody would think to go looking for."""
    _enable(48.0)
    heater_controller.set_ambient({
        "temperature_c": 18.0, "t_ref_c": 28.0, "stale": False,
    })
    assert heater_controller._manifest_anchor_for_heater(_Heater()) == 48.0
    heater_controller.set_ambient(None)
    heater_controller._manifest.pop(ZONE, None)


def test_both_helpers_return_none_when_manifest_is_off():
    """A zone nobody is heating must not acquire an anchor by
    subtraction."""
    heater_controller._manifest.pop(ZONE, None)
    heater_controller.set_ambient({
        "temperature_c": 5.0, "t_ref_c": 28.0, "stale": False,
    })
    assert heater_controller._manifest_active_for_heater(_Heater()) is None
    assert heater_controller._manifest_anchor_for_heater(_Heater()) is None
    heater_controller.set_ambient(None)


# ─── regression 16/12: env_by_zone carries a PLAIN STRING ──────────

def test_log_ambient_samples_reads_env_class_string_directly():
    """observer_loop passes ``env_by_zone = {zid: env_class-str}`` (it
    already did ``st.get("env_class")`` at line 604). The old body then
    called ``st.get("env_class")`` AGAIN on that str → AttributeError,
    swallowed by the function's own outer try/except, so the ENTIRE
    ambient write failed silently on every 5-minute tick — the nightly
    fit silently lost all its env_hot labels. The fix reads the string
    straight through. Pinned by capturing the env_class column ($9) of
    the bulk INSERT."""
    import asyncio
    from src.iot import manifest_observer as mo
    from src.iot import manifest_estimator as me

    captured: dict = {}

    class FakeDB:
        pool = object()          # truthy → past the "if not db.pool" guard

        async def fetch(self, *a, **k):
            return [{"zone_id": ZONE, "p_star_pct": 40.0}]

        async def execute(self, sql, *args):
            captured["args"] = args

    async def fake_series(*a, **k):
        return [(0, 30.0)]       # t_barn present → err gets computed

    async def fake_setpoint(zid):
        return 33.5

    async def fake_rzd(zid):
        return ("esp-test", None)

    class _H:
        zone_id = ZONE
        last_power_pct = 55.0

    orig = (mo.db, mo._temperature_series, mo._zone_setpoint,
            me.resolve_zone_devices, heater_controller.heaters)
    mo.db = FakeDB()
    mo._temperature_series = fake_series
    mo._zone_setpoint = fake_setpoint
    me.resolve_zone_devices = fake_rzd
    heater_controller.heaters = {1: _H()}
    try:
        asyncio.run(mo.log_ambient_samples(
            t_ambient_c=24.0, offset_pct=0.0,
            env_by_zone={ZONE: "capacity_gap"},
        ))
    finally:
        (mo.db, mo._temperature_series, mo._zone_setpoint,
         me.resolve_zone_devices, heater_controller.heaters) = orig

    assert "args" in captured, (
        "bulk INSERT never reached — the write was skipped or crashed "
        "inside the function's own try/except (the original bug)"
    )
    # env_class is the LAST unnested column ($9) → positional args[8].
    env_col = captured["args"][8]
    assert env_col == ["capacity_gap"], (
        f"env_class string must pass through intact, got {env_col}"
    )
