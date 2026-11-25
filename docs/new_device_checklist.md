# Checklist — làm thiết bị ESP32 mới

**ĐỌC FILE NÀY TRƯỚC KHI viết `.ino` mới hoặc tạo device type mới.**

Mỗi mục dưới đây là một lỗi đã tốn thời gian thật trong repo này. Không
phải lý thuyết — tất cả đều xảy ra và đều im lặng (không log, không exception,
không báo lỗi trên UI).

Liên quan: [`firmware_provisioning_guide.md`](firmware_provisioning_guide.md) (quy
trình cấp phát), [`esp32_mqtt_heartbeat_issue_analysis.md`](esp32_mqtt_heartbeat_issue_analysis.md)
(một sự cố heartbeat trước đó, cùng lớp lỗi "publish trả false nhưng không ai biết").

---

## PHẦN A — FIRMWARE (phía ESP32)

### A1. `mqtt.publish(topic, buffer, n)` KHÔNG hoạt động như trông thấy

**Đây là lỗi nghiêm trọng nhất trong file này.**

PubSubClient chỉ có 4 overload:

```cpp
publish(const char* topic, const char* payload);
publish(const char* topic, const char* payload, boolean retained);
publish(const char* topic, const uint8_t* payload, unsigned int plength);
publish(const char* topic, const uint8_t* payload, unsigned int plength, boolean retained);
```

**Không có** bản `(const char*, const char*, unsigned int)`. Nên khi gọi:

```cpp
char buffer[384];
size_t n = serializeJson(doc, buffer);
mqtt.publish(TOPIC, buffer, n);          // SAI
```

thì `buffer` là `char*` (không tự đổi sang `const uint8_t*` được), và `n` là
`size_t` → **bool**. Trình biên dịch chọn overload `boolean retained`. Hậu quả:

- `n` bị vứt, payload lấy độ dài bằng `strnlen(payload, bufferSize)` →
  **âm thầm cắt cụt** ở `bufferSize` byte → JSON hỏng → broker vứt.
- `retained = (n != 0) = true` → tin nhắn bị **retain nhầm**, không ai hỏi.

Sửa — **luôn cast tường minh**:

```cpp
mqtt.publish(TOPIC, (const uint8_t*)buffer, n);
```

> **Grep bắt buộc trước khi coi là xong:**
> ```bash
> grep -rn "mqtt.publish(" firmware/
> ```
> Mọi chỗ truyền `char[]` + độ dài đều đang cắt cụt. `esp32_ev_sensor` đã sửa
> (v1.0.2); `esp32_mother_sensor`, `esp32_dual_sht40`, `esp32_brooder` **chưa
> được audit**.

### A2. `MQTT_MAX_PACKET_SIZE` mặc định 256 — và `#define` là KHÔNG ĐỦ

`publish()` kiểm tra rồi trả `false` trần, không log:

```cpp
if (bufferSize < MQTT_MAX_HEADER_SIZE + 2 + topicLen + plength) return false;
```

Heartbeat 257 byte payload + topic 25 char = **~287 byte trên wire** → vượt.
`/sensor` (~128 byte) thì lọt. Kết quả: **một topic chết, topic kia sống bình
thường, không có bất kỳ dấu hiệu nào**.

Sai lầm phổ biến: chỉ thêm

```cpp
#define MQTT_MAX_PACKET_SIZE 512   // trước #include
#include <PubSubClient.h>
```

**rồi flash lại — và nó VẪN fail.** Vì Arduino IDE cache object đã compile của
library **theo board, không theo sketch**. `PubSubClient.o` build từ một sketch
khác (không có macro) được tái dùng, `bufferSize` vẫn là 256.

Sửa đúng — **gọi lúc runtime trong `setup()`, cái này luôn thắng**:

```cpp
mqtt.setBufferSize(512);
Serial.printf("MQTT: buffer size = %u bytes\n", mqtt.getBufferSize());
```

Và **luôn** in giá trị đó ra serial. Khi gặp lỗi publish, cặp thông tin
`(số byte, bufferSize)` phân định ngay lỗi này với lỗi khác:

```
HEARTBEAT: PUBLISH FAILED (257 bytes, bufsize=256) — raise setBufferSize
```

### A3. Luôn kiểm tra giá trị trả về của `publish()`

```cpp
size_t n = serializeJson(doc, buffer);
if (!mqtt.publish(TOPIC, (const uint8_t*)buffer, n)) {
    Serial.printf("PUBLISH FAILED (%u bytes, bufsize=%u)\n", (unsigned)n, mqtt.getBufferSize());
}
```

Không có return value này thì lỗi A1 và A2 đều **hoàn toàn im lặng** — trông
như server chết, và bạn sẽ đi tìm bug ở server trong khi server hoàn toàn
đúng.

### A4. KeepAlive phải lớn hơn nhiều lần chu kỳ heartbeat

`keepAlive 60` + heartbeat `60s` → khi mất mạng, broker bắn LWT lên thiết bị
**đang sống**. `esp32_dual_sht40` v1.0.2 mắc đúng lỗi này.

Chuẩn của repo:

```cpp
mqtt.setKeepAlive(90);            // broker timeout 135s
HEARTBEAT_INTERVAL_MS = 30000;    // 3 lần trong cửa sổ đó
```

Không tăng cái này mà không tăng cái kia.

### A5. `esp_task_wdt_init()` im lặng bỏ qua trên ESP32 core 3.x

Core 3.x đã tự khởi tạo TWDT và subscribe `loopTask`, nên `esp_task_wdt_init()`
trả `ESP_ERR_INVALID_STATE` và **cấu hình bị bỏ qua âm thầm** — timeout vẫn là
mặc định 5s của core, không phải 120s bạn yêu cầu. Nó in đúng một dòng `E (...)`
nên trông vô hại.

```cpp
esp_task_wdt_config_t cfg = {
    .timeout_ms = WDT_TIMEOUT_S * 1000,
    .idle_core_mask = (1 << portNUM_PROCESSORS) - 1,
    .trigger_panic = true
};
esp_task_wdt_reconfigure(&cfg);   // áp dụng lên TWDT đang chạy
esp_task_wdt_add(NULL);           // no-op vô hại, đã subscribe rồi
```

Serial phải in `WDT: timeout set to 120s` để xác nhận nó thật sự có hiệu lực.

### A6. API của thư viện — đừng viết từ trí nhớ

Đã viết `sht4.heaterEnable()` / `heaterDisable()` từ trí nhớ. Không tồn tại.
API thật:

```cpp
void setHeater(sht4x_heater_t heat);
// SHT4X_NO_HEATER, SHT4X_HIGH_HEATER_1S, SHT4X_HIGH_HEATER_100MS,
// SHT4X_LOW_HEATER_1S, SHT4X_LOW_HEATER_100MS
```

Và `SHT4X_HIGH_HEATER_1S` là **một xung 1s tự giới hạn, không phải chế độ
ghim**. Sau xung, die nóng hơn không khí → phải **bỏ qua các lần đo** cho tới
khi nguội (settle window ~30s), nếu không sẽ publish số rác.

Trước khi viết, grep firmware đã có trong repo (cùng thư viện, cùng chip):

```bash
grep -rn "heater\|setHeater" firmware/esp32_dual_sht40/
```

### A7. Compile để kiểm tra — không cần flash

Arduino IDE bundle sẵn `arduino-cli`:

```bash
CLI="/c/Program Files/Arduino IDE/resources/app/lib/backend/resources/arduino-cli.exe"
mkdir -p /tmp/<sketch_name>          # TÊN THƯ MỤC PHẢI TRÙNG TÊN FILE .INO
cp firmware/<dir>/<sketch_name>.ino /tmp/<sketch_name>/
cd /tmp/<sketch_name> && "$CLI" compile --fqbn esp32:esp32:esp32 .
```

Không trùng tên → lỗi `main file missing from sketch`. Lần build đầu mất vài
phút (nên chạy nền).

**Giới hạn flash:** ESP32 dev module, không PSRAM = **1 310 720 byte**.
`esp32_ev_sensor` v1.0.2 = 1 082 400 byte (82%), phần lớn là `HTTPClient` +
`Update` (OTA). Nếu firmware mới vượt, **đừng** chọn phân vùng
`No OTA (1MB APP/3MB SPIFFS)` — 1 MB < 1 082 400, không nạp nổi. Dùng
`Minimal (1.3MB APP/700KB SPIFFS)`.

### A8. Boot loop `csum err` là lỗi FLASH, không phải lỗi code

```
csum err:0x03!=0xfd
csum err:0x71!=0xfd
TG0WDT_SYS_RESET
```

Checksum **khác nhau mỗi lần boot** → đọc không ổn định, không phải image hỏng.
`TG0WDT_SYS_RESET` là hậu quả, không phải nguyên nhân.

Xử lý theo thứ tự: Erase All Flash → tải lên ở 115200 → đổi cáp/cổng USB →
thử phân vùng `Minimal`.

### A9. Kiểm tra số byte payload ngay trong Python

Trước khi đoán, đếm trước:

```bash
python -c "import json;print(len(json.dumps({...},separators=(',',':'))))"
```

Số byte trên wire = `5 + 2 + len(topic) + len(payload)`. So với `bufferSize`.

---

## PHẦN B — SERVER

### B1. `mqtt_topic` phải khớp chính xác topic firmware publish

`_get_device_id()` tra **CHỈ** theo `mqtt_topic`. Firmware EV build topic từ
`DEVICE_CODE` → `cfarm/esp32-6517`. Nếu hàng DB ghi `cfarm/brooder-esp32-6517`
(thường do tạo tay trước khi có firmware), thì:

- mỗi `/sensor` đều log `Unknown device ..., triggering auto-discovery`
- INSERT auto-create fail vì `device_code` đã UNIQUE
- heartbeat không bao giờ update → device **không bao giờ online**

Nhánh heartbeat có tự chữa (`Auto-deriving mqtt_topic`, `mqtt_listener.py` ~dòng
288). Nhánh `/sensor` và `/status` **không có** — chúng chỉ gọi lại
`_get_device_id` và vẫn trượt.

→ Đừng tạo device trước khi có firmware, hoặc sửa topic cho khớp trước khi
flash.

### B2. `device_type` phải có trong `device_types` TRƯỚC khi heartbeat đầu tiên

Nếu code lạ, server **im lặng** rơi về `device_type_id = 4` ("mixed"). Với cảm
biến ngoài trời, đọc sẽ đổ vào `sensor_data` với `barn_id = NULL` → phá
continuous aggregate `sensor_hourly` và mọi query `sensor_data` không lọc barn.

→ Chạy migration tạo `device_types` trước. Cổng kiểm sau khi test:
```sql
SELECT count(*) FROM sensor_data WHERE device_id = <ev_id>;   -- phải = 0
```

### B3. Mọi cache định tuyến có BA đường nạp, không phải hai

`refresh_ev_topic_cache()` chạy lúc khởi động và sau khi tạo/sửa device. Nó
**không** chạy khi MQTT tự phát hiện device mới. Thiết bị lần đầu xuất hiện qua
heartbeat sẽ không có trong `_ev_topics`, và gói `/sensor` kế tiếp đi nhầm vào
`sensor_data`.

→ Đã sửa: INSERT auto-create dùng `RETURNING id` và seed cả `_ev_topics` lẫn
`_device_cache`. Bất kỳ cache nào mới thêm cũng phải tính cả ba đường:
**khởi động + người vận hành sửa + tạo qua giao thức**.

### B4. `acl_file` đang bị COMMENT trong `mosquitto.conf`

`docker/mosquitto/config/acl` **không có hiệu lực**. Dòng
`topic write cfarm/+/lwt` thêm cho EV chỉ là tài liệu. Bật ACL hàng loạt sẽ
khóa mọi topic chưa liệt kê — cần liệt kê đủ trước.

### B5. Số cổng broker

Chỉ **1884** được expose (1883 không). Phải có `-u cfarm_device -P ...`, broker
từ chối anonymous.

```bash
docker exec cfarm-mqtt mosquitto_pub -h localhost -p 1884 \
  -u cfarm_device -P cfarm_device_2026 -t <topic> -m <payload>
```

Xoá retained: `-r -n` (không dùng `-r -n -m ''` — "Only one type of message can
be sent at once").

### B6. Log ở WARNING, không bao giờ ở DEBUG

Tiền lệ: `_record_power_change()` nuốt CheckViolation ở DEBUG → migration 088
shipped tính năng `sấy-trấu` với **0 dòng audit và không lỗi nào hiện ra**.

Mọi đường ghi mới (`_store_ev_reading`, …) phải log lỗi ở **WARNING**.

---

## PHẦN C — TRƯỚC KHI coi là XONG

```sql
-- 1. Heartbeat tới, version đúng, device online
SELECT device_code, is_online, firmware_version, mqtt_topic
  FROM devices WHERE id = <id>;

-- 2. Dữ liệu vào đúng bảng
SELECT count(*), max(time) FROM ev_sensor_data WHERE device_id = <id>;

-- 3. KHÔNG rò rỉ vào bảng barn-scoped
SELECT count(*) FROM sensor_data     WHERE device_id = <id>;   -- phải = 0
SELECT count(*) FROM sensor_latest   WHERE device_id = <id>;   -- phải = 0

-- 4. Thiết bị cũ không bị ảnh hưởng
SELECT count(*) FROM sensor_data WHERE time > now() - interval '5 minutes';
```

- [ ] Serial in `MQTT: buffer size = 512`
- [ ] Serial in `WDT: timeout set to 120s`
- [ ] Broker log thấy cả `/sensor` **và** `/heartbeat` (đừng chỉ nhìn server log —
      server log rỗng nghĩa là message chưa tới broker)
- [ ] Online/offline đủ 3 đường: ngừng heartbeat → sweep 180s; bật LWT → tức thì;
      heartbeat trở lại → online
- [ ] Stale: ngừng publish 10 phút → `/latest` trả `stale: true` và UI báo
- [ ] Firmware đăng ký trong `firmware_service._get_source_file()` — thiếu thì
      trang `/firmware` hiện *"No mother firmware source found for type: X"*
- [ ] Mọi `mqtt.publish()` trong firmware mới đã audit theo A1
- [ ] Đã chạy `arduino-cli compile` (A7)
