-- 109_dimmer_firmware_101.sql
--
-- Retag the dimmer_brain firmware as 1.0.1.
--
-- The 1.0.0 row seeded by 108 was a placeholder: no board was ever
-- flashed with it, so there is nothing to preserve and no OTA target to
-- keep. Renaming the row in place is honest — "the release is 1.0.1" —
-- where inserting a second row would imply a 1.0.0 that shipped.
--
-- What changed in the firmware, and why the server had to change too:
--   - PWM 20 kHz -> 4 kHz. The D4184 is gate-resistor driven, not pin
--     driven; 20 kHz bought nothing and cost switching loss and EMI.
--   - The FS_LOST transition no longer waits 30s before applying the
--     failsafe. Cause was an off-by-one-interval in the reapply guard,
--     not a millis() overflow — unsigned subtraction is wrap-safe.
--   - connectMqtt() no longer resets lastCmdAtMs. Broker liveness is
--     not evidence the server still has an opinion.
--   - Blocking 15s connectWiFi() removed; WiFi.begin() runs once and
--     setAutoReconnect owns it.
--   - applyPct(FAILSAFE_PCT) moved to immediately after ledcAttach.
--     The old pinMode/digitalWrite(HIGH)-before-ledcAttach order was
--     itself overwritten by ledcAttach, giving a dark window during
--     BH1750 init.
--
-- The important one is not in this file at all: 1.0.0 paired a
-- 120s dead-man's switch with a server that only published ON CHANGE.
-- Any schedule holding one value for more than two minutes therefore
-- drove the device into its 90% failsafe mid-block. dimmer_service.py
-- now re-publishes every RESEND_INTERVAL_S (60) seconds. Firmware and
-- server are a pair; downgrading either breaks the contract.

BEGIN;

UPDATE firmwares
   SET version   = '1.0.1',
       changelog = 'PWM 4 kHz (D4184 is gate-resistor driven, not pin driven); '
                || 'FS_LOST applies immediately instead of after 30s '
                || '(off-by-one-interval, not millis() overflow); broker '
                || 'reconnect no longer grants 120s of trust; non-blocking '
                || 'WiFi; applyPct(FAILSAFE_PCT) immediately after ledcAttach. '
                || 'REQUIRES server-side RESEND_INTERVAL_S=60 — the previous '
                || 'change-only dispatch walked any flat schedule into the '
                || '90% failsafe.'
 WHERE device_type_code = 'dimmer_brain'
   AND version         = '1.0.0';

COMMIT;