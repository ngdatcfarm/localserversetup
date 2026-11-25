-- 106_dimmer_schedule.sql
-- Date: 2026-10-09
-- Purpose: (a) enforce ONE active dimmer zone per barn, (b) add the
--          per-zone schedule table that the Ánh sáng page renders.
--
-- Decisions this migration encodes (see the UI consultation):
--   - One lighting zone per barn. Migration 090 only made UNIQUE
--     (barn_id, name), which allowed a barn to accumulate several zones by
--     giving them different names — a single lighting system per barn has to
--     be enforced by the schema, not by convention.
--     `name` is kept (NOT NULL, still unique per barn) rather than dropped:
--     the existing REST API takes it and it is the label the card shows.
--   - Fixed clock times, not solar offsets — so the schedule stores minutes
--     from midnight and nothing else. No sunrise table, no lat/long.
--   - No lux column here. Lux is display-only and reads from the future
--     lux device like any other sensor; storing a copy on the zone would be
--     a second source of truth that can silently disagree with it.
--
-- Idempotent: skips silently if anything already exists.

BEGIN;

-- btree_gist must exist BEFORE dimmer_schedules: the EXCLUDE constraint
-- below uses `zone_id WITH =` alongside an int4range, and plain btree
-- cannot index an equality on one column plus a range overlap on another.
DO $$ BEGIN
    CREATE EXTENSION IF NOT EXISTS btree_gist;
    RAISE NOTICE '106: btree_gist available';
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '106: btree_gist not available: %', SQLERRM;
END $$;

DO $$ BEGIN
    CREATE UNIQUE INDEX uq_dimmer_zones_barn_active_only
        ON dimmer_zones (barn_id)
        WHERE is_active = TRUE;
    RAISE NOTICE '106: uq_dimmer_zones_barn_active_only created';
EXCEPTION WHEN duplicate_object OR duplicate_table THEN
    RAISE NOTICE '106: uq_dimmer_zones_barn_active_only already exists, skipping';
END $$;

DO $$ BEGIN
    CREATE TABLE dimmer_schedules (
        id              SERIAL PRIMARY KEY,
        zone_id         INTEGER      NOT NULL
                        REFERENCES dimmer_zones(id) ON DELETE CASCADE,
        -- Minutes from midnight. end_minute may be 1440 (= 24:00) so a
        -- "lights off at midnight" block is expressible without wrapping.
        start_minute    INTEGER      NOT NULL CHECK (start_minute BETWEEN 0 AND 1439),
        end_minute      INTEGER      NOT NULL CHECK (end_minute   BETWEEN 1 AND 1440),
        brightness_pct  INTEGER      NOT NULL CHECK (brightness_pct BETWEEN 0 AND 100),
        created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
        -- A block must end after it starts, and zero-length blocks would be
        -- invisible in the ribbon but still stored.
        CONSTRAINT dimmer_schedules_ordered CHECK (end_minute > start_minute),
        -- No two blocks may overlap; otherwise "what is the brightness at
        -- 08:00" has more than one answer and the ribbon lies.
        CONSTRAINT dimmer_schedules_no_overlap
            EXCLUDE USING gist (zone_id WITH =, int4range(start_minute, end_minute) WITH &&)
    );
    RAISE NOTICE '106: dimmer_schedules created';
EXCEPTION WHEN duplicate_table THEN
    RAISE NOTICE '106: dimmer_schedules already exists, skipping';
END $$;

DO $$ BEGIN
    CREATE INDEX idx_dimmer_schedules_zone
        ON dimmer_schedules (zone_id, start_minute);
    RAISE NOTICE '106: idx_dimmer_schedules_zone created';
EXCEPTION WHEN duplicate_object OR duplicate_table THEN
    RAISE NOTICE '106: idx_dimmer_schedules_zone already exists, skipping';
END $$;

COMMIT;