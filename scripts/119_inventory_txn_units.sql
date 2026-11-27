-- 119_inventory_txn_units.sql — hàn schema drift cột đơn vị của sổ kho
--
-- Bối cảnh (probe 27/11): inventory_transactions.unit_size_type ĐÃ tồn tại
-- trong DB chạy thật (6 giá trị phân tán) nhưng không migration nào tạo ra —
-- schema drift. ADD COLUMN IF NOT EXISTS để DB mới dựng từ init_db + runner
-- cũng có cột này; DB hiện tại là no-op.
--
-- Giai đoạn 2 dùng cột này làm cờ thứ nguyên cho resolve_prices:
--   'bag'    → unit_price là đ/bao (dòng cũ) hoặc dòng mới có đơn vị 'kg'
--   'package'→ thuốc đóng chai/lọ
DO $$
BEGIN
    ALTER TABLE inventory_transactions ADD COLUMN IF NOT EXISTS unit_size_type VARCHAR(20);

    -- unit + total_price cũng từng drift (frontend gửi nhưng Pydantic nuốt) —
    -- bảo đảm cột tồn tại cho đường ghi mới.
    ALTER TABLE inventory_transactions ADD COLUMN IF NOT EXISTS unit VARCHAR(50);
    ALTER TABLE inventory_transactions ADD COLUMN IF NOT EXISTS total_price NUMERIC(15,2);
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '119_inventory_txn_units: %', SQLERRM;
END $$;
