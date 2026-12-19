-- 140_thermal_experience_wean.sql
-- Date: 2026-12-16
-- Purpose: two operator asks on the THERMAL path:
--
--   1) "Kinh nghiệm" survives restart. The adaptive-FF baseline the law
--      learns while a zone has NO fitted model (p_ff self-anchored +
--      integral migration, Phase 1) lives only in the ThermalController's
--      RAM today — a restart re-anchors from scratch. brooder_heater_thermal_state
--      persists per-heater (p_ff_adaptive, integral_pct), kept SEPARATE so
--      restore cannot double-count (re-anchoring p_ff on the TOTAL output
--      would bake the migrated I in twice → transient overshoot on live
--      chicks). Read once at startup, like brooder_zone_override_state
--      (127). A zone with a fresh fitted model always wins — the row is
--      then ignored.
--
--   2) Cai nhiệt (weaning): ramp every heater of a zone DOWN from its
--      current level at a fixed %/min to 0% and HOLD until the operator
--      resumes — same machinery as standby (controller stays state-synced
--      so resume is bumpless, p_ff experience preserved). Persisted as
--      kind='wean' in brooder_zone_override_state (power_pct = starting
--      level, note carries the rate) so a restart mid-ramp RESUMES the
--      weaning intent instead of silently reverting to full PID heat
--      (the S4 "chết im lặng" rule).
--
-- Idempotent. Run via: python run_all_new_migrations.py
--   or: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/140_thermal_experience_wean.sql

BEGIN;

-- ============================================================
-- 1. brooder_heater_thermal_state — per-heater adaptive FF memory
-- ============================================================
CREATE TABLE IF NOT EXISTS brooder_heater_thermal_state (
    heater_id       INTEGER PRIMARY KEY
                            REFERENCES brooder_heaters(id) ON DELETE CASCADE,
    -- Provisional (adaptive) feed-forward baseline, % duty.
    p_ff_adaptive   DOUBLE PRECISION,
    -- Integral at save time, % — kept separate from p_ff so restart
    -- cannot double-count (see header note 1).
    integral_pct    DOUBLE PRECISION,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DO $$ BEGIN
    RAISE NOTICE '140: brooder_heater_thermal_state ready';
END $$;

-- ============================================================
-- 2. brooder_zone_override_state: allow kind='wean'
-- ============================================================
DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'brooder_zone_override_state_kind_check'
    ) THEN
        ALTER TABLE brooder_zone_override_state
            DROP CONSTRAINT brooder_zone_override_state_kind_check;
    END IF;
    ALTER TABLE brooder_zone_override_state
        ADD CONSTRAINT brooder_zone_override_state_kind_check
        CHECK (kind IN ('boost', 'standby', 'test_mode', 'emergency_stop',
                        'wean'));
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '140: override kind CHECK skip: %', SQLERRM;
END $$;

DO $$ BEGIN
    RAISE NOTICE '=== Script 140: heater_thermal_state + wean kind ===';
END $$;

COMMIT;
