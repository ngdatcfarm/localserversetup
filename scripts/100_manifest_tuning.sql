-- 100_manifest_tuning.sql
-- Date: 2026-10-01
-- Purpose: Hot-reloadable tuning weights for MANIFEST mode, singleton row.
--
-- Mirrors the brooder_plus_time_tuning pattern (migration 095): the
-- weights live in the DB so the operator can change them from
-- brooder-detail without editing code, restarting the server, or
-- toggling the mode off and on.
--
-- MANIFEST has no integral term — the anchor row (migration 099) IS the
-- integrator, and it converges on the true P* instead of integrating a
-- filtered error. Adding an I term here would fight the anchor and break
-- both. See src/iot/manifest_estimator.py and the module docstring in
-- src/iot/brooder_service.py.
--
-- The seed row MUST match MANIFEST_TUNING_DEFAULTS in
-- src/iot/brooder_service.py — Python falls back to that dict when the
-- row is missing.
--
-- Idempotent. Run via: python run_all_new_migrations.py

DO $$ BEGIN
  CREATE TABLE brooder_manifest_tuning (
    id                    INT     PRIMARY KEY DEFAULT 1,
    kp_manifest           DOUBLE PRECISION NOT NULL,
    deadband_c            DOUBLE PRECISION NOT NULL,
    corr_band_pct         DOUBLE PRECISION NOT NULL,
    -- Two-tier slew. These replaced a single flat max_delta_per_cycle, which
    -- capped every tick at 5% and so made the mode take twelve ticks to reach
    -- a 60% anchor — the cap, not the plant, was producing the temperature
    -- swing. See scripts/102_manifest_tiered_slew.sql for the existing
    -- installs and the reasoning.
    fast_err_c            DOUBLE PRECISION NOT NULL,
    fast_step_pct         DOUBLE PRECISION NOT NULL,
    slow_step_pct         DOUBLE PRECISION NOT NULL,
    min_output_pct        DOUBLE PRECISION NOT NULL,
    max_output_pct        DOUBLE PRECISION NOT NULL,
    t_over_c              DOUBLE PRECISION NOT NULL,
    lambda_correction     DOUBLE PRECISION NOT NULL,
    -- Reject estimation windows whose mean power is below this. Daytime
    -- carries no excitation (P does not vary), so a fit there is noise.
    min_mean_power_pct    DOUBLE PRECISION NOT NULL,
    min_r2                DOUBLE PRECISION NOT NULL,
    min_span_pct          DOUBLE PRECISION NOT NULL,
    window_min            DOUBLE PRECISION NOT NULL,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by            TEXT
  );
EXCEPTION WHEN duplicate_table THEN NULL;
END $$;

DO $$ BEGIN
  ALTER TABLE brooder_manifest_tuning
    ADD CONSTRAINT brooder_manifest_tuning_singleton_check CHECK (id = 1);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- Seeded only when the table has the current column set. On an install that
-- already ran an earlier version of this script the table carries the old
-- flat-slew column and migration 102 upgrades it; re-running this file then
-- must not abort on an INSERT naming columns that do not exist yet.
DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_name = 'brooder_manifest_tuning'
      AND column_name = 'fast_step_pct'
  ) THEN
    INSERT INTO brooder_manifest_tuning
      (id, kp_manifest, deadband_c, corr_band_pct,
       fast_err_c, fast_step_pct, slow_step_pct,
       min_output_pct, max_output_pct, t_over_c, lambda_correction,
       min_mean_power_pct, min_r2, min_span_pct, window_min)
    VALUES
      -- kp_manifest=12: at 1°C cold, the correction is ±12% around the anchor.
      -- corr_band_pct=25: the proportional channel can never push more than
      -- ±25% off P*, so a large excursion cannot slam the drive to a rail.
      -- fast_err_c=0.3: past this much error, step hard (20%/tick) to get to
      -- the anchor promptly. Inside it, feather (2%/tick) so the zone settles
      -- rather than overshooting into the next swing.
      (1, 12.0, 0.15, 25.0, 0.3, 20.0, 2.0, 0.0, 95.0, 0.5, 0.15, 20.0, 0.30, 40.0, 60.0)
    ON CONFLICT (id) DO NOTHING;
  ELSE
    RAISE NOTICE '100: table predates the two-tier slew; 102 will upgrade it';
  END IF;
END $$;
