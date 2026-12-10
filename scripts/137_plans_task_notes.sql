-- 137_plans_task_notes.sql
-- Date: 2026-12-10
-- Purpose: plan_tasks.notes — hướng dẫn "làm thế nào" gắn vào TỪNG VIỆC.
--
--          Dự án đã có notes; việc thì chỉ có title → hướng dẫn thao tác
--          (bước flash, bằng chứng churn, bẫy sau flash...) từng phải nằm
--          trong đầu operator / session Claude. Cột này gom về đúng việc,
--          mindmap hiện tooltip, modal chi tiết hiện dưới title.
--
--          Seed: 2 việc chiếu sáng (esp-7999) — nội dung tổng hợp từ
--          memory dimmer-session-churn 15/10 + dimmer-lost-command-silence.
--
--          Chạy: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/137_plans_task_notes.sql

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'plan_tasks' AND column_name = 'notes') THEN
        ALTER TABLE plan_tasks ADD COLUMN notes TEXT;
    END IF;
END $$;

-- ── Việc 2: Flash FW 1.0.3 cho esp-7999 ─────────────────────────────
UPDATE plan_tasks SET notes =
N'Hướng dẫn (nguồn: firmware/esp32_lux_dimmer/ — source đã là 1.0.3, bin KHÔNG nằm git vì gitignore → compile lại):' || chr(10) ||
N'1. Kiểm tra commit Windows trước khi compile (15/10 từng fail "paging file too small", claude.exe ~22GB).' || chr(10) ||
N'2. Compile arduino-cli esp32:esp32:esp32 → flash USB (board ở barn-05, 192.168.1.103).' || chr(10) ||
N'   1.0.3 gồm 3 fix: subscribe return được check; MQTT_SESSION_STALE_MS=100s tự cắt session half-open; publish fail chỉ drop khi packet vừa buffer. Kèm CMD_TIMEOUT_MS=300s (gộp 1 lần flash).' || chr(10) ||
N'3. Verify sau flash: heartbeat báo firmware_version=1.0.3; failsafe chỉ fire khi im lặng >300s (không phải 120s cũ).' || chr(10) ||
N'4. BẪY: broker log "New client connected" lặp đúng ~100s sau flash = server ngừng publish cho device (bug server hình mới), KHÔNG phải regression firmware — đừng revert oan.' || chr(10) ||
N'5. Cập nhật row firmwares dimmer_brain (DB đang ghi 1.0.1 — chưa từng chạy đúng); nhớ demote mother cũ trước (idx_firmwares_mother_type là unique partial).' || chr(10) ||
N'6. Bấm "Xong bước này" (advance: flash→lap→nghiem_thu) khi đàn C-next đi qua 1 chu kỳ úm không failsafe oan.'
WHERE title = N'Flash FW 1.0.3 (resend 60s) cho esp-7999' AND notes IS NULL;

-- ── Việc 1: Điều tra reconnect churn ~20 phút ────────────────────────
UPDATE plan_tasks SET notes =
N'Bằng chứng 15/10 (KHÔNG bịa cơ chế — 3 bug firmware dưới KHÔNG giải thích được churn, chúng xảy ra ở mọi pct):' || chr(10) ||
N'- docker logs cfarm-mqtt --since 8h | grep esp32-7999 → 24 connected / 21 closed by client / 3 exceeded timeout — rơi mỗi ~20 phút.' || chr(10) ||
N'- Sau CONNACK KHÔNG có "Received SUBSCRIBE" → board reconnect mà không subscribe, publish cfarm/esp32-7999/cmd rơi xuống đất.' || chr(10) ||
N'- Server ĐÃ loại trừ: mosquitto_sub thấy publish đủ mỗi 60.0s (seq đứng, 0 gap >90s). Uptime board liên tục (không reboot).' || chr(10) ||
N'- Failsafe rows = artifact của reconnect (connectMqtt() để lastCmdAtMs cũ + set FS_BOOT), created_at là lúc báo về chứ không phải lúc latch. Enrichment 0%→failsafe = 26x, cơ chế chưa giải thích được.' || chr(10) ||
N'Tiến hành:' || chr(10) ||
N'1. Flash 1.0.3 TRƯỚC (việc kia) — nếu churn biến mất thì 3 bug trên là thủ phạm, đóng việc.' || chr(10) ||
N'2. Nếu còn churn: chạy song song 24h — (a) mosquitto_sub -v log timestamps, (b) broker log đối chiếu giờ rơi.' || chr(10) ||
N'3. Giả thuyết cần đo (chưa loại trừ): DHCP lease ~20 phút trên router (renew làm gãy TCP), RSSI rơi định kỳ, WiFi band-steering. So giờ rơi với lease time router.' || chr(10) ||
N'4. Kết luận ghi vào notes việc này + dimmer notes dự án; chỉ rollout trại kế tiếp khi churn rõ nguyên nhân.'
WHERE title = N'Điều tra reconnect churn ~20 phút của esp-7999' AND notes IS NULL;

COMMIT;
