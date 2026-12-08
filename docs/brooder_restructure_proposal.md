# Đề xuất cải tổ Brooder — logic nhiệt + frontend + quyền khẩn cấp

Ngày: 06/12/2026. Căn cứ: audit code (04–05/12) + phân tích số liệu thật
`brooder_ambient_log` (36.400 mẫu 5-phút, 2 zone, từ 02/10),
`ev_sensor_data` esp32-6517 (96.000 mẫu ngoài trời),
`brooder_power_history` (224.000 dòng), `zone_setpoint_history` (99 lần
con người can thiệp). File phân tích tạm: /tmp/brooder_analysis.

Người vận hành nêu 5 than phiền — cả 5 đều được dữ liệu xác nhận:

| # | Than phiền | Bằng chứng từ dữ liệu |
|---|-----------|----------------------|
| 1 | PID chưa chuẩn | 36–46% thời lượng P=0%, 22–27% P≥95% → bật/tắt hai đầu, không phải điều khiển liên tục. |err|≤0,5 °C chỉ 24–30%. z50 dao động ±2,4 °C (p5–p95). |
| 2 | FE rối | Trang detail 2.950 dòng, 7 poller riêng, panel MANIFEST chết (đã sửa 05/12), nút legacy (đã xóa). |
| 3 | Thiếu quyền khẩn cấp | Boost khóa ≤60 s ở BE; standby API nhận 1–100% nhưng FE chỉ cho 4 nút 10/15/20/30; 0 lượt dùng trong 2 tháng = không ai tin dùng. |
| 4 | Không có "kinh nghiệm từ dữ liệu" | 97/99 lần đổi setpoint là tay người bấm preset chip 2–3 lần/ngày theo khung giờ cố định — hệ thống không tự làm được nên con người làm thay. Tuning weights (kp, kd…) cũng toàn số tay. |
| 5 | Không có khái niệm thời gian/môi trường | 9–14h VN: T_out ≥ SP → zone vượt SP +1,7 °C khi heater đã cắt 0% (nóng môi trường, bị tính là "lỗi"); 0–6h: P 84–91% vẫn thiếu — trần phần cứng, bị tính là "PID kém". |

---

## Nguyên nhân gốc (tóm tắt kỹ thuật)

1. **Ba lớp controller song song** (HeaterController plus-time / manifest /
   legacy positional-PID) — không lớp nào có khái niệm môi trường; cộng thêm
   bug min_step promotion SAU slew cap (F2) đẩy mỗi bước điều chỉnh lên ≥12%
   → dao động lượng tử hóa giữa 0 và bão hòa.
2. **Đường ống tri thức đã xây nhưng chưa nối nguồn**:
   `ambient_feedforward.py` + `brooder_ambient_log` sinh ra để gom bằng chứng
   rồi mới bật `amb_gain_pct_per_c` (đang 0.0). Sau 2 tháng, bằng chứng đã đủ —
   hồi quy gave: **z49: P ≈ 26,4 + 8,9·ΔT; z50: P ≈ 34,8 + 6,1·ΔT**
   (%/°C chênh SP−T_out, fit trên mẫu ổn định |err|<0,4). Hệ số cũ bị bác
   (11,7) nay có số liệu thật thay thế, và quan trọng hơn: **mỗi zone một
   hệ số khác nhau** — không thể có một hằng số chung.
3. **Không phân loại sai số**: mọi độ lệch đều là "err" như nhau, nên trời
   nóng ban ngày bị PID chống lại (integral dồn âm, windup — đúng bug
   28/9/2026), trời lạnh quá trần bị báo lỗi thiết bị.
4. **FE khóa quyền mà BE đã có** (standby %), và BE khóa quyền mà firmware
   không cần (boost ≤60 s — firmware có bimetal 38 °C + latch phần mềm là đủ
   trần an toàn, nếu latch được sửa F6).

---

## Kiến trúc đề xuất: 4 tầng, một luật điều khiển

```
┌──────────────────────────────────────────────────────────┐
│ T4  AN TOÀN (độc lập, không thể bị override bởi T1–T3)   │
│     latch quá nhiệt per-heater [sp+0.5 cut / sp+0.2     │
│     release] · manual clamp 28–35 (F1 ✓) · bimetal 38°C │
│     firmware · deadman boost                             │
├──────────────────────────────────────────────────────────┤
│ T3  PHÂN LOẠI MÔI TRƯỜNG (5-min, từ esp32-6517)          │
│     env_hot      : T_out ≥ SP−0.5 & P đã = 0 & đang     │
│                    nóng hơn SP  → không phải lỗi,        │
│                    freeze integral, banner "Nóng do trời"│
│     capacity_gap : P ≥ 95 & thiếu >1°C & T_out thấp      │
│                    → "trần phần cứng", banner vàng,      │
│                    KHÔNG alert đỏ                        │
│     control_error: còn lại → PID thật sự chịu trách nhiệm│
├────────────────────────────────────────────────────────┤
│ T2  LUẬT ĐIỀU KHIỂN (một class duy nhất)                 │
│     u(t) = clamp( P_ff(t) + PI_correction(e), 0, 100 )  │
│     P_ff(t) = a_zone + b_zone·(SP(t) − T_out(t))        │
│               [+ hiệu lệch giờ nếu cần, từ model]        │
│     PI nhỏ (Kp≈2–3) chỉ sửa phần dư; anti-windup theo    │
│     T3: env_hot/capacity_gap → tích phân đứng yên        │
│     Ramp ngày tuổi: SP(t) do PROFILE sinh (bỏ chip       │
│     bấm tay), giờ thấp điểm tăng/giảm theo lịch profile  │
├────────────────────────────────────────────────────────┤
│ T1  HỌC TỪ DỮ LIỆU (tuần 1 lần, job phụ)                 │
│     Fit a,b per zone per dải-tuổi trên brooder_ambient_  │
│     log + power; lưu brooder_zone_model(id, zone, a, b,  │
│     r2, n, fit_at, age_band). Chỉ tin khi n≥200 & R²≥0.3;│
│     không đạt → giữ model cũ hoặc amb_gain=0.            │
│     Báo cáo "tuần này hệ thống học được gì" cho FE.      │
└──────────────────────────────────────────────────────────┘
```

**Bỏ gì**: IncrementalInverterController (plus-time velocity-form) và
legacy positional PID nhập về MỘT class `ThermalController`. MANIFEST giữ
lại phần hay: latch quá nhiệt, anchor = P_ff do model học (không phải
observer tự ratchet mù). PLUS TIME bỏ hẳn (vốn đã là no-op theater).

**Lộ trình chuyển đổi không rủi ro**: chạy **shadow mode** 1 tuần —
`ThermalController` tính u nhưng không publish, ghi `u_would_send` cạnh
`u_actual` vào ambient_log. So sánh chỉ số ∫|err|dt giữa hai luật trên đúng
dữ liệu đàn kế tiếp; zone 49 đổi trước, z50 theo sau.

---

## Quyền khẩn cấp cho admin (than phiền #3)

1. **Sấy liên tục (boost mở rộng)**
   - `duration_s` 0–4h HOẶC chế độ "tới khi tắt" với **deadman**: hệ thống
     nhắc sau 45′, tự hạ về PID sau 90′ nếu không xác nhận (chống "quên tắt
     rồi ngủ"). Confirm lại dễ: 1 nút.
   - An toàn: T4 latch vẫn cắt ở sp+0.5 °C (độc lập boost) — đây là điều
     kiện tiên quyết để cho phép sấy dài, và nó buộc phải sửa F6 trước.
   - Banner đỏ toàn trang + đếm ngược + ghi audit + push notification khi
     hết deadman / bị latch cắt.
2. **Chờ gà (standby tự do)**: FE thay 4 nút bằng slider 1–100% + 3 nút
   tắt nhanh (BE đã nhận 1–100%, không đổi gì).
3. **Nút khẩn cấp mới** (per-zone): `DỪNG NÓNG NGAY` (mọi heater zone về
   0%, latch tay tới khi admin nhả) — đường tắt duy nhất khi nghi sensor
   nói dối, không phải vòng qua tìm panel.
4. Giữ phân cấp hiện tại boost > standby > auto, sửa nốt: boost/standby
   state phải **persist qua restart server** (hiện in-memory — mất là im lặng).

## Frontend tái thiết (than phiền #2)

1. **MỘT endpoint gộp** `GET /api/brooder/zones/{id}/overview`: zone +
   heaters + sensor freshness + mode/owner + T_out + phân loại T3 + model
   T1 + boost/standby. FE bỏ 7 poller còn 1 poll 5 s (đã lên plan từ
   05/12, nay khớp kiến trúc mới).
2. **Bố cục 3 khối** theo đúng thứ tự câu hỏi của người vận hành:
   - **Khối "Hiện trạng"** — trả lời "chuyện gì đang diễn ra?": đàn mấy ngày
     tuổi · SP mục tiêu vs nhiệt thực đo · T_out · **đang-ai-điều-khiển**
     (AUTO profile / BOOST còn 37′ / STANDBY 12% / MANUAL tới 28/12) · **verdict chip**:
     `ĐẠT CHUẨN` / `NÓNG DO TRỜI (không phải lỗi)` / `THIẾU NHIỆT — TRẦN
     PHẦN CỨNG` / `LỖI ĐIỀU KHIỂN` + sensor tuổi thọ.
   - **Khối "Điều khiển"**: một thẻ duy nhất gồm profile đang áp + nút
     boost (level + duration + liên tục/deadman) + standby slider + danh
     sách heater (mỗi con: temp, %, override riêng, trạng thái latch).
     Xóa panel PLUS TIME/MANIFEST tuning về trang kỹ thuật riêng `/tech`.
   - **Khối "Hiệu quả & Học"**: 1 chart nhiệt+P+T_out chung trục giờ;
     card "tuần này": chỉ số ∫|err|dt, % thời gian đạt chuẩn, số lần tay can thiệp,
     model mới fit (a, b, R²) — chính là "kinh nghiệm từ dữ liệu" nhìn thấy được.

## Sửa nền trước khi cất nóc (nhóm F đã audit)

| Fix | Phục vụ |
|-----|---------|
| F6 latch quá nhiệt cho mọi đường (bỏ boost dài nếu chưa có) | điều kiện an toàn cho sấy liên tục |
| F4 last_power_pct + restore | deadman boost/standby đúng sau restart |
| F7 seed SQL runtime | model/tuning sống qua restart |
| F8 inhibit per-heater (không cả device) | một ch error không giết ch kia |
| F5 chính sách fan-out (cần chọn a/b) | FE per-heater override đáng tin |
| F3 sensor divergence guard | điều kiện để TIN verdict chip |
| (mới) F9: cmd_ack spam 215k dòng power=0 (~1 dòng/4 s/zone) | log learn readable, DB nhẹ |

## Việc cần anh/chị quyết

1. **F5**: zone clear → heater override (a) giữ nguyên, hay (b) zone thắng? — *đề xuất (a)*.
2. **Shadow mode 1 tuần** trước khi đổi luật điều khiển — chấp nhận? (zone
   49 làm trước).
3. **Deadman boost**: 45′ nhắc / 90′ tự tắt — ok hay đổi số?
4. Profile tự động thay chip bấm: từ 26/10 hệ thống gần như thả nổi (SP=22
   post-úm) — đàn tới có dùng profile day-age thật (bo = ngày tuổi từ cycle)
   để hệ tự lớn theo gà, người chỉ can khi bất thường?
5. RTC ESP32: xếp sau cùng (đã ghi trong progress tracker) — đồng ý.

## Thứ tự thực hiện đề xuất

Giai đoạn 0 (xong): F1 clamp 28–35.
Giai đoạn 1 (~1 ngày công): F4, F6, F7, F8, F9 — sửa nền an toàn + log.
Giai đoạn 2 (~1–2 ngày): T1 model fit job + T3 phân loại môi trường + cột
   u_would_send (shadow). Chưa đổi gì thiết bị thật.
Giai đoạn 3 (~2 ngày, sau 1 tuần shadow): ThermalController hợp nhất, đổi
   z49 → z50.
Giai đoạn 4 (~1 ngày): quyền khẩn cấp FE/BE + standby slider + nút dừng nóng.
Giai đoạn 5 (~2 ngày): overview endpoint + trang detail 3 khối.
Giai đoạn 6: đàn mới chạy auto; nhìn "card tuần này" mỗi tuần; RTC khi bàn ESP32 brain.
