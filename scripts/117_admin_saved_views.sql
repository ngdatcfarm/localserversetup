-- 117_admin_saved_views.sql
-- Admin console giai đoạn 1: lưu truy vấn read-only dùng lặp lại.
-- Bảng MỚI hoàn toàn — không đụng đường ghi sổ cũ (import/export/care).
-- (số 116 để dành cho pwr watchdog fw 1.0.2 theo kế hoạch 22/11)

CREATE TABLE IF NOT EXISTS admin_saved_views (
    id SERIAL PRIMARY KEY,
    name VARCHAR(100) UNIQUE NOT NULL,
    description TEXT,
    sql TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

DO $$
BEGIN
    RAISE NOTICE '=== Script 117: admin_saved_views (query workbench) ===';
END $$;
