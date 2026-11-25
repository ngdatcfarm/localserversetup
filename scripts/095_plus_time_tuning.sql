-- 095: PLUS TIME tuning weights (hot-reloadable, 2026-09-30)
--
-- Before this migration, the 10 tuning weights (PLUS_TIME_KP, PLUS_TIME_KI, ...)
-- lived as module-level floats in src/iot/brooder_service.py. Changing them
-- required editing the file + restarting the server + deactivating+reactivating
-- PLUS TIME on each zone.
--
-- This singleton table lets the operator edit weights via
-- POST /api/brooder/plus-time/tuning — the cache is refreshed in-place and
-- existing IncrementalInverterController instances are recreated on their
-- next compute call. No restart, no zone toggle required.
--
-- Pattern mirrors sync_config (singleton row keyed on id=1).

DO $$ BEGIN
  CREATE TABLE brooder_plus_time_tuning (
    id                    INT     PRIMARY KEY DEFAULT 1,
    kp                    DOUBLE PRECISION NOT NULL,
    ki                    DOUBLE PRECISION NOT NULL,
    kd                    DOUBLE PRECISION NOT NULL,
    deadband_c            DOUBLE PRECISION NOT NULL,
    max_delta_per_cycle   DOUBLE PRECISION NOT NULL,
    min_output_pct        DOUBLE PRECISION NOT NULL,
    max_output_pct        DOUBLE PRECISION NOT NULL,
    t_band_c              DOUBLE PRECISION NOT NULL,
    t_over_c              DOUBLE PRECISION NOT NULL,
    ramp_rate_c_per_min   DOUBLE PRECISION NOT NULL,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by            TEXT
  );
EXCEPTION WHEN duplicate_table THEN NULL;
END $$;

-- Singleton guard — only one row allowed. Mirrors sync_config pattern.
DO $$ BEGIN
  ALTER TABLE brooder_plus_time_tuning
    ADD CONSTRAINT singleton_id_check CHECK (id = 1);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

-- Seed row with operator-approved defaults (Zone 49 calibration, 2026-09-29).
-- MUST match PLUS_TIME_TUNING_DEFAULTS in src/iot/brooder_service.py —
-- the Python module falls back to this dict when the DB row is missing.
INSERT INTO brooder_plus_time_tuning
  (id, kp, ki, kd, deadband_c, max_delta_per_cycle,
   min_output_pct, max_output_pct, t_band_c, t_over_c, ramp_rate_c_per_min)
VALUES
  (1, 14.0, 0.03, 20.0, 0.12, 5.0, 0.0, 95.0, 1.0, 0.5, 0.4)
ON CONFLICT (id) DO NOTHING;

BEGIN;
COMMIT;