"""Dimmer schedule evaluation — the single answer to "what % is it now?".

Pure. No DB, no I/O, no clock of its own: the caller passes the local
datetime in. That is deliberate and it is the point of this module.

Before it existed, two places decided which block was current and what it
was worth: `dimmer_service._load_targets()` did it in SQL with a
`start_minute <= $1 AND end_minute > $1` lateral join, and
`routes/dimmer.list_barns()` did it again in Python with the same
predicate written out by hand. Two copies of one rule is the setup for the
card and the lamp disagreeing by a minute with no way to tell which one
is the bug — the exact shape of the brooder incident where the tooltip
claimed "28 phút trước" because two numbers were standing in for each
other. Both now call `current_block()`. There is no second implementation
left to drift.

A block has two ends, not one number: `from_pct` where it starts and
`brightness_pct` where it ends. A hold is just the case from == to, so
there is no separate "ramp" concept with its own code path.

Interpolation is by SECONDS, not minutes. That is not a precision detail,
it is a correctness one: comparing minutes-from-midnight as integers makes
every block exactly one minute long the instant you interpolate with it,
and a 45-minute ramp collapses into a single step. Seconds keep the ramp
the shape the operator drew.

Minutes are still the STORAGE unit — the schedule is authored on a wall
clock in whole minutes, which is what makes it readable and what makes
`end_minute = 1440` expressible as "lights off at midnight". Seconds are
only the resolution of the arithmetic between two stored minutes.
"""
from __future__ import annotations

from datetime import datetime

#: Blocks per zone per day. Was 8, which is what made "fade up over 45
#: minutes" impossible to express without hand-splitting one ramp into
#: eleven one-minute steps and immediately hitting the ceiling. 32 is
#: well past what the ribbon can usefully draw and far past what anyone
#: types by hand, so it is a guard against a runaway client rather than a
#: design limit.
MAX_BLOCKS = 32

#: Shortest ramp the dispatcher can actually render. It publishes every
#: `DIMMER_TICK_S` (15 s), so a ramp shorter than a couple of minutes
#: has fewer than ~8 samples across it and steps through its milestones
#: without ever landing on them. Rejecting it up front is better than
#: accepting a smooth-looking schedule that dispatches as a jump.
MIN_RAMP_MINUTES = 2

#: Smallest useful difference between from and to, in percentage points.
#: 1-2 points is invisible on an LED driver and below what the 15 s tick
#: can resolve; treating it as a ramp would produce history rows for
#: nothing. Smaller than this counts as a hold.
RAMP_EPSILON_PCT = 2


def _local_midnight(now_local: datetime) -> datetime:
    """Midnight of `now_local`'s own day, in its own timezone.

    Taken from the datetime rather than computed from `now()`, because the
    caller may pass any tz-aware farm-local time and a UTC midnight would
    put the whole day 7 hours out — the same class of silent error the
    dimmer module docstring in `dimmer_service.py` warns about.
    """
    return now_local.replace(hour=0, minute=0, second=0, microsecond=0)


def is_ramp(block: dict) -> bool:
    """True when the block interpolates rather than holds.

    Uses an epsilon rather than plain inequality: `from != to` would
    classify a 1-point difference as a ramp, and the dispatcher would
    then treat it as one — 60 seconds of history rows for a change no eye
    can see and no driver can resolve.

    A missing `from_pct` means `from == to`, never `from == 0`. Defaulting
    it to zero here would read every pre-ramp block as a fade-up from
    black, which is both a wrong command and the single most disruptive
    thing this function could do to an existing schedule.
    """
    return abs(
        int(block["brightness_pct"]) - int(block.get("from_pct", block["brightness_pct"]))
    ) >= RAMP_EPSILON_PCT


def pct_at(block: dict, now_local: datetime) -> int:
    """Brightness inside `block` at `now_local`, linearly interpolated.

    The block spans `[start_minute, end_minute)`: exactly at start it is
    `from_pct`, and the last second before end it has not yet reached
    `brightness_pct`. Half-open is what `current_block` selects on, so a
    ramp reaches its destination at the instant the NEXT block takes over
    rather than one dispatch tick late.

    Rounds rather than truncates. A 45-minute 0→100 ramp at 5 points a
    minute lands on clean values under either rule, but truncation makes
    every intermediate step read low and the asymmetry gets worse the
    slower the ramp — a 90-minute fade would sit a full point under for
    the whole thing. Clamped at the ends so a hand-edited block that
    somehow reads outside 0..100 cannot produce a nonsense command.
    """
    to_pct = int(block["brightness_pct"])
    from_pct = int(block.get("from_pct", to_pct))
    if not is_ramp(block):
        return max(0, min(100, to_pct))

    span_s = (int(block["end_minute"]) - int(block["start_minute"])) * 60
    if span_s <= 0:
        # Unreachable through the API — `validate_blocks` rejects
        # end <= start — but a block read straight out of a hand-edited
        # table could get here, and dividing by it would raise inside the
        # dispatch loop.
        return max(0, min(100, to_pct))

    elapsed_s = (now_local - _local_midnight(now_local)).total_seconds()
    # Seconds since THIS block began. Subtracting the block's start is
    # what makes frac a fraction of the block rather than a fraction of
    # the day: adding it instead would ask "how far past the block's
    # start is now" and answer "hours", saturating every ramp to 100%
    # the instant it starts.
    elapsed_s -= int(block["start_minute"]) * 60
    frac = max(0.0, min(1.0, elapsed_s / span_s))
    return max(0, min(100, round(from_pct + (to_pct - from_pct) * frac)))


def current_block(blocks: list[dict], now_local: datetime) -> dict | None:
    """The block covering `now_local`, or None if the schedule is dark.

    Compares in SECONDS for the reason in the module docstring: a
    minute-granularity comparison collapses a 45-minute ramp to a single
    step and makes the card jump from 0 to 100.

    Does not break on the first match even though the schema forbids
    overlap. A zone's blocks are what the dispatcher needs in full —
    knowing what the ramp starts from when the neighbouring blocks do not
    continue it — and silently returning the first of two illegal blocks
    would hide a constraint violation this function has no business
    trusting.
    """
    now_s = now_local.hour * 3600 + now_local.minute * 60 + now_local.second
    for b in blocks:
        start_s = int(b["start_minute"]) * 60
        end_s = int(b["end_minute"]) * 60
        if start_s <= now_s < end_s:
            return b
    return None


def validate_blocks(blocks: list[dict]) -> list[str]:
    """Human-readable problems with `blocks`. Empty list means valid.

    Returns a LIST, not the first error: the operator editing a dozen
    rows at once should see everything that is wrong, not fix them one
    reload at a time.

    Shared by PUT /schedule, applying a preset, and saving a preset. That
    sharing is the reason a preset can never carry a shape the schedule
    endpoint would reject — the alternative is a second validator that
    disagrees, and a preset that only fails once it is already on a live
    barn.
    """
    errors: list[str] = []

    if len(blocks) > MAX_BLOCKS:
        errors.append(
            f"Tối đa {MAX_BLOCKS} khối mỗi ngày (đang có {len(blocks)})"
        )

    for b in blocks:
        if not isinstance(b, dict):
            errors.append(f"Khối không hợp lệ: {b!r}")
            continue

        start = b.get("start_minute")
        end = b.get("end_minute")
        label = f"{_hhmm(start)}–{_hhmm(end)}"

        if not isinstance(start, int) or not isinstance(end, int):
            errors.append(f"Khối {label}: giờ phải là số phút")
            continue
        if not 0 <= start <= 1439:
            errors.append(f"Khối {label}: giờ bắt đầu không hợp lệ")
        if end == 0:
            # Checked before the range test, because 0 fails `end >= 1` and
            # would otherwise produce two errors for one mistake — the
            # generic "not valid" plus the midnight hint. The hint is the
            # one worth reading.
            errors.append(_wrap_error(start, end, label))
            continue
        if not 1 <= end <= 1440:
            errors.append(f"Khối {label}: giờ kết thúc không hợp lệ")
        if end <= start:
            errors.append(_wrap_error(start, end, label))
            continue

        from_pct = b.get("from_pct", b.get("brightness_pct"))
        to_pct = b.get("brightness_pct")
        for name, v in (("đầu", from_pct), ("đích", to_pct)):
            if not isinstance(v, int) or not 0 <= v <= 100:
                errors.append(f"Khối {label}: độ sáng {name} phải từ 0 đến 100%")

        if (isinstance(from_pct, int) and isinstance(to_pct, int)
                and is_ramp(b) and (end - start) < MIN_RAMP_MINUTES):
            errors.append(
                f"Khối {label}: khối chuyển dần {from_pct}%→{to_pct}% phải dài "
                f"ít nhất {MIN_RAMP_MINUTES} phút (bộ phát báo mỗi 15 giây, "
                f"ngắn hơn sẽ nhảy mất các mốc)"
            )

    # Overlap is checked last so a row with impossible times is reported
    # for that rather than also being accused of colliding.
    ordered = sorted(
        (b for b in blocks if isinstance(b, dict)),
        key=lambda b: b.get("start_minute", 0),
    )
    for prev, cur in zip(ordered, ordered[1:]):
        if (isinstance(cur.get("start_minute"), int)
                and isinstance(prev.get("end_minute"), int)
                and cur["start_minute"] < prev["end_minute"]):
            errors.append(
                f"Khối {_hhmm(cur['start_minute'])}–{_hhmm(cur['end_minute'])} "
                f"chồng lấn khối {_hhmm(prev['start_minute'])}–{_hhmm(prev['end_minute'])}"
            )

    return errors


def _wrap_error(start: int, end: int, label: str) -> str:
    """Explain a block that cannot be stored, and say what to type instead.

    `start_minute` and `end_minute` share one axis running 0..1440, so a
    block that crosses midnight — "23:59 to 01:00" — has end < start and
    there is no row that expresses it. Splitting is the fix, and saying so
    is the difference between an operator guessing and an operator being
    told. The schema will not grow a wrapping block: the EXCLUDE
    constraint uses int4range(start, end), which cannot represent an
    interval that wraps, and an overlap check that silently ignored the
    wrap is exactly the kind of thing that lets two blocks claim 00:30.

    The two cases need different advice:

      - end == 0 means "ends at the start of the day". For a block that
        starts later, that is almost always a mistyped midnight; the
        editor renders midnight as 00:00 because <input type="time"> has
        no 24:00.
      - end < start is a genuine crossing, and both halves are wanted.
    """
    if end == 0:
        return (
            f"Khối {label}: giờ kết thúc 00:00 nghĩa là hết ngày — "
            f"muốn tắt đèn lúc nửa đêm hãy nhập 24:00"
        )
    return (
        f"Khối {label} đi qua nửa đêm, mà lịch tính theo một trục "
        f"00:00–24:00 nên không lưu được khối quá đêm. "
        f"Hãy tách thành 2 khối: {_hhmm(start)}–24:00 và 00:00–{_hhmm(end)}"
    )


def _hhmm(minute) -> str:
    """Minutes-from-midnight as HH:MM, for error text."""
    if not isinstance(minute, int):
        return "?"
    m = minute % 1440
    return f"{m // 60:02d}:{m % 60:02d}"