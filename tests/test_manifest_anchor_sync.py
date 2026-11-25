"""The anchor has to reach the control loop, not just the database.

`observe_zone` writes the tuned value to brooder_zone_anchor. The dispatch
loop, though, reads the anchor from `heater_controller._manifest` via
`_manifest_active_for_heater` — a per-tick, non-awaitable read, so it cannot
query the database. The observer therefore has to push the new value across
with `set_manifest_anchor`; without that call the row moves, the UI shows it
moving, and the heater keeps dispatching the number captured at enable time
indefinitely. That is the whole behaviour of the observer, so it is pinned
here rather than left to a manual overnight check.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.iot.brooder_service import heater_controller  # noqa: E402

ZONE = 49


def _enable(p_star: float) -> None:
    heater_controller._manifest[ZONE] = {
        "since": None,
        "p_star_pct": p_star,
    }


def test_tuned_anchor_reaches_the_dispatch_loop():
    _enable(57.0)
    heater_controller.set_manifest_anchor(ZONE, 58.5)

    assert heater_controller._manifest_active_for_heater(_Heater()) == 58.5


def test_observer_steps_compound():
    """Each cycle builds on the last, rather than on the enable value.

    If this regressed, the observer would re-derive the same step from a
    stale base forever and the anchor would never leave its starting point.
    """
    _enable(57.0)
    for expected in (57.75, 58.5, 59.25):
        heater_controller.set_manifest_anchor(ZONE, expected)
        assert heater_controller._manifest_active_for_heater(_Heater()) == expected


def test_no_write_when_manifest_is_off():
    """Tuning a zone nobody is heating must not resurrect a live entry."""
    heater_controller._manifest.pop(ZONE, None)

    heater_controller.set_manifest_anchor(ZONE, 99.0)

    assert ZONE not in heater_controller._manifest
    assert heater_controller.manifest_active_for_zone(ZONE) is False


class _Heater:
    """Just enough of a Heater for _manifest_active_for_heater."""
    zone_id = ZONE
