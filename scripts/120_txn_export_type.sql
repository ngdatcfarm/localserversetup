-- 120_txn_export_type.sql — cột export_type thật cho giao dịch xuất kho
--
-- Bối cảnh: UI inventory-detail.js có dropdown "Loại xuất" (ban / het_han /
-- dung) và gửi export_type trong payload, nhưng ExportStockRequest không khai
-- báo cột này → Pydantic nuốt, sổ kho không bao giờ lưu lý do xuất.
-- Migration tạo cột; backend ghi + reversal copy theo.
DO $$
BEGIN
    ALTER TABLE inventory_transactions
        ADD COLUMN IF NOT EXISTS export_type VARCHAR(30);
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '120_txn_export_type: %', SQLERRM;
END $$;
