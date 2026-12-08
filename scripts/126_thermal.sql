-- 126_thermal.sql
-- Date: 2026-12-06
-- Purpose: S3 — unified ThermalController (u = P_ff + kp·e + I).
--
--   brooder_zones.thermal_enabled — per-zone kill-switch/flag. FALSE
--   keeps the old MANIFEST/PLUS TIME chain untouched; TRUE routes the
--   zone through ThermalController and (via the S2 observer gate) stops
--   observer anchor pushes for it. Rollback = flip one column: the next
--   tick falls back to the previous controller bumplessly (state is
--   synced to the dispatched value on every override-style branch).
--
--   brooder_thermal_tuning — singleton, same shape as the manifest/plus-
--   time tuning tables (id=1 + named numeric columns, service seeds on
--   first read via _seed_singleton_tuning).
--
-- Idempotent. Run via:
--   docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/126_thermal.sql

BEGIN;

DO $$ BEGIN
    ALTER TABLE brooder_zones
        ADD COLUMN IF NOT EXISTS thermal_enabled BOOLEAN NOT NULL DEFAULT FALSE;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '126: zones.thermal_enabled skip: %', SQLERRM;
END $$;

CREATE TABLE IF NOT EXISTS brooder_thermal_tuning (
    id                INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    kp                DOUBLE PRECISION NOT NULL DEFAULT 2.5,
    ki                DOUBLE PRECISION NOT NULL DEFAULT 0.8,   -- %/°C·minute
    deadband_c        DOUBLE PRECISION NOT NULL DEFAULT 0.15,
    i_min             DOUBLE PRECISION NOT NULL DEFAULT -20,
    i_max             DOUBLE PRECISION NOT NULL DEFAULT 20,
    fast_err_c        DOUBLE PRECISION NOT NULL DEFAULT 0.4,
    fast_step_pct     DOUBLE PRECISION NOT NULL DEFAULT 10,
    slow_step_pct     DOUBLE PRECISION NOT NULL DEFAULT 1.5,
    u_min             DOUBLE PRECISION NOT NULL DEFAULT 0,
    u_max             DOUBLE PRECISION NOT NULL DEFAULT 95,
    t_over_c          DOUBLE PRECISION NOT NULL DEFAULT 0.5,
    t_over_release_c  DOUBLE PRECISION NOT NULL DEFAULT 0.3,
    max_dt_s          DOUBLE PRECISION NOT NULL DEFAULT 120,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO brooder_thermal_tuning (id) VALUES (1)
    ON CONFLICT (id) DO NOTHING;

DO $$ BEGIN
    RAISE NOTICE '=== Script 126: thermal_enabled + brooder_thermal_tuning ===';
    RAISE NOTICE '126: zones with thermal_enabled = %',
        (SELECT count(*) FROM brooder_zones WHERE thermal_enabled);
END $$;

COMMIT;
