-- 139_spec_medication_link.sql
-- Date: 2026-12-11
-- Purpose: medication_unit_specs gắn THẲNG vào loại thuốc (medication_id) —
--
--          Quy cách trước đây chỉ khóa theo product_id, mà 20/24 thuốc trong
--          danh mục CHƯA bắc sản phẩm kho → không thể khai quy cách cho chúng
--          (form "Thêm quy cách" bắt chọn sản phẩm). Result: hệ thống không
--          suy được đ/gói · đ/liều cho gần hết thuốc thật của trại.
--          Cột này cho phép spec đứng một mình theo thuốc; spec theo product
--          cũ vẫn dùng (ưu tiên spec gắn thuốc khi cả hai tồn tại).
--
--          Dọn rác: xóa dòng spec của sản phẩm test (name ILIKE '%test%') —
--          "Test Thuoc" (product 3, spec id 1) là dấu vết test hồi trước;
--          bản thân product giữ lại vì còn 36 dòng lịch sử kho.
--
--          Chạy: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/139_spec_medication_link.sql

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'medication_unit_specs'
                      AND column_name = 'medication_id') THEN
        ALTER TABLE medication_unit_specs
            ADD COLUMN medication_id INTEGER REFERENCES medications(id) ON DELETE CASCADE;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_med_specs_medication
    ON medication_unit_specs(medication_id);

-- trùng (thuốc × đơn vị gói) chỉ chặn trong nhóm spec gắn thuốc —
-- constraint cũ (product_id, package_unit) không nhìn NULL nên spec thuốc
-- lọt hết; spec thuốc và spec sản phẩm độc lập nhau
CREATE UNIQUE INDEX IF NOT EXISTS uq_med_specs_med_pkg
    ON medication_unit_specs(medication_id, package_unit)
    WHERE medication_id IS NOT NULL;

DELETE FROM medication_unit_specs
 WHERE product_id IN (SELECT id FROM products WHERE name ILIKE '%test%');

COMMIT;
