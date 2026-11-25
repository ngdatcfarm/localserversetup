-- 101_manifest_observer.sql
-- Date: 2026-10-01
-- Purpose: observer tuning weights + the anchor's observed heat rate.
--
--          The offline estimator (migration 099) measured P* by regressing
--          dT/dt = G·P - L over sliding windows of recorded history. On
--          zone 49 that returned 79%; driving the zone there pushed it to
--          33.4 °C against a 32.4 setpoint. The operator trimmed by hand
--          and settled on ~52%, which held ±0.2 °C. The regression was
--          wrong by 27 points because its slope averaged over windows
--          mixing day with night and PLUS TIME with MANIFEST — different
--          regimes, so the fitted slope described none of them.
--
--          This migration supports its replacement: an observer that walks
--          the anchor toward the balance point using observed temperature
--          error, which is the operator's hand-trimming loop closed on
--          itself (see src/iot/manifest_observer.py).
--
--          Idempotent: ADD COLUMN IF NOT EXISTS throughout.
--          Run via: python run_all_new_migrations.py

BEGIN;

-- ── observer weights ───────────────────────────────────────────────────
-- Defaults mirror MANIFEST_TUNING_DEFAULTS in brooder_service.py.
DO $$
DECLARE
    col text;
    spec text;
BEGIN
    FOREACH spec IN ARRAY ARRAY[
        'obs_ki_pct_per_c_min:double precision:0.5',
        'obs_max_step_pct:double precision:2.0',
        'obs_deadband_c:double precision:0.15',
        'obs_window_min:double precision:15.0',
        'obs_max_dev_c:double precision:1.5'
    ] LOOP
        col := split_part(spec, ':', 1);
        EXECUTE format(
            'ALTER TABLE brooder_manifest_tuning ADD COLUMN IF NOT EXISTS %I %s',
            col, split_part(spec, ':', 2)
        );
        -- Backfill NULLs without clobbering an operator's existing value.
        EXECUTE format(
            'UPDATE brooder_manifest_tuning SET %I = %s WHERE %I IS NULL',
            col, split_part(spec, ':', 3), col
        );
    END LOOP;
END $$;

COMMENT ON COLUMN brooder_manifest_tuning.obs_ki_pct_per_c_min IS
    'Observer integral gain: anchor += ki * (setpoint - temp) * minutes. '
    '0 disables automatic anchor tuning entirely.';

COMMENT ON COLUMN brooder_manifest_tuning.obs_max_step_pct IS
    'Hard cap on how far one observer cycle may move the anchor, '
    'regardless of gain. The safety rail on the anchor.';

COMMENT ON COLUMN brooder_manifest_tuning.obs_deadband_c IS
    'Inside this band around setpoint the observer holds the anchor and '
    'stops moving it.';

-- ── observed heat rate on the anchor row ───────────────────────────────
-- Why this exists: d_rate_c_min is the evidence behind the anchor. A zone
-- sitting still (rate ~0) is the observer saying the anchor is right; a
-- zone still climbing at 0.3 °C/min is it saying the anchor is too high.
-- The UI shows it so the operator can see the observer's reasoning rather
-- than just its output.
DO $$
BEGIN
    ALTER TABLE brooder_zone_anchor
        ADD COLUMN IF NOT EXISTS d_rate_c_min DOUBLE PRECISION;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '101: anchor rate column add failed (%)', SQLERRM;
END $$;

COMMENT ON COLUMN brooder_zone_anchor.d_rate_c_min IS
    'Most recent observed dT/dt in °C/min, from a least-squares fit over the '
    'observer window. ~0 means the anchor is holding.';

DO $$
BEGIN
    RAISE NOTICE '=== Script 101: MANIFEST observer weights + anchor rate ===';
END $$;

COMMIT;