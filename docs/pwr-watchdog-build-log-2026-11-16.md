# Power Watchdog — Nhật ký phiên làm việc 2026-11-16

Dự án: **ESP32 + W5500 giám sát mất điện 4 đường 24V qua LAN/UDP** (standalone,
KHÔNG thuộc MQTT/local server điều khiển — chỉ inventory).
Transmitter IP tĩnh `192.168.1.189` → receiver `192.168.1.188:8123`,
token `PWRWATCH2026`, heartbeat 10s, debounce 50ms, nguồn backup 1–2h.

Trạng thái: **code + đăng ký xong, ĐÃ restart server 2026-11-17 12:10 và verify đủ**
(xem mục ✅ restart bên dưới). Còn phần cứng/receiver — mục 📋.

---

## ✅ Đã hoàn thành

### Bước 1 — Đăng ký loại node (inventory)

- Đăng ký `device_types` qua API chính thức `POST /api/devices/types`:
  **id=71, code=`pwr_watchdog`**, name "Power Watchdog (giám sát mất điện 24V)",
  channel_count=4, description ghi đủ pinout + giao thức + ghi chú "chỉ inventory".
- Verify: `GET /api/devices/types/71` ✓ — hiện trong tab
  "⚙️ Danh mục phân loại ESP-Nodes" của `/devices`.
- Migration `scripts/111_pwr_watchdog_device_type.sql` (pattern 073,
  `ON CONFLICT DO NOTHING`) — **đã chạy**, xác minh idempotent: `INSERT 0 0`,
  đếm đúng 1 row id=71.

### Bước 2 — Firmware transmitter + đăng ký mother

- **Khảo sát cơ chế mother 2 tầng** của server:
  1. Source `.ino` trên disk `firmware/<folder>/` — map qua dict
     `type_to_folder` trong `src/iot/firmware_service.py:69`
     (`_get_source_file()`). Nút "💾 ESP32" đọc file, regex thay
     `DEVICE_CODE`/`DEVICE_TYPE` → sinh code child per-device.
  2. Bảng `firmwares` = registry version + `is_mother`/`is_latest`,
     trỏ `.bin` trong `data/firmwares/`. Seed placeholder bằng migration
     (pattern 074: demote mother cũ + `WHERE NOT EXISTS`), upload `.bin`
     thật qua `POST /api/firmware/upload` sau.
- **Sketch mới** `firmware/esp32_pwr_watchdog/esp32_pwr_watchdog.ino` **v1.0.0**.
  Sửa/gia cố so với bản gốc của operator:
  | # | Hạng mục | Chi tiết |
  |---|---|---|
  | 1 | `ETH.begin` (bản gốc KHÔNG compile được trên core 3.3.8) | Thêm `SPI2_HOST` + chân 18/19/23 tường minh; bỏ `SPI.begin()` (global SPI = VSPI/SPI3, nhầm bus) |
  | 2 | MAC đúng spec | `esp_eth_ioctl(ETH.handle(), ETH_CMD_S_MAC_ADDR)` → `DE:AD:BE:EF:FE:99` (driver mặc định lấy efuse) |
  | 3 | LOST ×3 | Gửi ngay + 2 bản sao cách 200ms, non-blocking, **chung SEQ** (receiver dedup theo DEV+SEQ) |
  | 4 | Check return publish | `endPacket()` fail → log; link down → log "UDP DROP"; không reconnect churn |
  | 5 | Full-state resend | Mọi cạnh lên link (boot + recovery) gửi đủ 4 kênh ngay |
  | 6 | WDT 30s | `esp_task_wdt_reconfigure` đúng core 3.x + serial xác nhận |
  | 7 | `DEVICE_CODE`/`DEVICE_TYPE` chuẩn | Mother generator thay được per-con (PWR01→PWR02) |
  Giữ nguyên: debounce 50ms (đã trace đúng), heartbeat mask `OK=15`,
  IP/port/token, thứ tự chân. Header sketch kèm **hợp đồng receiver**.
- **Compile kiểm chứng** (arduino-cli, `esp32:esp32:esp32`, core 3.3.8):
  ✅ **996.578 byte = 76% flash** (max 1.310.720), RAM 14%.
- **Mapping** `"pwr_watchdog": "esp32_pwr_watchdog"` thêm vào
  `type_to_folder` — `src/iot/firmware_service.py`.
- Migration `scripts/112_pwr_watchdog_mother_firmware.sql` — **đã chạy**:
  mother row **id=5**, version 1.0.0, `is_mother=t`, `is_latest=t`,
  placeholder `file_size=0`/`checksum=NULL` (chưa có .bin).
  Verify: `GET /api/firmware/mother/pwr_watchdog` ✓ (route open, không cần auth).
- **Sửa bug CÓ SẴN** (không phải do phiên này gây ra):
  `src/server/routes/firmware.py:76` dùng `firmware_source_dir` sai tên hằng
  → `NameError` → endpoint `GET /api/firmware/mother-sources` **500 từ trước
  tới giờ**. Đã sửa thành `FIRMWARE_SOURCE_DIR`.

---

## ✅ Restart server — ĐÃ LÀM 2026-11-17 12:10 (kèm nhóm fix /cycles)

**Lệnh restart trong bản nháp trước là SAI — nó là stub:**
`python scripts/guardian_control.py service app_8002 restart` chỉ in
"hãy restart manually" (`guardian_control.py:413-419`), không làm gì cả.
CLI `guardian.py restart` cũng chỉ touch inhibit.

**Cơ chế thật:** kill PID uvicorn → guardian (PID cha) tự respawn sau
`GRACE_PERIOD=60s`. Đo thực tế: kill 12:10:10 → server sống lại 12:11:53
(**~70s downtime**, PID 24812 → 57920). Inhibit thật nằm ở
`logs/guardian.inhibit` (vắng mặt = auto-restart bật); file `guardian.inhibit`
ở root repo là rác từ 12/10, không có tác dụng.

```bash
# Git Bash trên Windows — /F bị MSYS đổi thành đường dẫn 'F:/' nếu không escape:
MSYS_NO_PATHCONV=1 taskkill /F /PID <pid_uvicorn>   # hoặc: taskkill //F //PID <pid>
# rồi poll /health tới khi guardian respawn (~70-90s)
```
An toàn: brooder failsafe 60s + keepalive 4s; trước khi kill đã kiểm tra
không có zone nhiệt live (139 zone đều là test). Không restart lúc đang
có sự cố nhiệt/chuồng thật.

**Verify SAU restart — tất cả ĐẠT (2026-11-17 12:15):**
- [x] `GET /api/firmware/mother-sources` → 200, có `esp32_pwr_watchdog`
      trong danh sách 10 folder (NameError đã hết)
- [x] `GET /api/firmware/mother-source/esp32_pwr_watchdog` → 200
- [x] `GET /api/devices/types/71` → đúng spec pwr_watchdog
- [x] `GET /api/firmware/mother/pwr_watchdog` → row id=5 v1.0.0
- [x] Log không traceback mới từ code sửa. ERROR còn lại đều là noise cũ:
      sync "Cloud URL not configured" (archived), cam_001/Cam-05 offline
      (153 lỗi từ trước), asyncio WinError 10054 (client ngắt kết nối).
- [x] Nhóm fix /cycles cùng restart cũng đạt: C15 day_age=112 (đóng băng),
      C11=148, C12=117, C13=104, C19=10; `total_deaths`/`mortality_rate`
      từ care_deaths; `last_feed/death/med_date` có đủ; dashboard C20
      `total_feed_kg=6075`, `today_feed_kg=100`.

---

## 📋 Việc còn lại (chưa làm, không gấp)

- [ ] **Receiver sketch** (ESP32 + còi + nút silence): dead-man im lặng >30s
      → báo động "monitor DEAD / đứt cáp / switch chết"; còi **LATCH** tới khi
      bấm tắt; phân biệt "kênh X LOST" vs "monitor DEAD"; SEQ reset = reboot.
      Hợp đồng đã ghi trong header transmitter.
- [ ] **Telemetry pin backup** (VBAT qua ADC + cầu phân áp, hoặc flag "đang
      chạy pin") nhét vào heartbeat — chưa chốt chân ADC. Backup chết âm thầm
      = quay về điểm mù ban đầu.
- [ ] **Device row cho từng con PWR01/PWR02?** Chưa tạo. Trade-off: node không
      heartbeat về MQTT → offline sweep gạch đỏ vĩnh viễn trên UI. Cần quyết
      định: chịu nhiễu để có inventory per-con, hay giữ mức type.
- [ ] Upload `.bin` thật qua `/api/firmware/upload` (is_mother=True) để
      version tracking đầy đủ — loại này KHÔNG OTA, flash USB thủ công.
- [ ] Kiểm tra phần cứng trước khi đấu: **VCC phía output opto = 3.3V**
      (input 3.6–30V đã xác nhận chịu 24V; output pull-up 5V sẽ hỏng GPIO);
      nguồn 5V đủ khỏe cho W5500 (~150mA) + ESP32 (~100mA) qua AMS1117.
- [ ] Switch LAN khu vực giám sát nên có UPS — mất điện toàn khu vực thì
      switch chết, monitor sống bằng pin cũng không gửi được; dead-man
      phía receiver là lớp đỡ duy nhất.

---

## 📁 File đã đụng phiên này (cho commit sau)

| File | Loại |
|---|---|
| `firmware/esp32_pwr_watchdog/esp32_pwr_watchdog.ino` | mới |
| `scripts/111_pwr_watchdog_device_type.sql` | mới, đã chạy |
| `scripts/112_pwr_watchdog_mother_firmware.sql` | mới, đã chạy |
| `src/iot/firmware_service.py` | +1 dòng mapping |
| `src/server/routes/firmware.py` | sửa NameError 1 dòng |
| DB | `device_types` id=71; `firmwares` id=5 |

## Ghi chú cuối phiên — brooder v2.1.0 (việc khác, chưa đụng)

Review `firmware/new_firmware/esp32-brooder.txt` (NTP + failsafe 75%):
hướng đúng nhưng **chưa adopt**. Chờ sửa: `getLocalTime(&timeinfo, 0)`
(bản gốc block 5s mỗi loop khi chưa sync NTP — đã xác minh core 3.3.8),
`DEVICE_CODE` trả về `""` (đang hardcode esp32-2588), checklist A2/A3
(`setBufferSize(512)` + check return publish). Khuyến nghị phần cứng:
**DS3231 RTC** thay vì SHT40/LDR để biết giờ khi mất điện + mất Internet
(operator đã nghiêng về hướng này, chưa chốt).
