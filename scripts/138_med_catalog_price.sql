-- 138_med_catalog_price.sql
-- Date: 2026-12-11
-- Purpose: medications.packaging — vá bug 500 của form sửa thuốc.
--
--          src/farm/medication_service.py INSERT/UPDATE cột `packaging`
--          nhưng DB thật KHÔNG có cột này (chỉ có trong spec form thuốc ở
--          trang /medications — medications.js parse "Túi 100g" từ unit_spec,
--          còn packaging là nguồn dự phòng). Mọi PUT /api/farm/medications/{id}
--          chết vì "column \"packaging\" of relation \"medications\" does not exist".
--
--          Chạy: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/138_med_catalog_price.sql

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'medications' AND column_name = 'packaging') THEN
        ALTER TABLE medications ADD COLUMN packaging VARCHAR(100);
    END IF;
END $$;

COMMIT;
