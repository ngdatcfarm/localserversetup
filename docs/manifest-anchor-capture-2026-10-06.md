# MANIFEST anchor bị bóc sạch quyền điều khiển — 2026-10-06

**Trạng thái: ĐÃ XỬ LÝ TẠM (anchor 80 cho zone 49 + 50). VẤN ĐỀ GỐC CHƯA XỬ LÝ.**

Đây là file ghi lại để xử lý tiếp, không phải tài liệu đã đóng.

---

## Triệu chứng

Zone B (id 50, `ZoneB-WizardTest`) thiếu **1.7 °C** so với setpoint 31.0
(nhiệt 29.29), nhưng **không đẩy công suất lên** — nó đứng yên ở 35%.

Zone A (id 49) cùng bệnh: thiếu 1.09 °C, đứng yên ở 49%.

## Nguyên nhân gốc: anchor và trần điều khiển là cùng một con số

`ManifestController.__call__()` (`src/iot/inverter_temp_controller.py:831-844`):

```python
err = self.setpoint - temp_c
far = abs(err) >= self.fast_err_c          # 0.3
kp  = self.kp_far if far else self.kp_manifest   # 40
corr = kp * e_eff
corr = clamp(corr, ±self.corr_band_pct)    # ±25   <-- đây
target = self.p_star_pct + corr            # anchor + corr
```

Dải công suất mà controller **có thể tới** là:

```
[anchor − corr_band_pct , anchor + corr_band_pct]
```

Với `corr_band_pct = 25`, **trần trên = anchor + 25**. Trần **đi bè theo
anchor**. Khi anchor bị kéo về 0, zone mất cả khả năng leo.

### Chứng minh bằng số (zone 50, 09:56 UTC)

| | |
|---|---|
| anchor `p_star_pct` | 10.33 |
| err | +1.71 (cần `corr` = 40 × 1.56 = **+62**) |
| `corr` sau khi chặn | **25** |
| target | 10.33 + 25 = **35.3** |
| heater 64/65 thực tế | 35 / 35 |

Không phải controller "không muốn" tăng. Nó **đã tính +62 và bị chặn còn +25**.

Zone 49 y hệt: anchor 24.4 → trần 49.4 → đang chạy 49%.

## Anchor bị ratchet xuống 0 như thế nào

`manifest_observer.py` chạy mỗi 5 phút, bước `step = ki · err · Δt`, chặn
`±obs_max_step_pct` (3%). Chu kỳ 12h của zone 50:

| giờ (UTC) | ambient | nhiệt zone | err | anchor | công suất |
|---|---|---|---|---|---|
| 22:00 | 22.1 | 28.85 | **+3.15** | 100.0 | 100 |
| 02:00 | 24.7 | 31.43 | +0.57 | 99.9 | 99.8 |
| 04:00 | 25.8 | 32.38 | −0.38 | 91.3 | 64.2 |
| 05:00 | 26.7 | 32.41 | −0.41 | 67.5 | 55.8 |
| 06:00 | 26.7 | 32.00 | −0.50 | 46.3 | 27.7 |
| 07:00 | 26.7 | 32.01 | −1.01 | 20.6 | 2.4 |
| 08:00 | 26.3 | 31.67 | −0.67 | **0.1** | 0.0 |
| 09:00 | 25.5 | 30.52 | +0.48 | 1.7 | 18.1 |

Trời ấm lên 22 → 26.7 °C, zone nóng hơn setpoint, `err` âm, observer bước
−3%/chu kỳ **liên tục 4 tiếng: 100 → 0**. Rồi trời rớt lại 26.7 → 24.2 trong
~50 phút, tải tăng — nhưng anchor chỉ leo được **36%/giờ**, cần ~2 giờ để về 70.
Trong 2 giờ đó zone rơi 32.0 → 29.3.

**Observer làm đúng như nó được viết.** Cái sai là kiến trúc: nó điều chỉnh
**chính cái con số quyết định trần**, theo một bộ đệm không có đường về.

## Ba lỗi kiến trúc riêng biệt

### LỖI-A — Trần bám theo anchor (`inverter_temp_controller.py:840`)

Không có "trần tối đa" độc lập với anchor. `corr_band_pct` vừa là **độ rộng vùng
đệm** vừa là **giới hạn quyền**. Hạ anchor = mất quyền.

### LỖI-B — Sàn của controller không phải 0

Với anchor 80 và `corr_band = 25`, dải là `[55, 100]`. **Zone không thể giảm
dưới 55% bằng MANIFEST.** Đường giảm nhiệt duy nhất còn lại là chốt quá nhiệt
`setpoint + t_over_c` = 31.5 °C (`inverter_temp_controller.py:782-796`).

Anchor càng cao → sàn càng cao → càng phải dựa vào ngưỡng cứng để xả nhiệt.
Đây là lý do 80 là **mốc bùng nổ**, không phải giá trị tối ưu.

### LỖI-C — Observer tự đóng băng ở 1.5 °C

`obs_max_dev_c = 1.5`: khi `|err| > 1.5` observer **dừng hẳn**, giữ nguyên
anchor (`manifest_observer.py:254-261`). Nhưng chính lúc zone lạnh nhất thì
anchor bị kẹt ở mức thấp nhất và trần thấp nhất.

Nghĩa là **observer không có đường thoát**: càng cần leo thì càng bị chặn.
Lúc này zone 50 đang ở err 1.71 — đã vượt ngưỡng (observer dùng cửa sổ 15 phút
nên tính ra 1.48, vừa dưới ngưỡng; chênh nhau vì hai cửa sổ khác nhau).

## Có thể còn tồn tại: thiếu công suất thật

Đêm 22:00–04:00 zone 50 đã ở **100% công suất** và vẫn thiếu tới **3.7 °C**
(ambient 22 °C). Nếu P\* thật > 100% thì **không anchor nào giữ được setpoint 31**.

Điều này chưa được loại trừ. Cần kiểm tra `brooder_heater_latest_power` cho
đêm nay (đây là công suất node thực sự giữ, khác với
`brooder_power_history.power_pct` là thứ server *ra lệnh*).

## Xử lý tạm đã làm (2026-10-06 ~10:02 UTC)

```bash
POST /api/brooder/zones/50/manifest  {"enabled": true, "p_star_pct": 80.0}
POST /api/brooder/zones/49/manifest  {"enabled": true, "p_star_pct": 80.0}
```

Kết quả: cả 4 heater (60/61/64/65) lên **100%** trong ~1 phút.

**Phải qua API, không sửa SQL trực tiệp** — `activate_manifest()` ghi cả DB
(`brooder_zone_anchor`) lẫn cache in-RAM `self._manifest[zone_id]`. SQL một mình
đổi DB mà controller vẫn dùng giá trị cũ.

Hệ quả của việc này:

- `source` chuyển sang `'manual'` → **observer ngừng tự điều chỉnh cả 2 zone**
  (`manifest_observer.py:211-214` trả `operator_owned`). Hai zone không còn tự
  thích nghi theo nhiệt độ môi trường nữa.
- Sàn cả 2 zone là 55%.

## Việc cần làm khi quay lại

1. **Kiểm tra đêm nay trước.** Nếu 2 zone vẫn dưới setpoint ở 100% → vấn đề sức
   chứa nhiệt, không phải controller. Đo tay bằng nhiệt kế, và cân nhắc hạ
   `manual_setpoint` về 29.5 (ngày 8 theo `SETPOINT_TABLE`).
2. **Tách trần khỏi anchor.** Cho `ManifestController` một
   `max_authority_pct` độc lập, sao cho `corr` có thể âm tới mức
   `anchor − corr_band − max_authority` nhưng không bao giờ dưới 0. Đây là
   thay đổi kiến trúc, cần duyệt.
3. **Sửa LỖI-C.** Observer phải có một đường leo duy nhất khi `|err| > max_dev`
   — ví dụ giữ `obs_max_step_pct` nhưng dừng thưởng/đổi hướng khi `err` dương.
4. **Cân nhắc `amb_gain_pct_per_c`** (`= 0.0` hiện tại) để thay cho anchor tĩnh.
   Lưu ý trước khi làm: `ambient_feedforward.py` đã bác bỏ dạng tuyến tính
   `11.7 %/°C` trên dữ liệu thật, clamp `AMBIENT_BIAS_CLAMP_PCT = 15` quá hẹp
   cho swing 57 điểm của chuồng này, và `k` bị chặn cứng ở `[0, 4]`.
5. **Xem lại setpoint.** `manual_setpoint = 31.0` nhưng `SETPOINT_TABLE` ngày
   4–7 là 32.0 và ngày 8 là 29.5. Ba giá trị khác nhau đang cùng tồn tại.

## Bẫn cần nhớ khi truy vấn

- DB là `cfarm_local` / user `cfarm` (không phải `postgres`, và không có
  database tên `cfarm`).
- `brooder_power_history` cột thời gian là **`created_at`**, không phải `time`.
- `sensor_data` lưu nhiệt độ trong **`value`** với `sensor_type='temperature'`;
  bảng long/EAV, không có cột nhiệt riêng.
- `sensor_data` **không có cột `sub_sensor`** — hai probe của một thiết bị
  dual-SHT40 không tách được trong DB.
- Công suất thật do node giữ: `brooder_heater_latest_power.last_power_pct`.
  Công suất server *ra lệnh*: `brooder_power_history.power_pct`.
- Zone nằm trong `brooder_zones`, heater trong `brooder_heaters.zone_id`
  (60/61 → zone 49, 64/65 → zone 50).
