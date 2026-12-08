# Brooder — tiến trình sửa logic sưởi

Mở 05/12/2026 sau audit deep-dive `src/iot/brooder_service.py` (~5600 dòng),
`inverter_temp_controller.py`, firmware `esp32_brooder.ino` v2.0.1.

## Spec người vận hành đã chốt (05/12/2026)

1. **Ngưỡng can thiệp thủ công: [28.0, 35.0] °C.** "Không muốn nó quá 35 °C
   và nó không thể dưới 28 °C." Áp dụng cho `manual_setpoint` (node / zone /
   heater). Càng thấp lẫn càng cao đều chặn ở 3 tầng: Pydantic (422), service
   (clamp + log), DB (check constraint).
2. **Cascade tự động KHÔNG kẹp dưới 28.** Profile / day-age vẫn xuống 22 °C
   hợp lệ (gà ≥29 ngày). "Trời quá lạnh / quá nóng bất khả kháng" → đi đường
   profile, không phải manual override.
3. **Mạch RTC cho ESP32 đầu não**: ĐÃ GHI NHẬN, tạm dừng — bàn sau trong
   chủ đề ESP32 brain (cùng batch với dimmer session churn).

## Theo dõi

| # | Fix | Mức nguy | Trạng thái |
|---|-----|----------|------------|
| F1 | Clamp manual_setpoint [28, 35] (đọc + ghi + Pydantic + DB + FE) | 🔴 cao — manual bypass mọi trần | ✅ XONG 06/12 |
| F2 | min_step promotion SAU slew cap trong IncrementalInverterController (lượng tử hóa, đảo chiều cap) | 🟠 thay đổi hành vi | ✅ XONG 06/12 (S1: đảo thứ tự + default 12→1.5, migration 123) |
| F3 | Sensor divergence guard — Tier-1 blend tin 1 sensor nói dối (điểm lỗi đơn) | 🟠 thay đổi hành vi | ⏸ chờ duyệt |
| F4 | `last_power_pct` default 0 → gate keepalive `is None` chết vĩnh viễn; `_load_heaters` không restore power từ `brooder_heater_latest_power` | 🟡 | ✅ XONG 06/12 (S1: Optional + restore từ latest_power) |
| F5 | Zone fan-out ghi đè manual_setpoint của TỪNG heater (kể cả None) — mất override per-heater. Chọn chính sách a/b | 🟡 | ✅ XONG 06/12 (S1 + sửa thêm khi verify: phương án (a) — zone SET chỉ fan xuống heater CHƯA có override; zone CLEAR không đụng heater. Test live z49: heater 60 giữ 30.5 qua set 31 + clear) |
| F6 | PLUS TIME không có overheat latch (ManifestController có, legacy không) — Zone-3 cutoff không chốt | 🟡 | ✅ một phần 06/12 (S1: `t_over_release_c` vào manifest tuning + migration 123; latch cho PLUS TIME chờ S3 ThermalController port) |
| F7 | Seed SQL runtime sai cú pháp (`INSERT ... (id, k=v...) VALUES (1)` — always excepts) ở plus-time :645 + manifest :851 | 🟡 | ✅ XONG 06/12 (S1: `_seed_singleton_tuning` parameterized + migration 123 reconcile drift) |
| F8 | `power_publish_inhibited` toàn device — 1 heater lỗi chặn cả heater còn lại | 🟡 | ✅ XONG 06/12 (S1: gate per-heater trong tick + keepalive) |
| F9 | Log actuator trung thực — `brooder_actuator_log` per-heater, ack UPDATE tại chỗ, xóa 215k rác cmd_ack | 🟡 | ✅ XONG 06/12 (S1: migration 124; live: boost/estop/keepalive đầy đủ dòng, pid_input_c ghi per-heater khi có telemetry) |
| S4 | Quyền khẩn cấp: boost ≤4h/continuous + deadman 45′/90′, e-stop latch (release=require_admin), override sống qua restart | 🟠 | ✅ XONG 06/12 (migration 127; live: boost continuous restore sau kill app_8002 giữa chừng, remind push vào notification_history, estop kéo 0% + release sạch) |
| S2 | Tầng tri thức: thermal_model.py (fit + classify_env), migration 125, jobs env 300s + fit 03:17 VN, test-mode, observer gate | 🟠 | ✅ XONG 06/12 (live: env_state fill z49/z50 `env_hot` đúng cửa nắng, model seed 26.4/8.9 + 34.8/6.1, test-mode 60%×600s persist + actuator_log per-heater + cancel sạch, chặn 422/400 đúng envelope; 59 test mới/pass) |
| S3 | ThermalController hợp nhất: `u = P_ff + kp·e + I` (thermal_controller.py thuần), kill-switch per-zone `brooder_zones.thermal_enabled` (migration 126), observer gate `thermal_owned`, bumpless sync_state_to_dispatched, overheat latch port, 3 fail boost_transition cũ | 🟠 | ✅ code + test XONG 07/12 (543 pass/3 skip; **cutover z49 = ON, z50 = OFF control** — ESP offline nên chưa đo vòng kín, chờ esp32-2588 lên điện) |
| UI | Gộp 3 tầng panel brooder-detail (owner-status → override card + bỏ PLUS TIME toggle theater → aggregate endpoint) | 🟢 | ⬜ sau logic |
| RTC | Tích hợp mạch RTC vào firmware + server | 🟢 | ⏸ hoãn (ESP32 brain) |

## F1 — ✅ HOÀN THÀNH 06/12/2026

**Layers đã dựng** (dải [28.0, 35.0] °C, None = xóa override):
1. `src/iot/brooder_service.py`: `MANUAL_SP_MIN_C/MAX_C` +
   `clamp_manual_setpoint()` (silent, dùng ở 3 read site `current_setpoint`)
   + `_validated_manual_setpoint()` (log + clamp, dùng ở 4 write path:
   `set_manual_setpoint`, `set_zone_setpoint`, `set_heater_setpoint`,
   `register_node`).
2. `src/server/routes/brooder.py`: `NodeRegister` / `SetpointSet` /
   `ZoneCreate` / `ZoneUpdate` → `ge=28, le=35` (SetpointSet dùng chung
   route node :510, zone :2188, heater :1768 — cả 3 route nhận ràng buộc).
3. `scripts/122_manual_setpoint_band.sql` (đã apply): NULL 5 dòng 22 °C
   (rác wizard-test 26–27/10), check constraint zones/heaters 0–45 → 28–35,
   THÊM constraint còn thiếu cho `brooder_nodes`.
4. FE: `brooder-shared.js` export `MANUAL_SP_MIN/MAX_C` + `MANUAL_PRESETS`
   (chip day-age chỉ còn 33.5/32.0/29.5 — dưới 28 thuộc đường auto);
   slider detail 18→28 / 34.6→35; input wizard + sửa zone: min 0 max 45 → 28–35.

**Verify live (06/12, app_8002 restart bằng psutil kill):**
- POST zone 49: 36/45 → 422, 24/−3 → 422, 30 → 200 (zone=30, fan heaters 60/61=30),
  null → 200.
- POST heater 60: 37 → 422, 32 → 200 và DB lưu 32, null → 200.
- POST node esp32-2588: 21 → 422.
- `UPDATE brooder_heaters SET manual_setpoint=26` trực tiếp DB → violation
  `brooder_heaters_manual_setpoint_check` 🔒.
- Sau dọn: zone 49 effective = 33.5 (auto — không cycle gán profile; mode
  `stale` do esp32-2588 đang im lặng, trạng thái có trước F1).

**Ghi chú:** zone-clear fan-out vẫn ghi đè override per-heater (đã tái hiện
khi verify: clear zone 49 xóa luôn 32 của heater 60) — đó chính là **F5**,
chờ chọn chính sách a/b.

**Test suite (06/12):** 107+ passed; `tests/test_boost_transition.py` fail
đúng 3 test (`test_inverter_integral_clamp_prevents_windup`,
`test_inverter_does_not_stay_at_100pct_near_setpoint`,
`test_inverter_conditional_integration_stops_when_saturated`) — **đã fail
y hệt trên HEAD sạch** (verify bằng git stash), KHÔNG do F1. Ba test này
đòi anti-windup clamp trên `InverterTempController` legacy mà code hiện
không có → bằng chứng SỚM cho nhóm F2/F6 (đường legacy). Ghi backlog.

## S2 — ✅ HOÀN THÀNH 06/12/2026

**Đã dựng:**
1. `src/iot/thermal_model.py` (pure): `ZoneModelFit.p_star = a + b·(sp−t_amb)`
   clamp 0–100; `fit_zone_model` OLS trên mẫu steady (|ΔP|<1%/10′, loại
   env_hot + ΔT≤0, chặn slope ≤0), gate n≥200 & R²≥0.30; `classify_env`
   một chiều theo spec: nắng 9–14h/19–21h TRƯỚC tiên (không bao giờ alert),
   sensor_stale, ấm-trời (T_amb≥SP−0.5 & P<15 → env_hot), capacity_gap
   (P≥92 & thiếu>0.5), control_error CHỈ đêm 22–08h + P giữa (10,92).
2. `scripts/125_zone_model_env.sql` (đã apply): `brooder_zone_model`
   (+unique partial is_current, giữ lịch sử fit), `brooder_zone_env_state`
   (PK zone_id, note + fit_note), `brooder_ambient_log.env_class`;
   SEED z49 (26.4, 8.9) / z50 (34.8, 6.1) source='initial'.
3. Jobs trong `HeaterController`: `_env_classify_loop` (300 s, cache
   `_env_state` + UPSERT), `_model_fit_loop` (03:17 VN hằng ngày, hồi quy
   14 ngày từ brooder_ambient_log, fail → giữ model cũ + ghi fit_note,
   thành công → demote+insert trong 1 transaction), `zone_model()` cache
   cho FF S3 (tick không chạm DB). Startup: reload models + spawn tasks
   trong `start()`; cancel đủ 5 task trong `start/stop`.
4. Test-mode: `POST/GET /zones/{id}/test-mode` (0–100%, 60–14400 s,
   duration 0 = hủy), priority **estop > boost > standby > TEST >
   MANIFEST > PLUS TIME** (tick + keepalive + skip-gate + hb_source),
   `_force_test_publish` one-shot, persist kind='test_mode' — restore bỏ
   dòng hết hạn, sống qua restart giữa chừng thí nghiệm.
5. Observer gate (`manifest_observer.py`): `_zone_thermal_enabled` (cache
   60 s, cột chưa tồn tại → False, ship inert tới S3) → `state=
   'thermal_owned'`, KHÔNG đẩy anchor; `_override_active` nay tính cả
   `test_mode`/`emergency_stop`; `log_ambient_samples` stamp `env_class`
   từ cache (kwarg mới, 1 statement UNNEST).

**Verify live (06/12, kill app_8002 → guardian respawn):** env z49/z50 =
`env_hot` "Khung nắng…" đúng 13h VN; GET /env + env_state DB đồng bộ;
model current = 2 dòng seed; test-mode 60%×600 s → override_state còn,
actuator_log 2 dòng `test_mode` p=60 per-heater, cancel → 0 dòng;
envelope 101%→422, 30 s→400, 14401→422. Test toàn suite 06/12: **615
pass / 4 fail** — 3 fail boost_transition có sẵn (backlog S3) +
`test_dual_sht40_api::test_firmware_version_constant` **có sẵn trên HEAD**
(firmware chốt 1.0.3, test vẫn pin "1.0.0" — drift subsystem cảm biến,
chưa sửa vì DB `firmwares` còn 1.0.1 chưa flash; cần operator duyệt chuỗi
version trước).

## S3 — ✅ code/test + cutover 07/12/2026 (vòng kín chờ ESP)

**Đã dựng:**
1. `src/iot/thermal_controller.py` (thuần, không DB/MQTT): `u = clamp(P_ff +
   kp·e_eff + I, u_min, u_max)`. P_ff từ model S2 thay cả anchor lẫn
   ambient-bias; deadband 0.15 °C giữ nguyên shaping ManifestController;
   I clamp [−20, +20]%, **đóng băng khi env_hot/capacity_gap**; slew 2 tầng
   (10% nhanh / 1.5% chậm, ngưỡng 0.4 °C); latch quá nhiệt port nguyên văn
   (sp+0.5 cắt, nhả sp+0.2); `sync_state_to_dispatched` giải ngược
   I := u − P_ff − kp·e_eff → takeover boost/standby/test/estop **bumpless**
   (chính là lớp lỗi khiến 3 test boost_transition fail từ đầu — nay đóng).
2. `scripts/126_thermal.sql` (đã apply): cột `brooder_zones.thermal_enabled`
   default FALSE + singleton `brooder_thermal_tuning` (12 tham số,
   bounds = Pydantic `ThermalTuningRequest`).
3. `HeaterController`: `compute_power_thermal` per-zone (recreate controller
   khi hash tuning đổi), gate `_thermal_enabled_for_heater` trong tick +
   keepalive, `set_thermal_enabled` ghi DB + audit. Routes
   `GET/POST /zones/{id}/thermal` + `GET/PUT /zones/{id}/thermal/tuning`.
4. `manifest_observer`: zone bật thermal → `state='thermal_owned'`,
   **không đẩy anchor** (cache 60 s, cột thiếu → False, inert tới khi migrate).

**Verify live 07/12 (kill app_8002 PID 54832 → guardian respawn 20s):**
`GET /zones/49/thermal` trả model seed 26.4/8.9 + env `ok` + tuning defaults;
`POST enabled=true` → DB z49 `t`, z50 `f` (control), tuning singleton 1 dòng.
**Test suite: 543 pass / 3 skip** (bỏ qua test_dual_sht40_api — firmware
drift chờ duyệt; 3 fail boost_transition cũ đã sửa thành test mới).

**Còn treo (vòng kín):** esp32-2588 TỪ 06/12 ~05:39 UTC offline cả hai zone
(mode stale, 0 telemetry) → chưa quan sát được THERMAL điều khiển thật.
Rollback tức thời: `POST /zones/{id}/thermal {"enabled":false}` (bumpless,
không cần restart). Ghi chú nhỏ: `list_zones` chưa select cột
`thermal_enabled` (FE thấy None) — thuộc khuôn khổ S5.

## F1 — thiết kế ban đầu

### Hiện trạng trước fix
- `manual_setpoint` được trả THẲNG trong 3 hàm `current_setpoint()`
  (node :1121, heater :2581, zone :2823) — không clamp. Trần an toàn
  34.6 °C và 35 °C chỉ áp branch profile. Ghi 40 °C → PID đuổi theo.
- DB live (05/12): **5 dòng manual_setpoint = 22 °C** — zones 49/50 +
  heaters 60/61/65, đặt ngày 26–27/10/2026 (rác wizard-test, đàn C20 đã
  >68 ngày). Check constraint DB hiện cho 0–45.
- Pydantic: `ge=0, le=45` (routes/brooder.py :89, :122, :1269); zone UPDATE
  model (:1278) hoàn toàn không có ràng buộc.
- FE slider: `TEMP_MIN=18`, `TEMP_MAX=MAX_SAFE_C(34.6)`; preset chip
  day-age có 27/25/22 °C — dưới 28 sẽ thành giá trị manual trái spec →
  chip chỉ giữ preset ∈ [28, 35].

### Thiết kế
- Hằng số `MANUAL_SP_MIN_C=28.0` / `MANUAL_SP_MAX_C=35.0` + helper
  `clamp_manual_setpoint()` (silent — read site chạy mỗi 2–4 s; write site
  tự log khi giá trị bị kẹp).
- Clamp ở CẢ đọc (defense-in-depth cho giá trị stale) lẫn ghi.
- Migration 122: NULL các manual_setpoint ngoài dải (dọn 5 dòng 22 °C),
  đổi check constraint zones/heaters → [28,35], THÊM constraint còn thiếu
  cho `brooder_nodes`.
- Sau migration, zones 49/50 rơi về cascade tự động (profile/day-age ≈ 22
  cho đàn già) — đúng ý "bất khả kháng đi đường profile".

## F2+ — ghi chú audit rút gọn (chi tiết trong transcript 04–05/12)

- **F2**: `if 0.0 < delta_u < min_step: delta_u = min_step` chạy SAU slew
  cap `±max_delta` → min_step có thể vượt trần cap; và mọi hiệu chỉnh nhỏ
  bị đẩy lên đúng min_step (lượng tử hóa 12%/nhịp).
- **F3**: Tier-1 blend Heater-bound + zone-shared với LPF α=0.3; một sensor
  treo giá trị cũ (still "fresh" < 120 s) kéo setpoint-temperature sai, không
  có guard so sánh thành viên.
- **F4**: `Heater.last_power_pct: int = 0` (không bao giờ None) làm gate
  keepalive `is None` (:4667) thành dead code; reload mất công suất gần nhất.
- **F5**: `set_zone_setpoint` fan `[None]` xóa sạch override per-heater —
  a) giữ nguyên heater override khi zone=None, hay b) zone luôn thắng?
- **F6**: plus-time chỉ có cutoff tức thời `temp >= sp + t_over` → min_output,
  nhả ngay khi temp hạ 0.1 °C; ManifestController đã có latch chuẩn (sp+0.5
  trigger, sp+0.2 release) — mang latch sang incremental.
- **F7**: câu seed tuning runtime ghép chuỗi `k=v` vào danh sách cột → SQL lỗi,
  except nuốt → sau restart mất tuning đã sửa qua UI (đã dính: kd DB=25 ≠ seed
  SQL=20 — may mà seed gốc từng fail nên giá trị Python thắng).
- **F8**: `any(h.power_publish_inhibited) → return` trong `_tick_device_heaters`
  chặn cả channel lành của cùng device.
