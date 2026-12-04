-- 121_brooder_zone_cleanup.sql — dọn zone rác + sửa unique index NULL-barn_id
--
-- Bối cảnh (nghiên cứu 04/12): GET /api/brooder/zones trả 147 zone, trong đó
-- 145 là rác wizard-test (4 nhóm tên trùng ×36, id 52→230). Root cause:
-- uq_brooder_zones_barn_name UNIQUE (barn_id, name) WHERE is_active — Postgres
-- coi NULL ≠ NULL nên không chặn được zone có barn_id NULL trùng tên.
-- 065 tạo index khi schema đã cho barn_id NULL; các lần wizard test tạo lại
-- không truyền barn_id → trùng tên thoải mái.
--
-- Quyết định operator 04/12: giữ đúng 2 zone thật 49 (ZoneA-WizardTest) và
-- 50 (ZoneB-WizardTest). Soft-delete phần còn lại (không xóa cứng —
-- brooder_power_history/zone_setpoint_history còn tham chiếu zone_id).
-- Heater của zone rác PHẢI deactive: HeaterController._load_heaters chỉ lọc
-- h.is_active chứ không join zone đang active (brooder_service.py:4003),
-- để lại là controller tiếp tục dispatch cho thiết bị ma.
--
-- Backup trước khi chạy: data/backups/brooder_*_garbage_2026-12-04.csv
DO $$
BEGIN
    -- 1) Soft-delete mọi zone ngoài 49/50
    UPDATE brooder_zones
       SET is_active = FALSE, enabled = FALSE, updated_at = NOW()
     WHERE id NOT IN (49, 50) AND is_active = TRUE;

    -- 2) Tắt heater gắn zone rác (kể cả soft-deleted ở trên)
    UPDATE brooder_heaters
       SET is_active = FALSE, enabled = FALSE, updated_at = NOW()
     WHERE zone_id NOT IN (49, 50) AND is_active = TRUE;

    -- 3) Index chống trùng NULL-safe: barn_id NULL coi như chuỗi rỗng.
    --    (Chạy SAU bước 1 để không va row rác đang active.)
    DROP INDEX IF EXISTS uq_brooder_zones_barn_name;
    CREATE UNIQUE INDEX uq_brooder_zones_barn_name
        ON brooder_zones (COALESCE(barn_id, ''), name)
        WHERE is_active;

    RAISE NOTICE '121_brooder_zone_cleanup: xong';
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING '121_brooder_zone_cleanup THẤT BẠI: %', SQLERRM;
    RAISE;
END $$;
