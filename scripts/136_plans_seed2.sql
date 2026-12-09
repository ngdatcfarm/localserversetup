-- 136_plans_seed2.sql
-- Date: 2026-12-09
-- Purpose: Sổ Kế hoạch — bổ sung 5 luồng còn thiếu (đối chiếu memory research
--          09/12): bug code brooder, verify OTA hardware thật, nợ Guardian,
--          EV-Sensor ngoài trời, quyết định PLUS TIME.
--
--          3 dự án MỚI: ota_verify, ev_sensor, ops_debt.
--          4 việc mới gắn vào brooder_sop (bug code chưa sửa).
--
--          Chạy: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/136_plans_seed2.sql

BEGIN;

INSERT INTO plan_projects
    (key, title, category, stage, lane, next_action, waiting_on, notes, track_rollout)
VALUES
 ('ota_verify', N'Kiểm chứng OTA end-to-end trên máy thật', 'software', 'pilot', 'next',
  N'Bắn OTA từ dashboard → xác nhận device lên đúng version mới',
  NULL,
  N'Chuỗi OTA vừa sửa chết từ đầu (18dab74: /cmd topic + URL tuyệt đối), '
  || N'dual_sht40 v1.0.4 (b272ff0), brooder v2.1.0 (1458db6) — mới xong ở mức '
  || N'code + bin (bin gitignore). Chưa có ca bắn OTA thật nào được xác nhận '
  || N'lên đúng version trên thiết bị đang chạy.',
  FALSE),
 ('ev_sensor', N'EV-Sensor — nhiệt độ ngoài trời cho MANIFEST', 'hardware', 'design', 'next',
  N'Viết firmware ESP (server + DB đã xong từ 02/10)',
  NULL,
  N'T_ambient ĐỘC LẬP cho đường MANIFEST của brooder — khác sensor_env (phủ '
  || N'telemetry các trại). Started 02/10: server + DB xong, firmware chưa viết.',
  FALSE),
 ('ops_debt', N'Nợ vận hành Guardian', 'software', 'design', 'later',
  N'Sửa restart_service (thiếu env + pre-flight) — điểm đau nhất khi dev',
  NULL,
  N'Deferred từ review 18/11 (4cb9bb1): tunnel bị restart liên đới mỗi lần '
  || N'respawn service, GRACE_PERIOD dead code.',
  FALSE)
ON CONFLICT (key) DO NOTHING;

-- ── Việc mới (due tương đối, idempotent theo title) ─────────────
INSERT INTO plan_tasks (project_id, title, due_date, status)
SELECT p.id, t.title, CURRENT_DATE + t.due_in, 'open'
FROM (VALUES
  ('brooder_sop', N'Sửa keepalive Heater: check is None nhưng default 0', 7),
  ('brooder_sop', N'Clamp manual_setpoint ≤ 34.6 ở MỌI đường ghi', 10),
  ('brooder_sop', N'Sửa seed tuning SQL (kp=14.0 sai → tuning mất sau restart)', 7),
  ('brooder_sop', N'Quyết định: bỏ hay giữ PLUS TIME (đang là API theater)', 14),
  ('ota_verify',  N'Bắn OTA v1.0.4 (dual_sht40) + xác nhận version thật', 7),
  ('ev_sensor',   N'Firmware ESP + gắn thử cùng node brooder barn-05', 30),
  ('ops_debt',    N'Sửa restart_service: env + pre-flight khi respawn', 21),
  ('ops_debt',    N'Chặn tunnel bị restart liên đới + quyết GRACE_PERIOD', 30)
) AS t(key, title, due_in)
JOIN plan_projects p ON p.key = t.key
WHERE NOT EXISTS (SELECT 1 FROM plan_tasks x
                  WHERE x.project_id = p.id AND x.title = t.title);

COMMIT;
