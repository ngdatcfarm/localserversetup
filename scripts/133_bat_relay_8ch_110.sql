-- 133_bat_relay_8ch_110.sql
-- Date: 2026-12-08
-- Purpose: bat_relay_8ch v1.1.0 — per-channel ON-cap watchdog.
--
--          Logic "2 kênh cùng bật = 1 bạt" KHÔNG nằm trong firmware vì
--          pairing là cấu hình tự do trong bảng bats (số liệu thật:
--          bat 15 → kênh 7,8; bat 16 → kênh 5,6 — chéo nhau). Firmware
--          chỉ giữ bất biến dumb: relay bạt tĩnh = OFF, nên ON vượt trần
--          thời gian luôn là bất thường → tắt + /status source
--          "fw_watchdog" + /diagnostic relay_watchdog_off.
--
--          Trần bật qua generate_child_firmware: (MAX bats.timeout_seconds
--          của device + 60s) * 1000 — bat 13-16 timeout 45s → cap 105s.
--          Trường hợp "cả 2 kênh của cùng một bật cùng ON" server quét
--          từ relay_states trong heartbeat (_check_relay_pair_conflict).
--
--          Chạy: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/133_bat_relay_8ch_110.sql

BEGIN;

INSERT INTO firmwares (device_type_code, version, filename, file_size, checksum,
                       changelog, is_latest)
VALUES ('bat_relay_8ch', '1.1.0', 'bat_relay_8ch_1.1.0_esp32_bat_relay_8ch.ino.bin',
        1059520,
        'a528c0ceb0d259d4b7604217af4a85aefb523c842b1557a08c5327adaa8a30c0',
        'v1.1.0: ON-cap watchdog per kênh (RELAY_MAX_ON_MS generate-able — '
        || 'substitute theo MAX bats.timeout_seconds + 60s margin; 0 = tắt '
        || 'watchdog). Trip → forced OFF + /status source fw_watchdog + '
        || '/diagnostic relay_watchdog_off. Pairing KHÔNG ở firmware (cấu '
        || 'hình cặp kênh là tự do trong bảng bats) — both-ON do server '
        || 'quét từ heartbeat relay_states. Review fix: flushWatchdogEcho — '
        || '2 kênh cùng trip 1 tick không đè echo của nhau (bin rebuild).',
        TRUE)
ON CONFLICT (device_type_code, version) DO UPDATE SET
    filename = EXCLUDED.filename,
    file_size = EXCLUDED.file_size,
    checksum = EXCLUDED.checksum,
    changelog = EXCLUDED.changelog,
    is_latest = TRUE;

-- Demote bản cũ rồi mới promote (partial unique idx_firmwares_mother_type).
UPDATE firmwares SET is_latest = FALSE
 WHERE device_type_code = 'bat_relay_8ch' AND version <> '1.1.0' AND is_latest;
UPDATE firmwares SET is_mother = FALSE
 WHERE device_type_code = 'bat_relay_8ch' AND version <> '1.1.0' AND is_mother;
UPDATE firmwares SET is_mother = TRUE
 WHERE device_type_code = 'bat_relay_8ch' AND version = '1.1.0';

DO $$ BEGIN
    RAISE NOTICE '=== Script 133: bat_relay_8ch 1.1.0 ===';
    RAISE NOTICE 'mother=% latest=% rows=%',
        (SELECT version FROM firmwares WHERE device_type_code='bat_relay_8ch' AND is_mother),
        (SELECT version FROM firmwares WHERE device_type_code='bat_relay_8ch' AND is_latest),
        (SELECT count(*) FROM firmwares WHERE device_type_code='bat_relay_8ch');
END $$;

COMMIT;
