# Spec: Single Heater Instance Per Heater ID (Fix B)

**Status:** Draft for review
**Date:** 2026-09-28
**Author:** drafted after live debug of Zone 50 "PID stuck" symptom on
  esp32-1168 (firmware v2.0.0 pure-actuator, heaters 64/65) where
  Manual Override (toàn zone) setpoint change took up to 60s to reach
  HeaterController's PID.

## 1. Problem Statement

CFarm has **two independent `Heater` dataclass instances per heater row**,
owned by two different controllers:

| Owner | Field | Created by | Reload cadence |
|-------|-------|-----------|---------------|
| `ZoneController` | `z.heaters[id]` | `_load_zones()` at `brooder_service.py:2404` | 60s (`_periodic_loop`) |
| `HeaterController` | `self.heaters[id]` | `_load_heaters()` at `brooder_service.py:3331` | 60s (`_periodic_loop`) |

These are **separate Python objects** with their own `pid`, `manual_setpoint`,
`fallback_delta_c`, `profile_cache`, `_zone_member_nodes`, etc.

`set_zone_setpoint()` (`brooder_service.py:3006–3091`) writes to
**only the ZoneController copy**:

```python
for h in z.heaters.values():               # ← ZoneController's copy
    await db.execute("UPDATE brooder_heaters SET manual_setpoint = $1 ...")
    if h.manual_setpoint != setpoint:
        h.manual_setpoint = setpoint       # ← stale on HeaterController
        h.update_pid_setpoint()            # ← stale on HeaterController
```

The HeaterController's `self.heaters[id]` only learns about the change when
`_load_heaters()` runs ~60s later and re-reads from DB. Until then, its
`pid.setpoint` keeps the OLD value and PID continues chasing it.

### Symptom observed live (Zone 50, 2026-09-28 02:32:27)

| Time | Event |
|------|-------|
| 02:32:27 | User clicks Manual Override → 33.0°C for zone 50 |
| 02:32:29–02:33:19 | PID rows still show `setpoint_c=36.0` (OLD setpoint) |
| 02:33:19 | Last PID using old 36.0 setpoint, `power_pct=70/68` |
| 02:33:19–02:44:35 | 11-minute gap with zero `source='pid'` rows (operator activated/cancelled standby; standby is in-memory only) |
| 02:44:35–02:45:25 | PID resumes: `power_pct` 63 → 58 → 53 → 5 → 0, `setpoint_c=33.0` ✓ |

The 52-second lag from operator click to "PID uses new setpoint" matches the
~60s `_load_heaters` cadence exactly.

### Symptom amplifies with operator pattern

When an operator:
1. Changes Manual Override → setpoint persists in DB.
2. Activates "chờ gà" standby to dampen the runaway heat — standby is
   `_standby[zone_id]` in-memory dict, so PID doesn't run for that zone
   (line 3554–3558 overrides output).
3. Cancels standby after 5–10 min.

During the standby window the PID is suppressed entirely. When standby
cancels, the **HeaterController's PID still has the stale setpoint** until
the next `_load_heaters` reloads and picks up the new value. With the
extra override at line 3367–3369 (see §3 below) it can pin the stale value
for an additional 60s.

Net effect: an operator-driven override cycle can leave the heater on a
**stale setpoint for 60–180s** before the PID actually responds.

## 2. Secondary bug — line 3367–3369 stale-cache override

```python
new_pid_setpoint = old.pid.setpoint if (old and old.pid) else None   # line 3330
# …creates new Heater with manual_setpoint=33.0 (fresh from DB)…
# `__post_init__` correctly sets self.pid.setpoint = current_setpoint() = 33.0
if (new_pid_setpoint is not None
        and abs(new_pid_setpoint - 0) > 0.01):                       # line 3367-3368
    self.heaters[hid].pid.setpoint = new_pid_setpoint               # line 3369
```

The comment claims this "avoids a one-shot bump on reload". In practice
it overrides the freshly-computed `pid.setpoint = manual_setpoint = 33.0`
with the **stale cached value** (`old.pid.setpoint = 36.0`). So even
after a `_load_heaters` reload the wrong setpoint sticks until the next
reload picks up a "matching" stale value or the operator manually changes
something.

This is a derivative of §1 — it only matters because there are two
instances and `_load_heaters` discards the old one. With single-instance
ownership, the reload can mutate in place and there's nothing to "preserve".

## 3. Goals & Non-Goals

### Goals
1. **Single source of truth for `Heater` instances.** `z.heaters[id]` and
   `heater_controller.heaters[id]` must be the SAME Python object.
2. **Manual Override propagates within 1 PID tick (≤5s)**, not 60–180s.
4. **No DB schema changes.** Pure in-memory architecture refactor.
5. **No firmware changes.**
6. **Preserve all existing semantics** — Tier-1 / Tier-2 fallback, deadband,
   slew clamp, skip-gate, keepalive, boost/standby mutual exclusion,
   profile_cache day/night flag, `_zone_member_nodes` Tier-2 input.
7. **Drop the stale-cache override at line 3367–3369.** With shared
   instances it's a category-error.
8. **Restart-safe.** If the server restarts mid-cycle, state in
   `last_power_pct`, `last_pid_input_lpf`, `power_publish_inhibited` etc.
   is rebuilt from DB or reset to defaults — same as today.

### Non-Goals
1. PID-super overlay (separate spec — parked until this lands).
2. Per-heater `setpoint_history` table (existing audit uses
   `brooder_setpoint_history` and `zone_setpoint_history`).
3. Persisting boost/standby across restarts (still in-memory only by design).
4. Changing the 60s reload cadence of `_load_zones` /
   `_load_heaters` (could revisit later, not part of this fix).
5. Concurrent operator write semantics — asyncpg + asyncio = single
   event loop, no race.

## 4. Design — HeaterController is the owner

### 4.1 Ownership

```
┌─────────────────────────────────────────────────────────────────────┐
│  HeaterController   (singleton, created at module load)             │
│    self.heaters: Dict[int, Heater]   ←─ single source of truth      │
│    self.heaters_by_device: Dict[str, List[Heater]]                  │
└─────────────────────────────────────────────────────────────────────┘
            │  shares references
            ▼
┌─────────────────────────────────────────────────────────────────────┐
│  ZoneController   (singleton)                                       │
│    self.zones[zid].heaters: Dict[int, Heater]                      │
│                              ↑ same Python object                  │
└─────────────────────────────────────────────────────────────────────┘
```

`z.heaters[id] is heater_controller.heaters[id]` must be `True`.

### 4.2 Startup sequence — `main.py`

Today:
```
brooder_controller.start()
zone_controller.start()      # creates z.heaters[id] (ZoneController-owned)
heater_controller.start()    # creates self.heaters[id] (HeaterController-owned)
```

New order — HeaterController starts first and creates the canonical
`Heater` instances; ZoneController then adopts them via reference:

```
brooder_controller.start()
heater_controller.start()    # creates canonical Heater instances
zone_controller.start()      # adopts HeaterController's Heater references
```

**Ordering rationale:**
- `heater_controller.start()` already calls `_refresh_member_nodes()`
  (line 3262) which reads `zone_controller.zones[zid].member_nodes` — so
  HeaterController must NOT start before ZoneController's zones are
  populated... BUT `_refresh_member_nodes` only needs the dict-shaped
  member_nodes, not Heater instances. We can have ZoneController load
  zones (without creating Heater instances) first, then HeaterController,
  then ZoneController adopt Heater references.

Two-phase startup for ZoneController:
```
zone_controller._load_zones()             # populate zones + member_nodes
heater_controller.start()                 # creates canonical Heaters
zone_controller._adopt_heater_refs()      # z.heaters[id] = heater_controller.heaters[id]
```

`_adopt_heater_refs()` is a new method on ZoneController (see §4.5).

### 4.3 HeaterController — `_load_heaters()` mutates in place

Currently `_load_heaters()` **creates new `Heater` objects and replaces
`self.heaters[hid]`**, then copies volatile state from old → new. This is
the source of §2.

New behavior — mutate in place:

```python
async def _load_heaters(self) -> None:
    rows = await db.fetch("SELECT … FROM brooder_heaters WHERE is_active=TRUE …")
    seen: set[int] = set()
    for r in rows:
        hid = r["id"]
        seen.add(hid)
        h = self.heaters.get(hid)
        if h is None:
            h = Heater(
                id=hid, zone_id=r["zone_id"], device_code=r["device_code"],
                channel=r["channel"], label=r["label"],
                max_power_w=float(r["max_power_w"] or 1500.0),
                enabled=r["enabled"], manual_setpoint=r["manual_setpoint"],
                fallback_delta_c=float(r["fallback_delta_c"] or 0.0),
            )
            # __post_init__ initializes self.pid with setpoint = current_setpoint()
            self.heaters[hid] = h
        else:
            # In-place mutation. Tier-1 cache (last_pid_input*), profile_cache,
            # _zone_member_nodes, power_publish_inhibited are PRESERVED
            # automatically (we don't touch them).
            h.zone_id = r["zone_id"]
            h.device_code = r["device_code"]
            h.channel = r["channel"]
            h.label = r["label"]
            h.max_power_w = float(r["max_power_w"] or 1500.0)
            h.enabled = r["enabled"]
            old_sp = h.manual_setpoint
            h.manual_setpoint = r["manual_setpoint"]
            h.fallback_delta_c = float(r["fallback_delta_c"] or 0.0)
            # Only re-seed PID setpoint if manual_setpoint actually changed
            # (preserves PID integral across reloads that don't change override).
            if h.manual_setpoint != old_sp:
                h.update_pid_setpoint()
    # Drop heaters that no longer exist
    for hid in list(self.heaters.keys()):
        if hid not in seen:
            del self.heaters[hid]
    # Rebuild device → [heater] map (cheap)
    self.heaters_by_device.clear()
    for h in self.heaters.values():
        self.heaters_by_device.setdefault(h.device_code, []).append(h)
```

**No more line 3346–3369 copy loop. No more line 3367–3369 override.**

### 4.4 ZoneController — `_load_zones()` no longer creates Heaters

Currently `_load_zones()` builds `z.heaters[hid]` from scratch. New
behavior: build zones + member_nodes, then defer Heater adoption to
`_adopt_heater_refs()`.

```python
async def _load_zones(self) -> None:
    # …existing zone + member_nodes + sensor loading…
    # DELETED: z.heaters[hid] = Heater(...) block (lines 2404-2414)
    # Just create empty dicts; _adopt_heater_refs() fills them after
    # HeaterController is up.
    for z in self.zones.values():
        z.heaters = {}
```

### 4.5 ZoneController — `_adopt_heater_refs()` new method

Called from `main.py` after `heater_controller.start()`:

```python
def _adopt_heater_refs(self) -> None:
    """For every Heater in heater_controller.heaters, place the SAME
    reference in z.heaters for the Heater's zone_id. Idempotent.
    """
    for hid, h in heater_controller.heaters.items():
        z = self.zones.get(h.zone_id)
        if z is None:
            # Heater belongs to a zone that wasn't active — keep it in
            # heater_controller but not in any z.heaters. UI surface: it'll
            # show up once the zone is reloaded.
            continue
        z.heaters[hid] = h
```

Subsequent `_load_zones()` reloads (every 60s) re-call
`_adopt_heater_refs()` to pick up newly-created heaters and re-bind
existing ones after zone reassignments.

### 4.6 `set_zone_setpoint()` simplified

Currently lines 3030–3042:
```python
for h in z.heaters.values():
    await db.execute("UPDATE brooder_heaters SET manual_setpoint = $1 ...", setpoint, h.id)
    if h.manual_setpoint != setpoint:
        h.manual_setpoint = setpoint
        h.update_pid_setpoint()
```

**No code change needed.** `z.heaters[id]` is now the SAME object as
`heater_controller.heaters[id]`. Setting `h.manual_setpoint = setpoint`
and calling `h.update_pid_setpoint()` updates the HeaterController's PID
in the same asyncio tick — the next `_tick_device_heaters` (≤5s away)
will use the new setpoint.

The DB write still happens first; if the server crashes between DB write
and in-memory update, the next `_load_heaters` reload picks up the DB
value (now correct). Worst-case recovery is one reload cycle.

### 4.7 Dead code to delete

- Line 3330: `new_pid_setpoint = old.pid.setpoint if (old and old.pid) else None`
- Line 3341–3342: `last_power_pct=old.last_power_pct if old else 0` etc.
- Lines 3346–3369: entire block copying state from old → new and
  pinning setpoint. Replaced by simple in-place mutation as in §4.3.

## 5. Detailed Changes

### 5.1 Files modified

| File | Change |
|------|--------|
| `src/iot/brooder_service.py` | §4.3, §4.4, §4.5, §4.7 — primary refactor |
| `src/server/main.py` | §4.2 — re-order `start()` calls |
| `tests/test_heater_pid.py` | new test — shared instance identity |
| `tests/test_zone_api.py` | add test — set_zone_setpoint updates heater_controller PID within 1 tick |

### 5.2 Files NOT modified

| File | Why |
|------|-----|
| DB schema | No new tables, no constraint changes |
| Firmware (`firmware/esp32_*.ino`) | PID is server-side now |
| `static/js/pages/brooder*.js` | UI just calls the same endpoints |
| MQTT topics / payloads | Identical |
| `brooder_setpoint_history`, `brooder_heater_latest_power` | Same schema, same writes |

### 5.3 Edge cases

**E1: HeaterController not started when ZoneController reloads.**
`_adopt_heater_refs()` is a no-op when `heater_controller.heaters` is
empty. Reload is every 60s. Worst case: a newly-created heater (via
`POST /zones/{zid}/heaters`) might appear in the dashboard's `z.heaters`
view up to 60s late. Acceptable — the previous behavior had the same
worst case in the other direction.

**E2: Zone deleted, heaters still active.**
`_load_zones()` rebuilds `self.zones` from scratch. Heaters that point
to a deleted zone_id become orphans in `heater_controller.heaters`. The
existing 60s reload logic (line 3372-3374) drops heaters from
`heater_controller.heaters` only if their `id` disappears from the DB
query. Today this is the same — no regression.

**E3: Zone reassigned to a different barn (existing).**
`ZoneController._load_zones()` clears and rebuilds `self.zones`. If a
heater's `zone_id` changes, `_load_heaters()` picks up the new
`zone_id` and `_adopt_heater_refs()` moves the reference into the new
zone's `heaters` dict. Old `z.heaters` references become stale but are
GC'd when the old Zone object is replaced. **Same as today.**

**E4: Heater created after both are up (POST /zones/{zid}/heaters).**
ZoneController's `_load_zones` runs every 60s. HeaterController's
`_load_heaters` also every 60s. Both reload at boot + every 60s. New
heater appears in:
- `heater_controller.heaters` within 60s
- `z.heaters[hid]` within 60s after that (next `_adopt_heater_refs`)

**Same as today.** No regression.

**E5: Server restart mid-cycle.**
Both controllers do their full re-load in start(). Heater instances are
recreated from DB. PID integral resets to 0 (default in `__post_init__`).
This is the same as today's behavior — restart = warm-up cycle.

**E6: Concurrent `set_zone_setpoint` + `_load_heaters`.**
asyncio = single thread. `_load_zones` / `_load_heaters` and
`set_zone_setpoint` are all awaited serially in the event loop. No race.
The DB write in `set_zone_setpoint` happens before in-memory update;
`_load_heaters` reads the DB after the write commits → reload sees the
new value. **No regression.**

**E7: `_zone_member_nodes` reset across zone reassignment.**
Today: `heater_controller._refresh_member_nodes()` rebuilds
`self._member_nodes_by_zone` from `zone_controller.zones[zid].member_nodes`.
`_zone_member_nodes` on each Heater is replaced with the fresh list.
With shared instances, the same behavior — `_zone_member_nodes` is
mutated in place on the shared object. No change.

## 6. Migration Plan

### 6.1 Rollout
1. Apply §4.3 / §4.4 / §4.5 / §4.7 changes to `brooder_service.py`.
2. Update `main.py` startup order (§4.2).
3. Add `tests/test_heater_pid.py::test_shared_heater_instance_identity`.
4. Add `tests/test_zone_api.py::test_set_zone_setpoint_propagates_within_tick`.
6. Restart `app_8002` via `cfarm.bat restart`.
7. Live smoke: change Zone 50 Manual Override → 33.0°C, verify
   `brooder_power_history.source='pid'` rows show `setpoint_c=33.0`
   within ≤5s of the API call (not 60s).

### 6.2 Rollback
Revert the commit + restart. No DB changes → no data migration needed
for rollback. Worst-case: reverts to the 60s lag behavior pre-existing
before this fix.

### 6.3 Pre-flight checks (run before deploying)
- `pytest tests/test_heater_pid.py tests/test_zone_api.py -v` ✓
- Live: confirm `heater_controller.heaters[id] is zone_controller.zones[50].heaters[id]`
  via a debug endpoint or `python -c "..."` ad-hoc. **Add a
  `GET /api/brooder/debug/heater-identity` endpoint in a follow-up
  if useful; out of scope here.**

## 7. Tests

### 7.1 New test — shared instance identity

```python
# tests/test_heater_pid.py
import pytest
from src.iot.brooder_service import (
    heater_controller, zone_controller,
)

@pytest.mark.asyncio
async def test_shared_heater_instance_identity():
    """Every Heater in zone_controller.zones[*].heaters must be the SAME
    Python object as the corresponding entry in heater_controller.heaters.
    """
    # Find at least one Heater that's in both
    hid_to_h = {}
    for hid, h in heater_controller.heaters.items():
        hid_to_h[hid] = h
    assert hid_to_h, "no heaters loaded — fix test fixtures"

    for hid, hc_h in hid_to_h.items():
        z = zone_controller.zones.get(hc_h.zone_id)
        assert z is not None, f"heater {hid} zone {hc_h.zone_id} not loaded"
        z_h = z.heaters.get(hid)
        assert z_h is hc_h, (
            f"heater {hid}: zone owns {id(z_h)}, heater_controller owns "
            f"{id(hc_h)} — DUAL INSTANCE REGRESSION"
        )
```

### 7.2 New test — set_zone_setpoint propagates immediately

```python
# tests/test_zone_api.py
import asyncio
import pytest
from httpx import AsyncClient
from src.iot.brooder_service import heater_controller

@pytest.mark.asyncio
async def test_set_zone_setpoint_propagates_to_heater_controller_pid():
    """set_zone_setpoint(zid, 33.0) must update HeaterController's
    Heater.pid.setpoint within the same awaitable — no 60s lag.
    """
    # Pick zone 50 (or whichever has at least 1 enabled heater)
    h = next(iter(heater_controller.heaters.values()))
    zid = h.zone_id
    h_before = h.pid.setpoint

    async with AsyncClient(...) as client:
        r = await client.post(f"/api/brooder/zones/{zid}/setpoint",
                              json={"setpoint": 33.0})
        assert r.status_code == 200

    # No await asyncio.sleep — same-tick propagation is the contract.
    assert abs(h.pid.setpoint - 33.0) < 0.01, (
        f"setpoint not propagated: {h.pid.setpoint} != 33.0 "
        f"(DUAL INSTANCE REGRESSION)"
    )
```

### 7.3 Existing tests — should pass unchanged

- `tests/test_project_smoke.py` — boot + smoke, no architecture coupling
- `tests/test_dual_sht40_api.py` — sensor attach / detach, no Heater
  ownership changes
- `tests/test_zone_api.py` — zone CRUD, set_zone_setpoint, boost,
  standby; semantics preserved

## 8. Locked-in Implementation Rules (v2 — added 2026-09-28)

These four rules **must be satisfied** by the implementation. They close
gaps in §4 that became visible after live-debug of Zone 50.

### 8.1 In-place Mutation Rules for `_load_heaters()`

`_load_heaters()` must ONLY mutate the existing `Heater` objects'
**DB-derived fields**. It must NEVER:

- Replace the `Heater` object itself (`self.heaters[hid] = Heater(...)`)
- Re-construct the `simple_pid.PID` instance (no `self.pid = PID(...)`)
- Reset `last_pid_input`, `last_pid_input_at`, `last_pid_input_lpf`,
  `last_pid_input_lpf_init`, `last_power_pct_recorded`
- Reset `profile_cache`, `profile_cache_cycle_date`,
  `profile_cache_night_flag`
- Reset `_zone_member_nodes` (managed by `_refresh_member_nodes`)
- Reset `power_publish_inhibited`

It MAY (and must) update on every reload:

| Field | Source | Notes |
|-------|--------|-------|
| `zone_id` | DB | can change via reassignment |
| `device_code` | DB | can change (rare) |
| `channel` | DB | immutable in practice |
| `label` | DB | operator-editable |
| `max_power_w` | DB | operator-editable |
| `enabled` | DB | operator-editable |
| `manual_setpoint` | DB | operator-editable; gate PID setpoint re-seed on actual change |
| `fallback_delta_c` | DB | operator-editable |

**Forbidden** on every reload:

- Replacing the `pid` field. The `simple_pid.PID` carries
  `_integral`, `_last_error`, `_last_output`, `_last_input`, `_d_state`
  (depending on version). Resetting these causes the "integral kick on
  every 60s reload" bug — i.e. output suddenly jumps after reload.
- Resetting `last_power_pct`. This is the keepalive baseline; resetting
  it would snap published power back to 0 on the next keepalive tick
  after reload.

**Edge case — manual_setpoint changed in DB (operator edit during the
60s window):** only call `h.update_pid_setpoint()` when
`manual_setpoint != old_manual_setpoint` from this reload. This is the
*only* legitimate reason to touch `pid.setpoint` from `_load_heaters()`.

### 8.2 Lifecycle Sync — re-adopt after `_load_heaters()` adds/removes

After `_load_heaters()` adds a new `Heater` or removes a deleted one,
`zone_controller.zones[zid].heaters` must be re-synced. Implementation:

`_load_heaters()` calls `zone_controller._adopt_heater_refs()` at the end
(sync function call — no `await`). This re-binds `z.heaters[hid]` to the
same Python object now in `heater_controller.heaters[hid]`.

Symmetric direction: `_load_zones()` (which runs every 60s in
ZoneController) also calls `_adopt_heater_refs()` after its own DB reload,
in case a zone was added/renamed/reassigned. Idempotent.

`_adopt_heater_refs()` contract:

```python
def _adopt_heater_refs(self) -> None:
    """Sync z.heaters[hid] references from heater_controller.heaters.

    Pure ref-binding — never creates or modifies Heater instances. The
    HeaterController is the source of truth.

    Idempotent: safe to call multiple times per cycle.
    """
    for z in self.zones.values():
        z.heaters = {}                       # drop stale refs
    for hid, h in heater_controller.heaters.items():
        z = self.zones.get(h.zone_id)
        if z is None:
            continue                        # heater's zone isn't active
        z.heaters[hid] = h                   # same object reference
```

Initial bootstrap: `main.py` calls
`zone_controller._adopt_heater_refs()` ONCE after `heater_controller.start()`
completes, so the first `_load_zones` has both controllers' state
populated.

### 8.3 Concurrency — API writes vs. PID tick

`set_zone_setpoint()` and `_tick_device_heaters()` both touch the same
shared `Heater` object. asyncio is **single-threaded** with cooperative
multitasking — between `await` points any coroutine can run.

Race window: between `await db.execute(...)` and
`h.manual_setpoint = setpoint` (line 3024 → 3041), the event loop may run
`_tick_device_heaters` from a telemetry event. That tick reads
`h.current_setpoint()` → `h.manual_setpoint` (OLD value).

**This is acceptable** — bounded to one telemetry tick (≤5s) per
operator action. With shared instances, the NEXT tick uses the new value.
The "60–180s lag" from §1 disappears.

**Torn-write analysis:**
- `_tick_device_heaters` only READS `h.manual_setpoint` (never writes).
- `set_zone_setpoint` is the only writer. Its write is a single Python
  attribute assignment — atomic, no `await` in the middle.
- `h.update_pid_setpoint()` reads `h.manual_setpoint`, computes new
  `pid.setpoint`, and writes `pid.setpoint`. Single attribute writes are
  atomic.
- No lock needed — the contract "single owner for the write side, many
  readers" is naturally safe under asyncio.

**Order requirement inside `set_zone_setpoint()`:**

```python
# 1. DB write first — durable, single source of truth for reloads
await db.execute("UPDATE brooder_zones SET manual_setpoint = $1 ...")

# 2. Then fan out to heaters in-memory
for h in z.heaters.values():
    await db.execute("UPDATE brooder_heaters SET manual_setpoint = $1 ...")
    if h.manual_setpoint != setpoint:
        h.manual_setpoint = setpoint       # 2a. mutate first
        h.update_pid_setpoint()            # 2b. THEN seed PID
```

The order matters: if the process crashes between (2a) and (2b), the next
`_load_heaters` reload will pick up the DB value and call
`update_pid_setpoint()` correctly. The PID will start at the right
setpoint on the next telemetry tick.

**Reverse order (seed PID before mutate `manual_setpoint`)** would be a
race — `update_pid_setpoint` reads `manual_setpoint` (OLD) and writes
the wrong `pid.setpoint`.

### 8.4 Test 3 — `_load_heaters()` preserves PID internal state

```python
# tests/test_heater_pid.py
@pytest.mark.asyncio
async def test_periodic_reload_preserves_pid_internal_state():
    """After a _load_heaters() reload with unchanged DB config, the Heater's
    simple_pid.PID instance MUST be unchanged and its internal state MUST be
    preserved (integral, last_error, last_output, last_input, d_state).
    """
    h = next(iter(heater_controller.heaters.values()))

    # Capture initial state
    pid_before = h.pid
    initial_integral  = pid_before._integral
    initial_last_err = pid_before._last_error
    initial_last_out = pid_before._last_output
    initial_last_in  = pid_before._last_input
    initial_d_state  = getattr(pid_before, '_d_state', None)
    initial_setpoint = pid_before.setpoint

    # Trigger a reload with no DB-side changes
    await heater_controller._load_heaters()

    # Heater instance must be the SAME object
    h_after = heater_controller.heaters[h.id]
    assert h_after is h, "Heater instance was replaced (DUAL INSTANCE REGRESSION)"

    # PID instance must be the SAME object
    assert h.pid is pid_before, "simple_pid.PID was re-initialized (INTEGRAL KICK BUG)"

    # Internal state must be byte-for-byte preserved
    assert pid_before._integral  == initial_integral
    assert pid_before._last_error == initial_last_err
    assert pid_before._last_output == initial_last_out
    assert pid_before._last_input == initial_last_in
    if initial_d_state is not None:
        assert getattr(pid_before, '_d_state', None) == initial_d_state
    assert pid_before.setpoint == initial_setpoint
```

Failure mode this test catches: implementation that calls
`self.heaters[hid] = Heater(...)` even on the no-op reload path, which
would re-init the PID via `__post_init__` and silently lose the integral.

## 9. Risks

| Risk | Likelihood | Impact | Mitigation |
|------|-----------|--------|-----------|
| Some code path mutates `h.pid` on HeaterController but expects a separate copy | Low | Low | Grep `\.pid\.` in `brooder_service.py` — audit before deploy |
| `set_zone_setpoint` is called before HeaterController is up | Low | Low | DB write happens; next reload cycle (≤60s) picks up; operators are never in this window in practice |
| New heater added via `POST /zones/{zid}/heaters` doesn't appear in UI for up to 60s | Medium | Low | Same as today; document as known minor latency |
| `_zone_member_nodes` mutation race during zone reassignment | Low | Low | asyncio single-threaded; verified in E7 |
| Existing service field reads `h.pid.setpoint` and compares to a value captured BEFORE the call (e.g., in audit row) | Low | Low | All `setpoint_c=` captures happen via `h.pid.setpoint` AT the time of audit row write — same value is now always fresh |
| Implementer accidentally calls `Heater()` in `_load_heaters()` on no-op reloads | Medium | High — integral kick every cycle | **Test 3 (§8.4) catches this regression** |
| Implementer forgets to call `_adopt_heater_refs()` after `_load_heaters()` | Medium | High — heaters invisible in z.heaters after add | **Add inline call at end of `_load_heaters()` + `test_shared_heater_instance_identity` (§7.1) catches it** |
| `_adopt_heater_refs()` called before `heater_controller.heaters` populated on first boot | Low | Low — `z.heaters` empty until next reload | Documented: main.py calls `_adopt_heater_refs()` AFTER `heater_controller.start()` |

## 10. Open Questions

1. **Should `_load_heaters` frequency drop below 60s?** With single
   instance, the only thing reload does is pick up DB-side config
   changes (zone_id reassignment, fallback_delta_c edits, disabled
   flag). All of those are rare operator actions. Could drop to
   5min. **Defer to separate ticket.**
2. **Should `set_zone_setpoint` trigger an immediate `_force_publish_setpoint`**
   so the firmware's NVS-retained setpoint updates without waiting for
   firmware to pull on next telemetry? Today the setpoint is published
   to MQTT retained=True but firmware might not re-read until next
   boot or `/setpoint` topic subscribe. **Defer.**
3. **Add a `GET /api/brooder/debug/heater-identity` endpoint** to
   verify the fix is live. Useful for live debug. **Optional.**

## 11. Appendix — Old code locations to delete or replace

```
brooder_service.py:3330    new_pid_setpoint = old.pid.setpoint if (old and old.pid) else None
brooder_service.py:3341    last_power_pct=old.last_power_pct if old else 0,
brooder_service.py:3342    last_published_at=old.last_published_at if old else None,
brooder_service.py:3346-3369   entire state-copy + override block — replace with in-place mutation
brooder_service.py:2404-2414   z.heaters[hid] = Heater(...) — delete; replaced by _adopt_heater_refs
```

All replacements are detailed in §4.3 and §4.5.

---

**End of spec.** Ready for review. Once approved I'll implement §4.3,
§4.5, §4.7, §7.1, §7.2 and re-order `main.py` startup per §4.2.