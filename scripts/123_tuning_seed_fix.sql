-- 123_tuning_seed_fix.sql
-- Date: 2026-12-06
-- Purpose: S1 (sửa nền) — reconcile the two singleton tuning tables with
--          the Python defaults and apply the F2/F6/F7 fixes.
--
--          F2: brooder_plus_time_tuning.min_step_pct — the 12% promote floor
--              (applied AFTER the slew cap in the old code) quantized every
--              micro-move into a ±12% slam: the controller could never hold
--              a middle power. New default 1.5; the in-code promote/cap
--              order is swapped. Rows still sitting at >=10 are seed-era
--              values, not deliberate tuning — a hand-picked value would be
--              below the quantum. Guard: WHERE min_step_pct >= 10.
--
--          F6: brooder_manifest_tuning gains t_over_release_c (over-temp
--              latch hysteresis — ManifestController has accepted this
--              constructor arg since day one, but the tuning row never
--              carried it, so it was invisible to the UI and the DB).
--
--          F7: the runtime seed INSERT in load_*_tuning_from_db was
--              syntactically invalid (`INSERT INTO t (id, k=v, ...)`) and
--              always raised into an except — so a fresh install never got
--              a row and Python fell back to module defaults. This script
--              ensures EVERY MANIFEST_TUNING_DEFAULTS key exists as a
--              column with a non-NULL value so the fixed Python seed
--              (INSERT ... ON CONFLICT DO NOTHING) can't half-fail, and
--              reconciles known seed-vs-code drift on the old values only
--              (never clobbers an operator's different number).
--
-- Idempotent. Run via: python run_all_new_migrations.py
--   or: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/123_tuning_seed_fix.sql

BEGIN;

-- ── F2: lower the plus-time min_step floor ─────────────────────────────
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM brooder_plus_time_tuning
               WHERE id = 1 AND min_step_pct >= 10) THEN
        UPDATE brooder_plus_time_tuning
           SET min_step_pct = 1.5,
               updated_at   = NOW(),
               updated_by   = 'migration123:F2'
         WHERE id = 1 AND min_step_pct >= 10;
        RAISE NOTICE '123: plus_time min_step_pct % -> 1.5',
            (SELECT min_step_pct FROM brooder_plus_time_tuning WHERE id = 1);
    END IF;
END $$;

-- ── F6: over-temp latch release on the manifest row ────────────────────
DO $$ BEGIN
    ALTER TABLE brooder_manifest_tuning
        ADD COLUMN IF NOT EXISTS t_over_release_c DOUBLE PRECISION;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '123: t_over_release_c add failed (%)', SQLERRM;
END $$;

UPDATE brooder_manifest_tuning
   SET t_over_release_c = 0.3
 WHERE t_over_release_c IS NULL;

-- ── F7: guarantee every Python-default key exists + is NOT NULL ────────
-- brooder_plus_time_tuning: keys were added across 095/096/097/098; the
-- min_step_pct column carries DB default 6.0 while Python seeds 1.5 —
-- align the column default too so a seed-less row isn't a surprise.
DO $$ BEGIN
    ALTER TABLE brooder_plus_time_tuning
        ALTER COLUMN min_step_pct SET DEFAULT 1.5;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '123: min_step_pct default align failed (%)', SQLERRM;
END $$;

-- brooder_manifest_tuning: the observer columns (101) are nullable —
-- backfill NULLs with the current Python defaults so
-- {k: float(v) for ... in dict(row)} never sees None.
DO $$
DECLARE
    spec text;
    col  text;
    val  text;
BEGIN
    FOREACH spec IN ARRAY ARRAY[
        'obs_ki_pct_per_c_min:1.0',
        'obs_max_step_pct:3.0',
        'obs_deadband_c:0.15',
        'obs_window_min:15.0',
        'obs_max_dev_c:1.5',
        'kp_far:40.0',
        'amb_gain_pct_per_c:0.0'
    ] LOOP
        col := split_part(spec, ':', 1);
        val := split_part(spec, ':', 2);
        EXECUTE format(
            'ALTER TABLE brooder_manifest_tuning ADD COLUMN IF NOT EXISTS %I DOUBLE PRECISION',
            col
        );
        EXECUTE format(
            'UPDATE brooder_manifest_tuning SET %I = %s WHERE id = 1 AND %I IS NULL',
            col, val, col
        );
    END LOOP;
END $$;

-- ── F7: reconcile known seed-vs-code drift, guarded on the OLD values ──
-- Only rows still holding the historical seed numbers move; anything else
-- is treated as deliberate operator tuning and stays untouched.
--   deadband_c: first 100-seed shipped 0.12, Python default is 0.15
UPDATE brooder_manifest_tuning
   SET deadband_c = 0.15,
       updated_by = COALESCE(updated_by, '') || '|123:drift',
       updated_at = NOW()
 WHERE id = 1 AND deadband_c = 0.12;

--   obs_ki_pct_per_c_min: 101 seeded 0.5, doubled to 1.0 in code on
--   2026-10-02 (anchor needed ~80 min to close a 19% gap at 0.5).
UPDATE brooder_manifest_tuning
   SET obs_ki_pct_per_c_min = 1.0,
       updated_by = COALESCE(updated_by, '') || '|123:drift',
       updated_at = NOW()
 WHERE id = 1 AND obs_ki_pct_per_c_min = 0.5;

--   obs_max_step_pct: 101 seeded 2.0, raised to 3.0 with the ki doubling.
UPDATE brooder_manifest_tuning
   SET obs_max_step_pct = 3.0,
       updated_by = COALESCE(updated_by, '') || '|123:drift',
       updated_at = NOW()
 WHERE id = 1 AND obs_max_step_pct = 2.0;

DO $$ BEGIN
    RAISE NOTICE '=== Script 123: tuning seed fix (F2/F6/F7) done ===';
END $$;

COMMIT;
