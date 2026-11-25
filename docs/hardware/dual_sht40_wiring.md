# Dual-SHT40 Sensor Node — Wiring Guide

## Tổng quan (Overview)

Node cảm biến ESP32 với **2× SHT40** trên cùng một mạch. Mỗi sensor được
báo cáo như một "sub-sensor" (A / B) qua hậu tố topic MQTT. Node này
**chỉ đo nhiệt độ + độ ẩm** — không có cảm biến khí gas, không có relay.

Mục đích sử dụng:
1. **Multi-point ambient monitoring** — đo nhiều vị trí vật lý trong chuồng
   (sàn vs trần, bắc vs nam).
2. **Brooder zone reference** — admin gán *một trong hai* sub-sensor vào
   zone úm gà để làm input cho PID blend.

Khác với `esp32_mother_sensor` (1× SHT40 + 2× MQ gas) — node này chuyên
dụng cho SHT40 vì SHT40 không cần re-tare và có thể đặt cạnh nguồn nhiệt.

## Sơ đồ đấu nối (Wiring diagram)

```
ESP32 DevKit                    SHT40-A (ADR=GND)            SHT40-B (ADR=VCC)
  GPIO 21 (SDA) ──────────────── SDA                          SDA
  GPIO 22 (SCL) ──────────────── SCL                          SCL
  3V3 ────────────────────────── VIN                          VIN
  GND ────────────────────────── GND                          GND
```

Pull-up 10kΩ trên SDA và SCL lên 3V3 (Adafruit breakout có sẵn pull-up
trên board; module GY-SHT40 rẻ tiền hơn cần thêm pull-up bên ngoài).

## Địa chỉ I²C (I²C addressing)

**⚠️ Quan trọng — đã sửa 2026-09-19 sau khi phát hiện sai sót:**

SHT40 chip (Sensirion) là package **DFN-4** với chỉ 4 chân vật lý:
**VDD, VSS, SDA, SCL** — **KHÔNG có chân ADDR** (khác với SHT3x).
Địa chỉ I²C được nhà sản xuất nạp cố định theo order code:

| Order code  | Địa chỉ | Phổ biến? |
|-------------|---------|-----------|
| SHT40-AD1B  | 0x44    | Phổ biến — Adafruit PID 5772, hầu hết module retail |
| SHT40-BD1B  | 0x45    | Hiếm — thường chỉ bán sỉ chip rời (cuộn 1k+ từ Digikey) |

**Hệ quả thực tế:**
- Mua 2 module SHT40 từ Adafruit / Shopee / Taobao → **gần như chắc chắn cả 2 đều 0x44**
- **Không có jumper, pad, hay cách nào** đổi địa chỉ trên module có sẵn
- Muốn 0x45 phải đặt chip rời SHT40-BD1B và tự làm breakout

**Giải pháp cho node dual-SHT40:**

1. **Cách A (firmware hiện tại — chỉ áp dụng nếu may mắn có 2 địa chỉ khác nhau):**
   Dùng 1 bus I²C (GPIO 21, 22), firmware scan cả 0x44 và 0x45.
   - Sensor A → 0x44
   - Sensor B → 0x45
   - **Hạn chế**: khó mua được module retail 0x45

2. **Cách B (khuyến nghị — áp dụng cho hầu hết module retail):**
   Dùng 2 bus I²C phần cứng độc lập của ESP32 (`Wire` và `Wire1`).
   - Sensor A → Wire.begin(21, 22)
   - Sensor B → Wire1.begin(18, 19)
   - Cả 2 sensor đều ở 0x44, nhưng khác bus vật lý → không xung đột
   - Tốn thêm 2 GPIO, nhưng ESP32 có nhiều pin trống
   - **Yêu cầu firmware hỗ trợ** (phiên bản tiếp theo của dual_sht40.ino)

**Cách kiểm tra nhanh:**
Nạp sketch I²C Scanner vào ESP32 (khi cả 2 sensor đang cắm), xem có bao nhiêu
địa chỉ xuất hiện:
```cpp
// Chạy 1 lần: nếu thấy cả 0x44 và 0x45 → Cách A khả thi
// Nếu chỉ thấy 0x44 (1 dòng) → cần Cách B (refactor firmware dùng Wire + Wire1)
```

**Khuyến nghị triển khai:**
- Nếu bạn mua 2 module Adafruit / generic → **dùng Cách B** (2 bus) — chắc chắn hoạt động
- Cách A chỉ dành cho ai đã có sẵn module 0x45 hoặc đặt chip rời

## Cấu hình firmware (Firmware config)

Firmware v1.0.0 (sau refactor 2026-09-19) dùng **2 hardware I²C controllers riêng biệt**:

```
ESP32                  I²C BUS 1 (Wire)        I²C BUS 2 (Wire1)
─────────              ──────────────          ──────────────
GPIO 21 (SDA)  ─────── SDA ─── SHT40-A (0x44)
GPIO 22 (SCL)  ─────── SCL ─── (chick-level)
GPIO 18 (SDA)  ──────────────────────────────── SDA ─── SHT40-B (0x44)
GPIO 19 (SCL)  ──────────────────────────────── SCL ─── (ceiling / zone-B)
3V3            ─────── VIN ─── (A)         ───── VIN ─── (B)
GND            ─────── GND ─── (A, chung) ───── GND ─── (B)
```

Lưu ý: cả 2 sensor đều ở địa chỉ 0x44 (chip SHT40-AD1B retail) — **không xung đột**
vì ở 2 bus vật lý khác nhau.

**Trong `firmware/esp32_dual_sht40/esp32_dual_sht40.ino`:**

```cpp
const char* DEVICE_CODE = "dual-001";  // Đổi cho mỗi node vật lý
const char* WIFI_SSID = "...";         // Mạng WiFi trại
const char* WIFI_PASSWORD = "...";
```

Lưu ý: firmware v1.0.0 dùng `Adafruit_SHT4x` thư viện với **I²C auto-detect
trên mỗi bus** qua `bus->beginTransmission(0x44)`. Mỗi sensor độc lập — nếu
sensor B fail, sensor A vẫn chạy (degrade an toàn — `quality=BAD` cho sub B).

**I²C clock**: firmware đặt **100 kHz** trên cả 2 bus (thay vì default 400 kHz)
để chịu được cáp probe dài 1–3m. Nếu vẫn lỗi, thêm pull-up 4.7kΩ SDA→3V3
và SCL→3V3 ngay tại ESP32.

**Tính năng firmware v1.0.0:**
- **HIGH_PRECISION mode** trên cả 2 sensor (độ chính xác ±0.2°C, ±1.8% RH).
- **Per-sub-sensor quality tracking**: GOOD → DEGRADED (3 fail liên tiếp) →
  BAD (10 fail liên tiếp, dừng publish sub đó).
- **2-bus I²C recovery**: `recoverI2C()` gọi `recoverBus()` cho **cả Wire và
  Wire1** — toggle SDA/SCL 9 clock cycles trên **cả 2 bus** rồi `bus->begin()`
  lại. Sensor kẹt ở bus 1 không cản trở recovery của bus 2.
- **SHT40 internal heater** 30s mỗi 30 phút (kích condensation bốc hơi trong
  chuồng ẩm). Không ảnh hưởng tuổi thọ sensor (theo datasheet Sensirion).
- **Hardware watchdog 120s**: nếu loop bị treo, ESP32 tự reboot.
- **OTA qua HTTP**: gửi `{"action":"ota","url":"https://..."}` lên
  `cfarm/{code}/cmd`. Firmware download .bin, flash qua `Update.write()`,
  restart. MQTT bị disconnect trong lúc flash để giải phóng heap.
- **Derived `delta` stream**: T_A − T_B publish mỗi 20s — giúp server detect
  stratification (trần nóng hơn sàn khi heater chạy) mà không cần fetch cả
  2 sub-sensor rows.

## Công suất (Power budget)

- 2× SHT40 ≈ 0.8 mA (high-precision mode, 1 Hz)
- ESP32 ≈ 80 mA average (WiFi active)
- Tổng: ~85 mA — thoải mái với regulator 3V3 600 mA trên ESP32 DevKit.

## Vị trí đặt sensor (Placement examples)

### Chuồng úm (Brooder) — đo chênh lệch sàn/trần
- **Sensor A**: cáp chịu nhiệt vào cable gland 1, sensor cách sàn 5cm
  (đúng tầm gà con).
- **Sensor B**: cable gland 2, sensor đặt ở cao độ máy sưởi (~1.5m).
- Gán sensor A vào zone úm làm reference (chick-level).

### Chuồng nuôi (Grow-out) — đo 2 đầu chuồng
- **Sensor A**: đầu bắc, treo ở giữa lưng gà.
- **Sensor B**: đầu nam, treo ở giữa lưng gà.
- Gán cả hai vào zone, weight=1.0 mỗi cái để trung bình hóa.

### 2 zones trong cùng chuồng (Multi-zone)
- **Sensor A**: zone A.
- **Sensor B**: zone B.

## Topic layout (MQTT)

```
cfarm/dual-001/heartbeat      QoS 0  60s   parent-scoped (cả 2 sensor)
cfarm/dual-001/sensor/a       QoS 0  10s   SHT40-A (I²C 0x44, mặc định "floor")
cfarm/dual-001/sensor/b       QoS 0  10s   SHT40-B (I²C 0x45, mặc định "ceiling")
cfarm/dual-001/delta          QoS 0  20s   T_A − T_B, H_A − H_B (brooder stratification)
cfarm/dual-001/meta           QoS 0  5min  RETAINED — placement + địa chỉ I²C
cfarm/dual-001/cmd            QoS 1  on demand  (ping / ota)
```

Payload mẫu cho `sensor/a`:
```json
{
  "device_code": "dual-001",
  "sub_sensor": "a",
  "temperature": 28.45,
  "humidity": 65.2,
  "quality": "GOOD",
  "rssi": -54,
  "timestamp": 123456
}
```

Payload mẫu cho `delta` (chuồng úm):
```json
{
  "device_code": "dual-001",
  "temp_delta_c": 2.1,    // T_A (sàn) - T_B (trần) — nếu âm → trần nóng hơn
  "hum_delta_pct": -4.5,
  "temp_a": 28.4,
  "temp_b": 26.3,
  "quality_a": "GOOD",
  "quality_b": "GOOD",
  "timestamp": 123456
}
```

Payload mẫu cho `meta` (retained):
```json
{
  "device_code": "dual-001",
  "firmware_version": "1.0.0",
  "sub_sensors": [
    {"sub": "a", "addr": "0x44", "placement": "floor",   "present": true},
    {"sub": "b", "addr": "0x45", "placement": "ceiling", "present": true}
  ]
}
```

Payload mẫu cho `heartbeat` (mở rộng):
```json
{
  "device_code": "dual-001",
  "firmware_version": "1.0.0",
  "firmware_name": "esp32_dual_sht40",
  "device_type": "dual_sht40",
  "uptime_seconds": 3600,
  "wifi_rssi": -54,
  "free_heap": 184320,
  "sub_sensors_present": 3,           // bitmask: 0b01=A, 0b10=B → 3 = cả hai
  "sub_sensor_health": {"a": "GOOD", "b": "GOOD"},
  "sub_sensor_total_fails": {"a": 0, "b": 2}
}
```

## Kết nối server (Server integration)

1. Flash firmware, cấp nguồn.
2. Server auto-discovers device qua heartbeat MQTT topic
   (`cfarm/dual-001/heartbeat` sẽ tạo row trong `devices`).
3. Mở `/#/brooder/{zoneId}` → Thêm sensor → chọn `dual-001` → picker
   hiện ra với A và B → chọn sub-sensor muốn làm reference.

## Khắc phục sự cố (Troubleshooting)

| Hiện tượng                       | Nguyên nhân                 | Cách xử lý                          |
|----------------------------------|-----------------------------|--------------------------------------|
| Serial: `SHT40-A FAIL (0x44)`    | Wiring sai / sensor chết    | Kiểm tra SDA/SCL/VIN/GND            |
| Serial: `SHT40-B FAIL`           | ADR không đúng 0x45         | Hàn lại ADR jumper, hoặc chuyển sang 1 sensor |
| Web: không thấy sub-sensor picker| `sub_sensor_count` = 1      | Bình thường — chỉ 1 sensor sub đang publish |
| Web: `Lỗi: 409 Conflict`         | Sensor đã attach với sub A   | Gỡ sensor hiện tại trước khi thêm lại |

## Lưu ý an toàn (Safety notes)

- Bimetal thermostat NC 38°C vẫn là backup cuối cùng (phần cứng).
  Không bao giờ tắt.
- Phần mềm emergency cutoff ở 34.6°C (firmware), 35.1°C latch.
- Dual-SHT40 chỉ là **sensor**, không điều khiển heater. PID vẫn do
  brooder firmware xử lý.
