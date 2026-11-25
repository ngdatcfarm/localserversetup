"""Dimmer dispatch — turns the schedule into PWM commands.

The server is the sole authority for what brightness a barn should be
running right now. The ESP32 "brain" is a dumb actuator: it writes a duty
cycle and reports back what it wrote. That split is the same one the
brooder uses, and it is the reason this lives on the server at all —
the schedule table has no other reader, so without this loop
`dimmer_schedules` is a thing the UI renders and nothing obeys.

Shape is a module-level `async def` loop rather than a class with
start/stop, matching `ambient_loop` in main.py: it owns no state that
outlives a tick except the last-sent cache, which is derived, not
authoritative.

Three things this module is deliberate about:

1. **Farm-local time, not UTC.** `dimmer_schedules` stores minutes from
   midnight as they read on the barn's wall clock. `automation_service`
   runs croniter over UTC and is unusable here. Getting this wrong is a
   7-hour offset that turns "lights on at 06:00" into "lights on at
   23:00" with no error anywhere — so `now_hcm()` is used directly, the
   same helper `routes/dimmer.py` uses to render the same schedule.

2. **Publish on change, and periodically even when nothing changed.**
   The firmware watches for a command and drops to its 90% failsafe
   after `CMD_TIMEOUT_MS` of silence. Silence from the server is not
   an outage — a schedule that holds 45% for six hours produces no
   commands at all for six hours, and change-only publishing would let
   the device walk itself into failsafe two minutes into the block.
   So the two decisions are separated: the value being the same decides
   whether a **history row** is written, and time since the last publish
   decides whether a **publish** happens at all. Resend every
   `RESEND_INTERVAL_S`; the firmware times out at 120 s, so 60 s leaves
   one full miss of tolerance.

   A ramp is the third case: the target genuinely changes on nearly every
   tick, so "changed" stops being a meaningful filter for what to record.
   Publishing every tick is right — that is how the curve reaches the
   device — but recording every tick would turn the audit table into a
   15-second log. So a ramp publishes every tick and records once per
   `RAMP_HISTORY_STEP_PCT` of travel.

3. **A history row is only written if the publish was accepted.**
   `mqtt_client.publish` returns False when the broker is unreachable.
   Recording a command that never left the server would assert the
   device was told something it was not.
"""
import asyncio
import logging
import time
from datetime import datetime

from src.iot import dimmer_schedule
from src.iot.mqtt_client import mqtt_client
from src.services.database.db import db
from src.utils.timezone import now_hcm

logger = logging.getLogger(__name__)

#: How often the schedule is re-evaluated. Was set to 15 s purely for
#: responsiveness at a block boundary; with ramps it also sets how finely
#: the curve is traced — the steepest ramp anyone can draw is 100% in
#: 2 minutes, i.e. 0.5%/s, which at 15 s moves 7 points per tick. That is
#: smooth to the eye and invisible in a minute. Also the resolution of the
#: resend below, so it must stay well under RESEND_INTERVAL_S.
DIMMER_TICK_S = 15

#: How long a percentage may go unpublished before the same command is
#: sent again. Must stay below `CMD_TIMEOUT_MS` (120000 ms) in
#: esp32_lux_dimmer.ino — the firmware does not distinguish "the server
#: wants 45% and has nothing new to say" from "the server is gone", and
#: treats both the same way: 90% failsafe. 60 s against a 120 s timeout
#: tolerates one lost command before the device acts on it.
RESEND_INTERVAL_S = 60

#: Brightness the FIRMWARE falls back to when it stops hearing from the
#: server. Not used here — the server never sends it. It is named here
#: only so the two constants sit next to each other when one of them
#: has to change; FAILSAFE_PCT in esp32_lux_dimmer.ino must match, and
#: nothing but a comment keeps them in sync across the process boundary.
FAILSAFE_PCT = 90

#: Smallest change, in percentage points, that earns a
#: `dimmer_power_history` row while a ramp is running.
#:
#: A ramp publishes every tick — that is the whole point, the device has to
#: be told where the curve is NOW. Writing an audit row for each of those
#: publishes is a different question, and at DIMMER_TICK_S = 15 a 45-minute
#: ramp would produce 180 rows; six ramps a night is ~1000. That is not an
#: audit trail, it is a heartbeat log, and it buries the block
#: transitions the table exists to record under a minute of its own
#: arithmetic. 5 points is the step the operator actually chose when they
#: drew the ramp, so it is the step worth keeping: ~20 rows per ramp, and
#: the ribbon still has the ramp's shape in it.
RAMP_HISTORY_STEP_PCT = 5

#: device_code -> last percentage successfully published.
#: In RAM only. A restart re-publishes the current target, which is
#: correct: the server cannot know what the device is doing right now.
_last_sent: dict[str, int] = {}

#: device_code -> last percentage written to dimmer_power_history.
#: Separate from `_last_sent` on purpose. That one answers "what did the
#: device last get told" and moves on every tick of a ramp; this one
#: answers "where on the curve did the record-keeping last stand" and has
#: to lag it by RAMP_HISTORY_STEP_PCT. Merging them would make the
#: change-only write below unconditional for ramps, which is precisely
#: the flood this constant exists to prevent.
_last_history_pct: dict[str, int] = {}

#: device_code -> monotonic timestamp of the last ACCEPTED publish.
#: Deliberately separate from `_last_sent`: that one answers "what does
#: the device believe", this one answers "how long has it been quiet".
#: Merging them is the bug that makes a flat six-hour schedule block walk
#: the device into its failsafe.
_last_sent_at: dict[str, float] = {}

#: Monotonic seq per device, so a device can tie its acknowledgement back
#: to one specific command. Never reused, never reset.
_seq_by_device: dict[str, int] = {}


def _now_local() -> datetime:
    """Barn-local wall clock, seconds resolution.

    Deliberately NOT UTC. The schedule is authored as wall-clock times,
    and a UTC reading here is a silent 7-hour error.

    Seconds matter because blocks interpolate. A minute-truncated "now"
    makes a ramp step in 4 visible jumps per minute instead of tracking
    the curve the operator drew.
    """
    return now_hcm()


def should_write_history(in_ramp: bool, target: int, last_hist: int | None) -> bool:
    """Does this publish earn a `dimmer_power_history` row?

    Split out of `dispatch_once` because this is the one decision in the
    module with a number attached to it, and a number you cannot test is
    a number that quietly regresses. The rule:

      - not a ramp → yes, whenever the value changed. For a hold it
        happens at most twice a day, so recording all of it is free.
      - ramp, nothing recorded yet → yes. The first sample is the
        anchor; without it the ramp has no start to measure from.
      - ramp, moved >= RAMP_HISTORY_STEP_PCT since the last row → yes.
      - otherwise → no.

    `last_hist` is None when no ramp row exists yet, which is also the
    state right after a restart. Writing the anchor then is deliberate:
    a server that restarted mid-ramp must not stay silent until it has
    climbed RAMP_HISTORY_STEP_PCT past a row that never existed.
    """
    if not in_ramp:
        return True
    if last_hist is None:
        return True
    return abs(target - last_hist) >= RAMP_HISTORY_STEP_PCT


def forget_device(device_code: str) -> None:
    """Drop cached dispatch state for a device.

    Called when a brain is detached from its zone, so re-attaching it
    later republishes immediately instead of assuming the device is
    already sitting at the cached percentage.
    """
    _last_sent.pop(device_code, None)
    _last_sent_at.pop(device_code, None)
    _last_history_pct.pop(device_code, None)


async def _load_targets() -> list[dict]:
    """Every active brain with the percentage its zone should be at.

    Blocks are fetched whole per zone and reduced in Python by
    `dimmer_schedule.current_block()` — the same function
    `routes/dimmer.py` uses to fill in the card. The previous version
    picked the covering block with a SQL LATERAL join and its own copy of
    the predicate; two implementations of one rule is how the card and
    the lamp end up showing different numbers with nobody able to say
    which is wrong.

    No `LIMIT 1` on the schedule rows either: the dispatcher needs the
    zone's whole list to resolve a ramp, and it is only the uniqueness of
    `current_block` that makes a second matching block impossible anyway.
    """
    now = _now_local()
    rows = await db.fetch(
        """SELECT dzd.device_code, dzd.mode, dev.mqtt_topic,
                  z.id AS zone_id, z.enabled, z.is_active,
                  b.id AS barn_id
             FROM dimmer_zone_devices dzd
             JOIN dimmer_zones z ON z.id = dzd.zone_id
             JOIN barns b ON b.id = z.barn_id
             LEFT JOIN devices dev ON dev.device_code = dzd.device_code
            WHERE dzd.is_active = TRUE AND z.is_active = TRUE"""
    )

    blocks_by_zone: dict[int, list[dict]] = {}
    for bl in await db.fetch(
        """SELECT zone_id, start_minute, end_minute, from_pct, brightness_pct
             FROM dimmer_schedules
            ORDER BY zone_id, start_minute"""
    ):
        blocks_by_zone.setdefault(bl["zone_id"], []).append(dict(bl))

    out = []
    for r in rows:
        # A brain attached to a zone but with no row in `devices` can
        # never receive a command, and one with a NULL mqtt_topic has
        # nowhere to publish to. Skipping silently would leave the card
        # claiming a brain is attached, so say it instead.
        if not r["mqtt_topic"]:
            logger.warning(
                "Dimmer dispatch: zone %s brain %s has no mqtt_topic — "
                "check the device row", r["zone_id"], r["device_code"],
            )
            continue

        block = dimmer_schedule.current_block(
            blocks_by_zone.get(r["zone_id"], []), now
        )
        # Three different "off", and they collapse to the same command on
        # purpose: a zone switched off by hand, a zone with no schedule,
        # and a zone whose schedule simply does not cover this second all
        # mean "0% right now". They stay distinguishable in the UI, which
        # is where the operator needs to tell them apart.
        if not r["enabled"]:
            pct, in_ramp = 0, False
        elif block is None:
            pct, in_ramp = 0, False
        else:
            pct = dimmer_schedule.pct_at(block, now)
            in_ramp = dimmer_schedule.is_ramp(block)

        out.append({
            "device_code": r["device_code"],
            "mqtt_topic": r["mqtt_topic"],
            "zone_id": r["zone_id"],
            "barn_id": r["barn_id"],
            "mode": r["mode"] or "open_loop",
            "pct": pct,
            "in_ramp": in_ramp,
        })
    return out


async def dispatch_once() -> int:
    """Run one dispatch pass. Returns the number of commands published.

    Exposed separately from the loop so it can be driven from a test or
    a maintenance script without starting a background task.
    """
    if not db.pool:
        return 0

    try:
        targets = await _load_targets()
    except Exception as e:
        logger.warning("Dimmer dispatch: target load failed: %s", e)
        return 0

    published = 0
    now = time.monotonic()
    for t in targets:
        code = t["device_code"]
        target = t["pct"]

        # Three independent questions, kept apart on purpose:
        #
        #   changed  → is this a transition worth an audit row?
        #   due      → has the device gone quiet long enough to need the
        #              same command repeated?
        #   notable   → has the ramp moved far enough to be worth a row?
        #
        # Collapsing the first two into one condition is what produced
        # the fatal bug: change-only publishing is correct for the DB and
        # wrong for the wire. A schedule holding one value for hours emits
        # nothing for hours, the firmware's CMD_TIMEOUT expires, and the
        # barn drops to 90% failsafe mid-block — with the history table
        # showing a calm, unchanging plan the whole time.
        #
        # The third exists because a ramp breaks the first two's
        # assumption. A ramp changes the target on essentially every tick
        # (5%/minute against a 15 s tick is ~1.25 points), so `changed`
        # is true ~100% of the time and the change-only write becomes a
        # 15-second log. `notable` gates those rows down to one per 5
        # points of travel.
        changed = _last_sent.get(code) != target
        due = (now - _last_sent_at.get(code, 0.0)) >= RESEND_INTERVAL_S
        if not changed and not due:
            continue

        # A resend reuses the seq it already used. A seq identifies a
        # command; minting a new one for a retransmission would make the
        # device's acknowledgement look like a fresh dispatch, and the
        # listener would close no open row and insert a self-report
        # instead — putting a history row back every 60 s, which is the
        # exact thing the change-only write above exists to prevent.
        seq = (
            _seq_by_device.get(code, 0) + 1 if changed
            else _seq_by_device.get(code, 1)
        )
        payload = {
            "action": "dim",
            "pct": target,
            "mode": t["mode"],
            "seq": seq,
        }
        ok = mqtt_client.publish(f"{t['mqtt_topic']}/cmd", payload)

        if not ok:
            # Do NOT record the attempt, and do not update either cache:
            # leaving them stale is what makes the next tick retry, which
            # is the entire reconnect story. There is no reconnect hook
            # to forget.
            logger.warning(
                "Dimmer dispatch: publish failed for %s (zone %s, %d%%) — "
                "will retry next tick", code, t["zone_id"], target,
            )
            continue

        _seq_by_device[code] = seq
        _last_sent[code] = target
        _last_sent_at[code] = now
        if not changed:
            # A resend of an unchanged value. Publishing it is what keeps
            # the device's watchdog fed; writing a row for it would turn
            # dimmer_power_history into a 60-second heartbeat log and
            # bury the transitions it exists to record.
            logger.debug(
                "Dimmer dispatch: resend seq %d (%d%%) to %s", seq, target, code,
            )
            published += 1
            continue

        # Publishing on every tick of a ramp is required — that is how the
        # curve reaches the device. Recording every one of those publishes
        # is not: a 45-minute fade at 15 s/tick is 180 rows, ~1000 a
        # night across six ramps, and the block transitions this table
        # exists to show would be invisible under them. A ramp row is
        # written once per RAMP_HISTORY_STEP_PCT of travel instead, so
        # the history still traces the shape the operator drew.
        #
        # Holds keep the original rule unchanged: any change of value is
        # recorded, however small, because for a hold it happens at most
        # a couple of times a day.
        if t["in_ramp"]:
            last_hist = _last_history_pct.get(code)
            if not should_write_history(True, target, last_hist):
                published += 1
                continue
            source = "ramp"
        else:
            source = "schedule"

        try:
            await db.execute(
                """INSERT INTO dimmer_power_history
                       (zone_id, device_code, channel, planned_pct,
                        mode, source, seq, created_at)
                   VALUES ($1, $2, 0, $3, $4, $5, $6, now())""",
                t["zone_id"], code, target, t["mode"], source, seq,
            )
            _last_history_pct[code] = target
        except Exception as e:
            # The command is already on the wire; failing to log it is not
            # a reason to re-send. But it IS worth shouting about — a
            # CHECK or type error here is the migration-088 failure mode
            # where the audit trail quietly stops existing.
            logger.warning(
                "Dimmer dispatch: %s is running at %d%% (seq %d) but the "
                "history row could not be written: %s",
                code, target, seq, e,
            )

        published += 1

    return published


async def dimmer_loop() -> None:
    """Background dispatch loop. Started from main.py at startup."""
    logger.info(
        "Dimmer dispatch started (tick %ds, resend %ds, firmware failsafe %d%%)",
        DIMMER_TICK_S, RESEND_INTERVAL_S, FAILSAFE_PCT,
    )
    while True:
        try:
            await asyncio.sleep(DIMMER_TICK_S)
            await dispatch_once()
        except asyncio.CancelledError:
            logger.info("Dimmer dispatch loop stopped")
            raise
        except Exception as e:
            # Never let one bad tick kill the loop. A dead dispatch loop
            # means barns sit at whatever brightness they were last left
            # at, which is invisible until somebody walks in and notices.
            logger.warning("Dimmer dispatch cycle failed: %s", e)