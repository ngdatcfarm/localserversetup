-- 134_plans.sql
-- Date: 2026-12-09
-- Purpose: Sổ Kế hoạch trang trại — hệ thống hóa các luồng R&D/vận hành đang
--          phân tán (đèn, bat-8, watchdog, med-doser, SOP úm, kế toán...).
--
--          3 bảng:
--            plan_projects      — dự án/luồng: lane (now/next/later) trả lời
--                                 "làm gì trước", next_action + waiting_on
--                                 chém đống rối thành 1 bước + blocker.
--            plan_tasks         — đầu việc thuộc dự án (hoặc độc lập),
--                                 mô hình done/skip mượn vaccine_schedules.
--            plan_project_barns — ma trận rollout trại × dự án ("áp dụng vào
--                                 tất cả các barn còn lại").
--
--          Seed idempotent theo `key` — DO NOTHING, không ghi đè sửa đổi.
--          Chạy: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/134_plans.sql

BEGIN;

CREATE TABLE IF NOT EXISTS plan_projects (
    id            SERIAL PRIMARY KEY,
    key           VARCHAR(60) UNIQUE,              -- seed anchor; hand-created rows NULL
    title         VARCHAR(200) NOT NULL,
    category      VARCHAR(20) NOT NULL DEFAULT 'other'
                  CHECK (category IN ('hardware','software','husbandry','finance','other')),
    stage         VARCHAR(20) NOT NULL DEFAULT 'idea'
                  CHECK (stage IN ('idea','design','prototype','pilot','rollout','paused','done')),
    lane          VARCHAR(10) NOT NULL DEFAULT 'later'
                  CHECK (lane IN ('now','next','later')),
    next_action   TEXT,                            -- BƯỚC KẾ TIẾP cụ thể (1 câu)
    waiting_on    TEXT,                            -- blocker — NULL nếu không chờ gì
    notes         TEXT,
    track_rollout BOOLEAN NOT NULL DEFAULT FALSE,  -- có ma trận trại × dự án
    done_at       TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS plan_tasks (
    id          SERIAL PRIMARY KEY,
    project_id  INT REFERENCES plan_projects(id) ON DELETE CASCADE,
    title       VARCHAR(300) NOT NULL,
    due_date    DATE,
    status      VARCHAR(10) NOT NULL DEFAULT 'open'
                CHECK (status IN ('open','done','skipped')),
    skip_reason TEXT,
    done_at     TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_plan_tasks_project ON plan_tasks(project_id);
CREATE INDEX IF NOT EXISTS idx_plan_tasks_due ON plan_tasks(due_date) WHERE status = 'open';

CREATE TABLE IF NOT EXISTS plan_project_barns (
    project_id  INT REFERENCES plan_projects(id) ON DELETE CASCADE,
    barn_id     VARCHAR(50) REFERENCES barns(id) ON DELETE CASCADE,
    applied     BOOLEAN NOT NULL DEFAULT FALSE,
    applied_at  TIMESTAMPTZ,
    note        TEXT,
    PRIMARY KEY (project_id, barn_id)
);

-- ── Seed 10 luồng đang mở (trạng thái thật tại 2026-12-09) ─────
INSERT INTO plan_projects
    (key, title, category, stage, lane, next_action, waiting_on, notes, track_rollout)
VALUES
 ('lighting', N'Hệ thống chiếu sáng', 'hardware', 'pilot', 'now',
  N'Cấu hình esp-7130 (Trại 9) — cài rồi nhưng 0 telemetry từ đầu',
  NULL,
  N'Rời rạc: esp32-7999 pilot barn-05 (FW 1.0.3 chưa flash, reconnect churn ~20'
  || N' phút chưa rõ nguyên nhân), esp32-7130 Trại 9 nằm không. SOP lịch chiếu'
  || N' sáng chưa viết. Dimmer 100% chỉ ≈ 5-8 lux — sáng chủ yếu theo thiên nhiên.',
  TRUE),
 ('death_count_sop', N'Quy trình đếm chết & ghi cám', 'husbandry', 'pilot', 'now',
  N'SOP hóa quy trình C20 (đếm từng con) thành văn bản, áp dụng đàn kế tiếp',
  NULL,
  N'C20 xác minh đếm chặt (53% ghi từng con vs C18 0/66 ghi lô). Lỗ API ghi nợ:'
  || N' chặn count=0 (không có dòng "0 chết"), enum DeathCause thiếu ''cull'','
  || N' cám phải chia cả cửa sổ ngày, không chỉ ngày có ghi.',
  TRUE),
 ('brooder_sop', N'Tiêu chuẩn hóa úm (SOP + nhân rộng)', 'husbandry', 'design', 'now',
  N'Viết SOP: nhiệt độ/zone úm theo ngày tuổi (bảng SETPOINT đã có trong app)',
  NULL,
  N'Chỉ 3 brooder (cả 3 barn-05), zone 49/50 đang chạy tay. Bẫy đã biết: anchor'
  || N' ratchet về 0, keepalive default 0 chưa sửa, manual_setpoint chưa clamp'
  || N' 34.6 ở mọi đường ghi.',
  TRUE),
 ('security_debt', N'Nợ kỹ thuật bảo mật', 'software', 'design', 'now',
  N'Đổi mật khẩu admin + quyết định số phận admin2 (id 4, chưa login từ 18/08)',
  NULL,
  N'S1-S4 đã sửa (665bc2f). Còn lại: allow_anonymous false + ACL mosquitto'
  || N' (restart rơi mọi ESP32 — cần chọn thời điểm), purge secret khỏi git'
  || N' history, firmware mutation routes chưa require_admin.',
  FALSE),
 ('pwr_watchdog', N'Giám sát mất điện 24V', 'hardware', 'pilot', 'next',
  N'Test cắt điện 24V thực tế → migration 116 (DB đang ghi FW 1.0.1)',
  NULL,
  N'TX v1.0.2 verified LAN (HB 10s, LOST×3). Receiver v1.0.0 xong phần mềm'
  || N' (type 73, migrations 113/114) — chưa build/flash hardware.',
  TRUE),
 ('bat_relay_8ch', N'Bat-8 Relay rollout', 'hardware', 'prototype', 'next',
  N'Flash USB v1.1.0 khi board về, ghép chuồng lồng bat 13-16',
  N'Board relay 8CH mới đang chờ về',
  N'Firmware + server xong toàn bộ (9cd0b0f → 3aef87b, cmd_ack/LWT/pairing-check).'
  || N' esp-18909 giữ nguyên hybrid cũ theo yêu cầu operator. Chỉ chờ hardware.',
  TRUE),
 ('accounting', N'Kế toán kho tầng 2-3', 'finance', 'pilot', 'next',
  N'Trả lời 7 câu hỏi nghiệp vụ (đơn vị bag/kg, nguồn sự thật, giá vốn...)',
  N'Operator trả lời 7 câu hỏi mở',
  N'Ledger + catalog + stocktake gđ3 một phần xong (f14e9bc). Còn: transfer'
  || N' reversal, export race, auto-deduct (cần ≥2 đàn stocktake sạch).',
  FALSE),
 ('med_doser', N'Máy cho thuốc tự động', 'hardware', 'design', 'later',
  N'Chốt 3 thông số: giờ lịch cho thuốc, mL stock/L nước, W motor đảo chiều',
  N'Duyệt kế hoạch + ROI (đã trình 21/11)',
  N'Thiết kế + ROI 900k (hoàn vốn 2-4 tháng) — xem med-doser-plan.'
  || N' Pilot dự kiến barn-05/đàn sau C20.',
  FALSE),
 ('barn_vision', N'Camera thị giác đàn (mèo + mật độ)', 'software', 'idea', 'later',
  N'Thử nhanh: bỏ filter person-only, thêm class 15 (cat) trong security_service.py',
  NULL,
  N'Mới bàn thiết kế 15/10, chưa code. Mật độ đo DIỆN TÍCH che, không đếm con.'
  || N' Chuẩn hóa độ sáng trước khi đo (nguồn báo động giả số 1).',
  FALSE),
 ('sensor_env', N'Telemetry môi trường toàn trại', 'hardware', 'idea', 'later',
  N'Lên phương án gắn cảm biến cho các trại còn lại (hiện chỉ barn-05 có)',
  NULL,
  N'Bài học so sánh đàn 26/10: không so được môi trường giữa các đàn vì trại'
  || N' khác trắng telemetry. dual_sht40 v1.0.4 đã sẵn đường OTA.',
  TRUE)
ON CONFLICT (key) DO NOTHING;

-- ── Seed việc (due tương đối theo CURRENT_DATE để không stale) ───
INSERT INTO plan_tasks (project_id, title, due_date, status)
SELECT p.id, t.title, CURRENT_DATE + t.due_in, 'open'
FROM (VALUES
  ('lighting',        N'Flash FW 1.0.3 (resend 60s) cho esp-7999', 7),
  ('lighting',        N'Điều tra reconnect churn ~20 phút của esp-7999', 14),
  ('death_count_sop', N'Sửa API chết: cho phép count=0 + enum cull', 10),
  ('brooder_sop',     N'Giữ anchor observer khỏi ratchet về 0 (z49/z50)', 14),
  ('security_debt',   N'Đổi mật khẩu admin + admin2', 2),
  ('security_debt',   N'Khoá route mutation firmware sau require_admin', 21),
  ('pwr_watchdog',    N'Test cắt điện 24V thật + build receiver', 14),
  ('bat_relay_8ch',   N'Flash USB esp-bat8 khi board về', 30),
  ('accounting',      N'Quyết định: transfer reversal làm hay bỏ', 21)
) AS t(key, title, due_in)
JOIN plan_projects p ON p.key = t.key
WHERE NOT EXISTS (SELECT 1 FROM plan_tasks x
                  WHERE x.project_id = p.id AND x.title = t.title);

-- ── Ma trận rollout: dự án track_rollout × trại thật (bỏ barn-test) ──
INSERT INTO plan_project_barns (project_id, barn_id, applied, applied_at)
SELECT p.id, b.id,
       CASE WHEN p.key = 'lighting' AND b.id = 'barn-05' THEN TRUE ELSE FALSE END,
       CASE WHEN p.key = 'lighting' AND b.id = 'barn-05' THEN NOW() ELSE NULL END
FROM plan_projects p
CROSS JOIN barns b
WHERE p.track_rollout AND b.id <> 'barn-test'
ON CONFLICT (project_id, barn_id) DO NOTHING;

COMMIT;
