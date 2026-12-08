-- 128_power_history_thermal_source.sql
-- Date: 2026-12-07
-- Purpose: Extend brooder_power_history.source CHECK constraint to allow
--          'thermal', 'test_mode' and 'emergency_stop' — the labels the S-series
--          controllers have been writing since 126_thermal.sql
--          (brooder_service.py dispatch: source='thermal' / 'test_mode',
--          plus the Test Mode audit sites ~L6886/L6908).
--
--          Without these values every THERMAL and TEST audit INSERT raised
--          CheckViolation, was swallowed by _record_power_change()'s
--          try/except at DEBUG level — the same silent-fail trap that bit
--          boost (088), standby (089), pid_heartbeat (093) and plus_time
--          (094). Live evidence 2026-12-07: since the 06/12 zone cleanup
--          the table holds ONLY mode_change (9256) + boost (6) rows.
--
--          126_thermal.sql introduced the new controller without extending
--          this constraint — this migration restores the convention every
--          previous source followed (087/088/089/093/094/095...).
--
--          Idempotent: drops + recreates the constraint unconditionally.
--          Run via: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/128_power_history_thermal_source.sql

BEGIN;

DO $$ BEGIN
    ALTER TABLE brooder_power_history
        DROP CONSTRAINT brooder_power_history_source_check;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '128: constraint drop skipped (%)', SQLERRM;
END $$;

DO $$ BEGIN
    ALTER TABLE brooder_power_history
        ADD CONSTRAINT brooder_power_history_source_check
        CHECK (source IN (
            'pid',
            'setpoint_change',
            'mode_change',
            'manual_override',
            'heater_setpoint_change',
            'heater_mode_change',
            'cmd_ack',
            'cmd_ack_timeout',
            -- 2026-09-27: one-shot preheat boost (sấy trấu)
            'boost',
            -- 2026-09-28: persistent low-power standby (chờ gà)
            'standby',
            -- 2026-09-28: PID heartbeat (output % unchanged)
            'pid_heartbeat',
            -- 2026-09-29: PLUS TIME mode
            'plus_time',
            -- manifest observer ownership
            'manifest',
            -- 2026-12-07: THERMAL unified controller (S-series, 126)
            'thermal',
            -- 2026-12-07: manual test mode (fixed %, timed)
            'test_mode',
            -- 2026-12-07: S4 estop latch rows (brooder_service L4781,
            -- L6124 cmd_ack_tracker, L6159 activate) — found by the
            -- guard test while writing this migration
            'emergency_stop',
            -- 2026-12-07: keepalive cmd source (today only lands in
            -- brooder_actuator_log.mode since F9, but the guard test
            -- requires every written label to be CHECK-allowed)
            'keepalive'
        ));
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '128: constraint add failed (%)', SQLERRM;
END $$;

DO $$ BEGIN
    RAISE NOTICE '=== Script 128: brooder_power_history source extended '
                 '(thermal, test_mode) ===';
END $$;

COMMIT;
