-- 097: add descent_scale to PLUS TIME tuning (2026-09-30)
--
-- The continuous rate law introduced by migration 096 is symmetric: the same
-- %/tick for a given |error| whether heating or cooling. That is wrong for a
-- brooder. Cutting power is always safe; adding it back is not — the plant is
-- sluggish, so an undershoot is expensive to undo, while a small overshoot
-- is harmless.
--
-- Measured on zone 49 the old D-term used to produce accidental -20%/tick
-- bursts, so making the warm side symmetric would have been a regression.
-- descent_scale restores (and formalises) that authority deliberately.
--
-- Also tightens t_over_c from 1.0 to 0.5 on the existing row. At 1.0 the zone
-- was allowed to sit a full degree above setpoint before the hard cutoff
-- fired, which made the recovery swing equally deep.

DO $$ BEGIN
  ALTER TABLE brooder_plus_time_tuning
    ADD COLUMN IF NOT EXISTS descent_scale DOUBLE PRECISION NOT NULL DEFAULT 2.0;
EXCEPTION WHEN others THEN NULL;
END $$;

-- 1.0 -> 0.5 only for rows still on the original 2026-09-29 value; anything
-- the operator has since tuned by hand is left alone.
UPDATE brooder_plus_time_tuning
   SET t_over_c = 0.5
 WHERE id = 1
   AND t_over_c = 1.0;

BEGIN;
COMMIT;
