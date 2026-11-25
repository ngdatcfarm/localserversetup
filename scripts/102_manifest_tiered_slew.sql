-- 102_manifest_tiered_slew.sql
-- Date: 2026-10-01
-- Purpose: replace the flat MANIFEST slew cap with a two-tier one.
--
--          The symptom, in the operator's words: the total power "climbs to
--          the manifest level 5% at a time" and that 5%-at-a-time crawl is
--          what makes the temperature swing. It was not the anchor being
--          wrong — the anchor was the operator's own 52%, which holds ±0.2
--          °C by hand. The cap was the delay the mode was supposed to
--          remove: at 5%/tick, covering the 0%→60% gap took twelve ticks,
--          and each one was a tick the zone spent still cold.
--
--          Raising the cap alone is not the fix. A 20% step taken at 0.2 °C
--          overshoots and starts the next swing — the swing just moves to
--          the other side of setpoint. So the cap follows the error:
--
--            |temp − setpoint| ≥ fast_err_c  →  fast_step_pct  (20%/tick)
--            otherwise                       →  slow_step_pct  (2%/tick)
--
--          The 0.2–0.3 °C band between the operator's two thresholds is
--          deliberately given the slow cap. It is close-to-target, and
--          overshooting there is what the slow tier exists to prevent.
--
--          Migration 100 is also edited to match, so a fresh install does
--          not create the retired NOT NULL column. This file is what carries
--          the existing installs across.
--
-- Idempotent. Run via: python run_all_new_migrations.py

BEGIN;

ALTER TABLE brooder_manifest_tuning
    ADD COLUMN IF NOT EXISTS fast_err_c    DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS fast_step_pct DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS slow_step_pct DOUBLE PRECISION;

-- The old cap is NOT carried over into the fast tier. That value is the
-- defect: at 5%/tick the climb to a 60% anchor took twelve ticks, and each
-- one was a tick the zone spent still cold. Preserving an operator's
-- raised value would be respecting the setting; preserving 5 would be
-- re-installing the bug.
ALTER TABLE brooder_manifest_tuning
    DROP COLUMN IF EXISTS max_delta_per_cycle;

-- Backfill NULLs without clobbering an operator's existing value.
UPDATE brooder_manifest_tuning
SET fast_err_c    = COALESCE(fast_err_c,    0.3),
    fast_step_pct = COALESCE(fast_step_pct, 20.0),
    slow_step_pct = COALESCE(slow_step_pct, 2.0)
WHERE id = 1;

-- 100 creates these NOT NULL for fresh installs; existing rows upgraded by
-- this file got them nullable, so align them.
DO $$
BEGIN
    ALTER TABLE brooder_manifest_tuning
        ALTER COLUMN fast_err_c    SET NOT NULL,
        ALTER COLUMN fast_step_pct SET NOT NULL,
        ALTER COLUMN slow_step_pct SET NOT NULL;
EXCEPTION WHEN others THEN
    RAISE NOTICE '102: could not tighten NOT NULL on the slew columns (%)',
                 SQLERRM;
END $$;

COMMENT ON COLUMN brooder_manifest_tuning.fast_err_c IS
    'Slew tier switch. Past this |temperature − setpoint| the output may move '
    'fast_step_pct per tick; inside it, only slow_step_pct.';

COMMENT ON COLUMN brooder_manifest_tuning.fast_step_pct IS
    'Slew cap per tick while the zone is off target. Large on purpose: this '
    'is the cap that used to hold the climb to 5%/tick and produce the '
    'temperature swing.';

COMMENT ON COLUMN brooder_manifest_tuning.slow_step_pct IS
    'Slew cap per tick while the zone is on target, for settling onto the '
    'anchor instead of overshooting past it.';

DO $$
BEGIN
    RAISE NOTICE '=== Script 102: MANIFEST two-tier slew ===';
END $$;

COMMIT;
