-- 092_backfill_is_shared.sql
-- Date: 2026-09-28
-- Purpose: One-shot backfill — flip any orphaned (heater_id IS NULL,
--          is_shared=FALSE) rows to is_shared=TRUE. These rows predate
--          migration 083's contract that zone-pool sensors must have
--          is_shared=TRUE so HeaterController Tier-1 picks them up.
--
-- Background: Migration 083 was a one-shot backfill that ONLY flipped
-- pre-existing rows. Any subsequent insert via /zones/{id}/sensors (which
-- defaulted is_shared=FALSE before the 2026-09-27 Pydantic validator fix)
-- would create orphan rows. This catches any such leftovers.
--
-- Safety: (heater_id IS NULL) always means zone-pool in both controller
-- queries:
--   - HeaterController Tier-1: (heater_id = X OR (is_shared=TRUE AND heater_id IS NULL))
--   - ZoneController._publish_zone_temps: heater_id IS NULL
-- So flipping is_shared=TRUE is the correct invariant for NULL-heater rows.
--
-- Idempotent: re-running is a no-op once all orphans are flipped.

BEGIN;

UPDATE brooder_zone_sensors
   SET is_shared = TRUE, updated_at = now()
 WHERE heater_id IS NULL AND is_shared = FALSE;

COMMIT;