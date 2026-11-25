# Dual-SHT40 — Hướng dẫn lắp đặt từng bước

> **Đi cùng với**: [`dual_sht40_wiring.md`](dual_sht40_wiring.md) (sơ đồ đấu nối tham khảo).
>
> File này là **quy trình thực địa** — đọc trước khi ra chuồng, làm theo
> thứ tự từ trên xuống.

## 0. Chuẩn bị trước khi ra chuồng (Bench prep)

### 0.1. Linh kiện cần có

| # | Món | SL | Ghi chú |
|---|-----|----|---------|
| 1 | ESP32 DevKit V1 (30-pin) | 1 | Đã flash `esp32_dual_sht40_v1.0.0.bin` |
| 2 | SHT40-A (Adafruit PID 5772 hoặc GY-SHT40) | 1 | Cố định địa chỉ 0x44 (SHT40-AD1B) |
| 3 | SHT40-B (Adafruit PID 5772 hoặc GY-SHT40) | 1 | **Cùng địa chỉ 0x44 — phải dùng Wire1 riêng** |
| 4 | Cáp 4 lõi chịu nhiệt (silicone 24AWG) | 5m+ | SDA/SCL/VIN/GND; chịu được ≥60°C |
| 5 | Cable gland chống nước PG7 | 2 | Một cho cáp A, một cho cáp B |
| 6 | Hộp kín nước IP65 (cho ESP32) | 1 | Có khe thoáng nhỏ để thoát hơi ẩm |
| 7 | Nguồn 5V ≥ 1A (USB adapter hoặc Mean Well) | 1 | Tránh adapter rẻ tiền gây nhiễu WiFi |
| 8 | Kẽm/dây rút treo (sensor A và B) | 2 bộ | Sensor B (trần) cần dây chắc hơn |
| 9 | Băng keo điện + heatshrink | 1 bộ | Bọc mối nối |
| 10 | Điện thoại có cài `Serial Bluetooth Terminal` (optional) | 1 | Để đọc log firmware qua USB-OTG |

### 0.2. Test trên bàn (BẮT BUỘC trước khi ra chuồng)

Mục đích: phát hiện SHT40 chết / wiring sai / WiFi yếu **khi còn ở bàn**, không
phải leo lên trần chuồng gỡ xuống sửa.

```
1. Cắm SHT40-A → ESP32 (SDA=21, SCL=22, VIN=3V3, GND=GND)
2. Cắm SHT40-B → ESP32 (cùng bus)
3. Cắm USB vào laptop, mở Arduino IDE Serial Monitor (115200 baud)
4. Reset ESP32, đọc log. Phải thấy:
   === CFarm Dual-SHT40 Mother v1.0.0 ===
   Device: esp32-6796 (type=dual_sht40)
   OK:   A SHT40 ready @ 0x44 (placement=floor,   HIGH_PRECISION)
   OK:   B SHT40 ready @ 0x45 (placement=ceiling, HIGH_PRECISION)
5. Kiểm tra MQTT (xem broker logs hoặc `mosquitto_sub -t 'cfarm/esp32-6796/#' -v`):
   - cfarm/esp32-6796/sensor/a     payload có temperature, humidity, quality="GOOD"
   - cfarm/esp32-6796/sensor/b     tương tự
   - cfarm/esp32-6796/heartbeat    mỗi 60s
   - cfarm/esp32-6796/meta         RETAINED, payload có sub_sensors[].present=true cho cả A và B
6. Mở web http://localhost:8002/#/devices → thấy ESP32-6796 online ✓
```

**Nếu sensor nào FAIL** → đổi chỗ 2 sensor xem có phải sensor chết, kiểm tra connector I²C.
**Nếu chỉ 1 sensor pass** → firmware vẫn chạy, sensor kia sẽ `quality=BAD` — chấp nhận
được nhưng nên thay trước khi lắp (UI sẽ hiện badge vàng/đỏ).

### 0.3. Đánh dấu cáp

Dùng băng keo điện màu đỏ ở đầu SHT40-A, màu xanh ở SHT40-B. Khi leo trần
gỡ ra sửa sẽ không nhầm.

## 1. Khảo sát vị trí lắp đặt (Survey)

### 1.1. Vị trí đặt ESP32 (hộp điều khiển)

- **Gần nguồn điện** để tránh kéo dây xa.
- **Gần WiFi** — đo RSSI bằng điện thoại tại vị trí dự kiến, cần ≥ -75 dBm
  (nếu yếu hơn → cần repeater hoặc antenna ngoài cho ESP32).
- **Tránh**:
  - Vị trí ẩm ướt / nước rơi (kể cả khi hộp IP65, vẫn nên tránh).
  - Gần máy bơm / motor (nhiễu EMI có thể reset ESP32).
  - Dưới ánh nắng trực tiếp (nóng hộp → ESP32 báo nhiệt chip cao, WiFi kém).

### 1.2. Vị trí đặt SHT40-A (chick-level / floor)

- Cách sàn **5–10 cm** (đúng tầm đầu gà con).
- **Không chạm sàn** — sàn ẩm làm hỏng sensor nhanh.
- **Không đặt dưới đèn sưởi** — nhiệt bức xạ trực tiếp không phản ánh nhiệt
  không khí thực.
- Treo bằng dây kẽm mềm để không rung lắc khi gà nhảy.

### 1.3. Vị trí đặt SHT40-B (ceiling / heater-level)

- Ở cao độ **máy sưởi** (~1.2–1.5 m, tùy chuồng).
- Cũng **không chạm máy sưởi** — nhiệt bề mặt quá nóng sẽ đo sai.
- Nếu không có sưởi, đặt ở giữa trần cách mái 20–30 cm.

### 1.4. Đo chênh lệch trước khi khoan

Dùng nhiệt kế rẻ tiền cầm tay đo T tại vị trí A và B. Nếu chênh > 5°C khi
chuồng hoạt động bình thường → vị trí chọn tốt (delta stream sẽ có data).
Nếu chênh < 0.5°C → 2 sensor quá gần nhau, cần tách xa hơn (mục đích là
detect stratification).

## 2. Lắp đặt vật lý (Physical install)

### 2.1. Lắp hộp ESP32

```
1. Khoan 2 lỗ trên tường / cột, bắt vít + tắc-kê.
2. Bắt hộp IP65 lên, đảm bảo cable gland hướng xuống (tránh nước chảy vào).
3. Luồn cáp 4 lõi qua cable gland → vào trong hộp:
   - Cáp A (đỏ) cho SHT40-A
   - Cáp B (xanh) cho SHT40-B
4. Siết cable gland vừa tay (không quá chặt → cắt cáp).
5. Bên trong hộp: nối cáp vào ESP32 theo sơ đồ **2 bus riêng**:

   ```
   Cáp A (SHT40-A — bus 1)      ESP32
   ───────────────────────────  ──────────
   Đỏ (VCC)                    3V3
   Đen (GND)                   GND (chung với B)
   Vàng (SDA)                  GPIO 21  ← I2C BUS 1 (Wire)
   Xanh lá (SCL)               GPIO 22

   Cáp B (SHT40-B — bus 2)      ESP32
   ───────────────────────────  ──────────
   Đỏ (VCC)                    3V3
   Đen (GND)                   GND (chung với A)
   Vàng (SDA)                  GPIO 18  ← I2C BUS 2 (Wire1)
   Xanh lá (SCL)               GPIO 19
   ```

   **Tại sao 2 bus?** Cả 2 SHT40 retail đều ở địa chỉ 0x44 (chip không có
   chân ADDR). Nối chung 1 bus sẽ gây xung đột I²C. ESP32 có sẵn 2
   hardware I²C controllers (Wire / Wire1) nên dùng 2 bus riêng là giải
   pháp sạch nhất.

6. Cấp nguồn 5V (USB adapter hoặc cấp qua pin VIN nếu dùng nguồn DC).
7. Đợi 30s, kiểm tra đèn LED GPIO 2 (status LED) sáng → WiFi connected.

### 2.2. Kéo cáp đến vị trí sensor

**Quan trọng với probe dây dài (1-3m):**

- Dùng **cable tie** cố định cáp dọc theo khung chuồng, KHÔNG để cáp lủng lẳng
  (gà có thể mổ / kéo).
- **Tránh** chạy cáp song song với dây điện AC (nhiễu 50Hz có thể gây I²C lỗi).
- Nếu buộc phải gần → xoắn cáp SDA với GND (twisted pair) hoặc dùng cáp shielded.
- **Pull-up resistor**: nếu probe dài >2m hoặc đọc bị lỗi I²C, **thêm điện trở
  pull-up 4.7kΩ từ SDA → 3V3 và SCL → 3V3 ngay tại ESP32** (gần board nhất).
  Một số probe đã có pull-up trên mạch, một số không — đo bằng đồng hồ
  giữa SDA↔3V3 lúc tắt nguồn để xác định.
- Firmware đã set I²C clock = **100 kHz** (thay vì default 400 kHz) để bớt
  nhạy với điện dung dây dài.

- Dùng **cable tie** cố định cáp dọc theo khung chuồng, KHÔNG để cáp lủng lẳng
  (gà có thể mổ / kéo).
- **Tránh** chạy cáp song song với dây điện AC (nhiễu 50Hz có thể gây I²C lỗi).
- Nếu buộc phải gần → xoắn cáp I²C với GND (twisted pair) hoặc dùng cáp shielded.

### 2.3. Gắn SHT40-A và SHT40-B

```
1. Hàn 4 dây vào SHT40 (chú ý chiều VIN/GND).
2. Bọc heatshrink đầu nối → chống ẩm.
3. Treo SHT40-A ở vị trí floor (dùng dây kẽm buộc qua lỗ nhỏ trên breakout).
4. Treo SHT40-B ở vị trí ceiling.
5. Kiểm tra sensor không chạm tường / sàn / máy sưởi.
```

### 2.4. Cấu hình placement trong firmware (nếu cần)

Mặc định firmware set:
```cpp
SubSensor sensorA = { ..., "floor",   ... };  // placement="floor"
SubSensor sensorB = { ..., "ceiling", ... };  // placement="ceiling"
```

Nếu vị trí thực tế khác (ví dụ zone B thay vì ceiling), sửa trong `.ino`:
```cpp
const char* placement_b = "zone_b";  // line ~163
```
Rồi reflash. **Lưu ý**: nếu đã flash qua OTA UI thì phải flash qua USB (vì
`generate_child_firmware` chỉ thay DEVICE_CODE/DEVICE_TYPE, không đụng placement).

## 3. Cấu hình trên web UI

### 3.1. Kiểm tra auto-discovery

Sau khi cấp nguồn, server sẽ tự tạo row trong `devices` khi nhận heartbeat đầu
tiên (có thể mất 60s cho heartbeat đầu tiên).

Web UI:
- `/#/devices` → ESP32-6796 (hoặc tên bạn đặt) → status `online`
- Click vào → xem tab "Sub-sensors" → A và B đều có dữ liệu 24h gần nhất

### 3.2. Gán vào brooder zone

`/#/brooder/{zoneId}` → "Thêm cảm biến" → chọn ESP32-6796 → picker hiện ra:

```
Sub-sensor (cảm biến con)
[ A 28.4°C ]  [ B 26.1°C ]
```

Chọn **A** (floor, chick-level) → set weight=1.0 → Lưu.

Zone blend sẽ dùng `sl.sub_sensor='a'` từ `sensor_latest` → brooder PID sẽ
lấy T từ SHT40-A.

## 4. Kiểm tra sau lắp đặt (Post-install verification)

### 4.1. Test ngay tại chuồng (15 phút)

```
□  Serial Monitor (qua USB-OTG): cả 2 sensor OK, không có WARN lặp lại
□  /#/devices → online, không có badge vàng/đỏ
□  /#/devices → tab sub-sensors có A và B, quality="GOOD"
□  /#/sensors → chọn dual_sht40 → xem chart, T dao động mượt (không phải flat line)
□  /#/brooder/{zoneId} → xem "Zone temperature" hiển thị giá trị từ SHT40-A
□  MQTT retained: cfarm/esp32-6796/meta có sub_sensors[].present=true cả A và B
```

### 4.2. Test 24h sau

- Vào `/devices` kiểm tra `needs_check` — phải false.
- Nếu sub nào hiện badge **DEGRADED (3-9 fails)** → kiểm tra connector I²C lỏng.
- Nếu hiện **BAD > 1h** → server sẽ gửi Telegram alert → kiểm tra ngay sensor đó.

### 4.3. Test sự cố (fault injection)

Quan trọng: phải biết hệ thống phản ứng đúng khi sensor hỏng.

```
1. Rút cáp SHT40-A khỏi ESP32 → đợi 60s
   → Serial: "sub_sensor=a marked BAD after 10 consecutive fails"
   → UI: badge "A: BAD" xuất hiện trên /devices
   → Telegram alert sau 1h (nếu state=BAD kéo dài)
   → Zone blend tự fallback sang sub-sensor B nếu B tốt

2. Cắm lại → đợi 2 phút
   → sub-sensor A phục hồi, badge biến mất
```

## 5. Bảo trì định kỳ

| Tần suất | Việc cần làm |
|----------|---------------|
| Mỗi ngày | Web UI check online + badge |
| Mỗi tuần | Đọc T từ 2 sensor bằng nhiệt kế cầm tay → so sánh (sai số ±0.5°C OK) |
| Mỗi tháng | Vệ sinh sensor bằng khăn khô mềm (KHÔNG dùng nước/hóa chất) |
| Mỗi 6 tháng | Kiểm tra dây cáp, thay cable gland nếu cao su lão hóa |
| Mỗi năm | Đo dung lượng tụ backup RTC (nếu dùng), firmware update nếu có |

**Lưu ý quan trọng**: SHT40 có **internal heater** chạy 30s mỗi 30 phút để kick
condensation. Nếu chuồng quá ẩm (>85% RH liên tục), có thể tăng tần suất
(sửa `SHT40_HEATER_MS` trong firmware), nhưng đừng < 10 phút (sensor nóng lên
ảnh hưởng đo).

## 6. Các lỗi thường gặp khi lắp đặt

| Triệu chứng | Nguyên nhân thường gặp | Cách xử lý |
|-------------|------------------------|------------|
| Cả 2 sensor đều FAIL | Sai SDA/SCL, hoặc thiếu pull-up | Kiểm tra wiring, đo SDA/SCL pull-up về 3V3 |
| Chỉ 1 sensor FAIL | Sensor chết / wiring sai bus | Kiểm tra wiring bus đó (Wire cho A, Wire1 cho B); đổi chỗ 2 sensor |
| Sensor READ nhưng T sai >3°C | Đặt cạnh nguồn nhiệt | Dời sensor ra xa ít nhất 30cm |
| WiFi RSSI < -85 dBm | ESP32 xa router | Lắp thêm WiFi repeater, hoặc dùng ESP32 có antenna ngoài |
| Heartbeat mất >5 phút | WiFi roaming kém, hoặc nguồn yếu | Đổi adapter Mean Well, tăng delay MQTT retry |
| UI hiện A: DEGRADED lặp lại | Connector lỏng / cáp dài >5m | Dùng cáp shielded, kiểm tra connector |

## 7. Tham khảo

- [Wiring reference](dual_sht40_wiring.md) — sơ đồ đấu nối, MQTT payload mẫu
- [Firmware source](../../firmware/esp32_dual_sht40/esp32_dual_sht40.ino)
- [API contract — `/api/brooder/sensors/{code}/sub-sensors`](../../src/server/routes/brooder.py)