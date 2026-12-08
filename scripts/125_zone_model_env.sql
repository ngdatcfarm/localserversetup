-- 125_zone_model_env.sql
-- Date: 2026-12-06
-- Purpose: S2 — knowledge layer. Zone thermal model (feed-forward curve
--   P* = a + b·(sp − t_amb)) + environment verdict per zone.
--
--   brooder_zone_model  — one is_current row per zone (partial unique).
--       source: 'initial' (seeded from 2-month regression below),
--       'fit' (daily 03:17 VN rolling-14d job), 'manual' (operator edit).
--       Fit jobs never overwrite in place: they demote the old row
--       (is_current=false) and insert a new one — full history retained.
--
--   brooder_zone_env_state — latest classify_env verdict per zone + the
--       inputs that produced it (so the UI chip can show its own reason)
--       + fit_note (why the last nightly fit was rejected, if any).
--
--   brooder_ambient_log.env_class — new column; the 5-min ambient logger
--       stamps the zone's current verdict on every row (offline data
--       audit: which samples were sun-hours vs real heating demand).
--
--   SEED (regression on zone 49/50 evening data, 2026-12):
--       z49 a=26.4 b=8.9   z50 a=34.8 b=6.1
--   i.e. zone 49 needs ~26% + 8.9%/°C, zone 50 (bigger volume) ~35% + 6.1%/°C.
--   These are ±30–60% rough — S3's PI term (±20%) closes the loop.
--
-- Idempotent. Run via:
--   docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/125_zone_model_env.sql

BEGIN;

CREATE TABLE IF NOT EXISTS brooder_zone_model (
    id              SERIAL PRIMARY KEY,
    zone_id         INTEGER NOT NULL
                    REFERENCES brooder_zones(id) ON DELETE CASCADE,
    a_pct           DOUBLE PRECISION NOT NULL,      -- base power at ΔT=0
    b_pct_per_c     DOUBLE PRECISION NOT NULL,      -- % per °C of demand
    r2              DOUBLE PRECISION,
    n               INTEGER,
    age_band        VARCHAR(32),
    source          VARCHAR(8) NOT NULL DEFAULT 'fit'
                    CHECK (source IN ('fit', 'initial', 'manual')),
    is_current      BOOLEAN NOT NULL DEFAULT TRUE,
    fit_at          TIMESTAMPTZ,
    note            TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_zone_model_current
    ON brooder_zone_model (zone_id) WHERE is_current;
CREATE INDEX IF NOT EXISTS idx_zone_model_zone
    ON brooder_zone_model (zone_id, created_at DESC);

CREATE TABLE IF NOT EXISTS brooder_zone_env_state (
    zone_id       INTEGER PRIMARY KEY
                  REFERENCES brooder_zones(id) ON DELETE CASCADE,
    env_class     VARCHAR(16) NOT NULL
                  CHECK (env_class IN ('env_hot', 'capacity_gap',
                                       'control_error', 'sensor_stale', 'ok')),
    classified_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    err_c         DOUBLE PRECISION,   -- signed: sp − measured (+ = too cold)
    t_amb_c       DOUBLE PRECISION,
    sp_c          DOUBLE PRECISION,
    p_avg         DOUBLE PRECISION,
    note          TEXT,               -- human-readable reason for the chip
    fit_note      TEXT,               -- last rejected-fit reason (nullable)
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DO $$ BEGIN
    ALTER TABLE brooder_ambient_log
        ADD COLUMN IF NOT EXISTS env_class VARCHAR(16);
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '125: ambient_log.env_class skip: %', SQLERRM;
END $$;

-- ─── seed initial models (only when the zone has no current model) ──
INSERT INTO brooder_zone_model
    (zone_id, a_pct, b_pct_per_c, r2, n, source, is_current, fit_at, note)
SELECT v.zone_id, v.a_pct, v.b_pct_per_c, NULL, NULL, 'initial', TRUE, NOW(),
       v.note
FROM (VALUES
    (49, 26.4::double precision, 8.9::double precision,
     'Hồi quy 2 tháng dữ liệu thật (05/12) — seed ban đầu cho FF'),
    (50, 34.8::double precision, 6.1::double precision,
     'Hồi quy 2 tháng dữ liệu thật (05/12) — seed ban đầu cho FF')
) AS v(zone_id, a_pct, b_pct_per_c, note)
WHERE EXISTS (SELECT 1 FROM brooder_zones z WHERE z.id = v.zone_id)
  AND NOT EXISTS (SELECT 1 FROM brooder_zone_model m
                  WHERE m.zone_id = v.zone_id AND m.is_current);

DO $$ BEGIN
    RAISE NOTICE '=== Script 125: zone_model + env_state + ambient_log.env_class ===';
    RAISE NOTICE '125: models current = %',
        (SELECT count(*) FROM brooder_zone_model WHERE is_current);
END $$;

COMMIT;
