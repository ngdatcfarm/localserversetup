-- 135_plans_hw_steps.sql
-- Date: 2026-12-09
-- Purpose: Mindmap Kế hoạch — việc phần cứng tự thi công theo mốc dây chuyền.
--
--          plan_tasks.hw_work = TRUE → task có chuỗi 5 mốc:
--            mua_vl → thi_cong → flash → lap → nghiem_thu
--          hw_step = mốc ĐANG LÀM (các mốc trước ngầm hiểu đã xong);
--          NULL + hw_work = chưa bắt đầu. Qua hết nghiem_thu → status done.
--          Task thường (không hw_work) giữ nguyên mô hình open/done/skipped.
--
--          Chạy: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/135_plans_hw_steps.sql

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'plan_tasks' AND column_name = 'hw_work') THEN
        ALTER TABLE plan_tasks ADD COLUMN hw_work BOOLEAN NOT NULL DEFAULT FALSE;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'plan_tasks' AND column_name = 'hw_step') THEN
        ALTER TABLE plan_tasks ADD COLUMN hw_step VARCHAR(20)
            CHECK (hw_step IN ('mua_vl','thi_cong','flash','lap','nghiem_thu'));
    END IF;
END $$;

-- Mark các việc hardware đang mở (idempotent theo title)
UPDATE plan_tasks SET hw_work = TRUE, hw_step = CASE title
    WHEN N'Flash USB esp-bat8 khi board về'       THEN 'mua_vl'
    WHEN N'Test cắt điện 24V thật + build receiver' THEN 'mua_vl'
    ELSE 'flash'
END
WHERE title IN (
    N'Flash FW 1.0.3 (resend 60s) cho esp-7999',
    N'Flash USB esp-bat8 khi board về',
    N'Test cắt điện 24V thật + build receiver'
) AND (hw_work IS FALSE OR hw_work IS NULL);

COMMIT;
