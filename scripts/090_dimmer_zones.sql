-- 090_dimmer_zones.sql
-- Date: 2026-09-28
-- Purpose: Introduce dimmer_zones table — empty scaffold for the new light
--          dimmer subsystem (CFarm project, separate from brooder heat).
--
-- Scope of this migration (scaffold only — no members/lights/schedule yet):
--   - dimmer_zones table with (id, barn_id, name, color_temp_k, enabled,
--     is_active, notes, created_at, updated_at)
--   - UNIQUE (barn_id, name) WHERE is_active — matches brooder_zones contract
--   - Index on (barn_id, is_active) for dashboard list query
--
-- Why now: user wants an empty dashboard with backend foundation to start
-- building on. Schema has to exist so /api/dimmer/zones GET returns []
-- instead of 500. Future migrations will add:
--   - dimmer_zone_devices (member ESP32s — Phase 2)
--   - dimmer_zone_lights  (per-channel PWM output — Phase 3)
--   - dimmer_schedules    (circadian ramp curves — Phase 4)
--
-- Idempotent: skips silently if dimmer_zones already exists.
--
-- 2026-09-28 fix: removed stray `DO $$;` at end of file — unterminated
-- dollar-quoted string aborted the transaction, blocking all subsequent
-- migrations (091 + 092) from running via run_all_new_migrations.py.

BEGIN;

DO $$ BEGIN
    CREATE TABLE dimmer_zones (
        id              SERIAL PRIMARY KEY,
        barn_id         VARCHAR(50)         NOT NULL,
        name            VARCHAR(100)        NOT NULL,
        -- 3500K = warm white. Stored per-zone so later we can support mixed
        -- color temps if user wants (e.g. 2700K evening vs 4000K daytime).
        -- For now the dashboard sets 3500 as the default and doesn't edit it.
        color_temp_k    INTEGER NOT NULL DEFAULT 3500 CHECK (color_temp_k BETWEEN 1000 AND 10000),
        enabled         BOOLEAN NOT NULL DEFAULT TRUE,
        is_active       BOOLEAN NOT NULL DEFAULT TRUE,
        notes           TEXT,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    RAISE NOTICE '090: dimmer_zones created';
EXCEPTION WHEN duplicate_table THEN
    RAISE NOTICE '090: dimmer_zones already exists, skipping';
END $$;

DO $$ BEGIN
    -- Mirror brooder_zones contract: only ONE active zone per (barn, name).
    -- Inactive rows (soft-deleted) don't conflict.
    CREATE UNIQUE INDEX uq_dimmer_zones_barn_name_active
        ON dimmer_zones (barn_id, name)
        WHERE is_active = TRUE;
    RAISE NOTICE '090: uq_dimmer_zones_barn_name_active created';
EXCEPTION WHEN duplicate_object OR duplicate_table THEN
    -- CREATE INDEX on an existing name raises duplicate_table, not duplicate_object
    RAISE NOTICE '090: uq_dimmer_zones_barn_name_active already exists, skipping';
END $$;

DO $$ BEGIN
    CREATE INDEX idx_dimmer_zones_barn_active
        ON dimmer_zones (barn_id, is_active);
    RAISE NOTICE '090: idx_dimmer_zones_barn_active created';
-- CREATE INDEX on an existing name raises duplicate_table, not
-- duplicate_object — catching only the latter made this script fail on every
-- re-run.
EXCEPTION WHEN duplicate_object OR duplicate_table THEN
    RAISE NOTICE '090: idx_dimmer_zones_barn_active already exists, skipping';
END $$;

COMMIT;