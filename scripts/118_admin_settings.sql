-- 118_admin_settings.sql — khóa giá trị settings riêng của admin console
-- (không đụng cameras.yaml). Seed: giá cám mặc định đ/kg (ước từ catalog
-- Tongwei 300–315k/bag ÷ 25kg ≈ 12.000–12.600), giá thuốc mặc định để trống.
DO $$
BEGIN
    CREATE TABLE IF NOT EXISTS admin_settings (
        key        TEXT PRIMARY KEY,
        value      TEXT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    INSERT INTO admin_settings (key, value) VALUES
        ('feed_price_per_kg', '12200'),
        ('med_price_default', '')
    ON CONFLICT (key) DO NOTHING;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '118_admin_settings: %', SQLERRM;
END $$;
