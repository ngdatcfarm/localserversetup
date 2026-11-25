-- 098: PLUS TIME minimum meaningful step
--
-- Operator spec 2026-09-30: a power change smaller than ~6% per channel
-- makes no measurable difference on a carbon-fibre element. Emitting 1-2%
-- adjustments moves the number without moving the temperature, so the
-- controller dribbled +1%/tick while the flock drifted cold.
--
-- Adds the floor to the singleton tuning row. Existing rows get the new
-- default immediately; a row already hand-tuned before this migration keeps
-- whatever descent_scale it had and starts applying the 6% floor.

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'brooder_plus_time_tuning'
          AND column_name = 'min_step_pct'
    ) THEN
        ALTER TABLE brooder_plus_time_tuning
            ADD COLUMN min_step_pct DOUBLE PRECISION NOT NULL DEFAULT 12.0;
    END IF;
EXCEPTION WHEN duplicate_column THEN
    NULL;
END $$;
