-- 110_dimmer_ramp_and_presets.sql
-- Date: 2026-10-12
-- Purpose: (a) give every dimmer schedule block a START percentage so a
--          block can ramp as well as hold, (b) allow 'ramp' as a
--          dimmer_power_history.source, (c) add reusable schedule presets.
--
-- Why ramps live in the same row rather than as a new 'ramp' concept:
-- a block already had exactly one number (`brightness_pct`) and it stayed
-- that number for the whole [start, end). Making it two endpoints means a
-- hold is just the case from == to. There is no parallel 'ramp' table and
-- no second code path for the dispatcher and the UI to disagree about —
-- which is the entire failure mode this file is shaped around.
--
-- Ordering constraint, non-negotiable: the 'ramp' value must be ACCEPTED
-- by the CHECK constraint before the dispatcher starts emitting it. That
-- is exactly the migration-088 failure — a writer producing a value the
-- schema rejects, so the audit trail disappears silently instead of
-- erroring. Both the column and the CHECK land in section (b) below,
-- before any code that writes either.
--
-- Idempotent: skips silently if anything already exists.

BEGIN;

-- (a) Start of the block.
--
-- The whole thing must be ONE DO block inside ONE transaction. If ADD
-- COLUMN succeeded and then ADD CONSTRAINT hit a name collision, the
-- exception would swallow it and the table would be left half-migrated —
-- a column with no constraint on a table that already had rows.
--
-- The UPDATE runs BEFORE SET NOT NULL so every existing row gets
-- from_pct = brightness_pct, i.e. every block authored before this
-- migration stays a hold and the barns do not change behaviour at the
-- moment it deploys.
DO $$ BEGIN
    ALTER TABLE dimmer_schedules
        ADD COLUMN IF NOT EXISTS from_pct SMALLINT;
    UPDATE dimmer_schedules SET from_pct = brightness_pct WHERE from_pct IS NULL;
    ALTER TABLE dimmer_schedules
        ALTER COLUMN from_pct SET NOT NULL;
    ALTER TABLE dimmer_schedules
        ADD CONSTRAINT dimmer_schedules_from_pct CHECK (from_pct BETWEEN 0 AND 100);
    RAISE NOTICE '110: dimmer_schedules.from_pct ready';
EXCEPTION WHEN duplicate_object OR duplicate_table THEN
    RAISE NOTICE '110: from_pct already present, skipping';
END $$;

-- (b) 'ramp' must be allowed as a history source BEFORE the dispatcher
--     can emit one. Drop-then-add rather than a bare ADD so re-running
--     this migration is a no-op instead of duplicate_object.
DO $$ BEGIN
    ALTER TABLE dimmer_power_history DROP CONSTRAINT IF EXISTS dimmer_power_history_source_check;
    ALTER TABLE dimmer_power_history
        ADD CONSTRAINT dimmer_power_history_source_check CHECK (source IN
            ('schedule','reconnect','manual','failsafe_boot','failsafe_lost',
             'command','ack_timeout','ramp'));
    RAISE NOTICE '110: source CHECK accepts ramp';
EXCEPTION WHEN duplicate_object THEN
    RAISE NOTICE '110: source CHECK already accepts ramp';
END $$;

-- (c) Reusable schedule shapes.
--
-- `blocks` is jsonb holding the SAME shape the schedule endpoint accepts.
-- No child table: a preset is a snapshot of a block list, and a child
-- table would duplicate every validate/overlap rule that already exists
-- and create a second place for the two to drift apart. The CHECK keeps
-- it an array so a null or an object can never get in.
DO $$ BEGIN
    CREATE TABLE IF NOT EXISTS dimmer_schedule_presets (
        id          SERIAL PRIMARY KEY,
        name        VARCHAR(80)  NOT NULL UNIQUE,
        description VARCHAR(300),
        blocks      JSONB        NOT NULL DEFAULT '[]'::jsonb,
        is_active   BOOLEAN      NOT NULL DEFAULT TRUE,
        created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
        CONSTRAINT dimmer_schedule_presets_blocks_array
            CHECK (jsonb_typeof(blocks) = 'array')
    );
    RAISE NOTICE '110: dimmer_schedule_presets created';
EXCEPTION WHEN duplicate_table THEN
    RAISE NOTICE '110: dimmer_schedule_presets already exists, skipping';
END $$;

COMMIT;