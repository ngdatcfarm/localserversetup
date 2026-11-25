# PLUS TIME — bộ tham số & cách chỉnh

Áp dụng cho `IncrementalInverterController` (`src/iot/inverter_temp_controller.py`),
bộ điều khiển nhiệt độ **duy nhất** của zone heater kể từ 2026-09-30.

Mục đích của tài liệu: mỗi tham số đều phải trả lời được *"nó là cái gì, lấy
số liệu nào để chọn, chỉnh theo thứ tự nào"*.

> ### ⚠ Đọc trước: đây là MÔ HÌNH, không phải FIT
>
> File này chỉ liệt kê **tham số do con người quyết định** — quyết định thiết
> kế, làm một lần rồi để đó.
>
> **Có những thứ KHÔNG thuộc file này** và tuyệt đối không được hardcode:
>
> | Không ở đây | Vì sao | Ai biết |
> |---|---|---|
> | **`P*`** (công suất cân bằng) | Đổi theo mùa, tuổi gà, số con, cách đặt cảm biến, hiệu suất heater | **bộ điều khiển tự ước lượng** từ `dT/dt` của chính nó |
> | **`G`** (gain cây, °C/phút/%P) | Hằng số vật lý, đổi theo mùa và zone | **bộ điều khiển tự đo lại** |
> | Bảng `P*` theo giờ | Số đo 7 ngày của zone 49 cuối tháng 9 | chỉ làm **prior** khởi tạo + biên kẹp |
>
> Nếu ta đóng bảng tra cứu rồi chạy theo, hệ thống sẽ hỏng ngay khi gà lớn
> thêm, úm rộng thêm, đổi cảm biến, đổi heater, sang mùa, hay sang zone khác.
> Đó là tư duy **fit**, không phải mô hình. Xem
> [`plus-time-discussion-log.md`](plus-time-discussion-log.md) §16.

**Lưu ý về `auto-tuner`:** bản nháp đầu file này từng viết *"thay phần đoán bằng
tay bằng một bộ auto-tuner chạy trên `brooder_power_history`"*. **Ý đó bị rút
lại.** Fit tham số từ lịch sử là hình thức tinh vi nhất của tư duy fit. Thứ cần
build không phải tuner, mà là **ước lượng tự học** cho `P*` và `G` *bên trong*
bộ điều khiển.

---

## 1. Luật điều khiển

Mỗi tick (~5 s), với `err = setpoint − temp` (đơn vị °C):

```
# 1. Kênh trim — chỉnh lệch tích luỹ, bị trần
trim = Kp·(e−e_prev) + Ki·e·dt + Kd·(e−2·e_prev+e_prev2)/dt
trim = clamp(trim, ±trim_rate_pct)

# 2. Kênh drive — tốc độ thay đổi công suất mong muốn
excess = max(0, |err| − deadband_c)
rate   = max_delta_per_cycle · min(1, excess / (t_band_c − deadband_c))
if err < 0:              # phía nóng (temp > setpoint) → cắt nhanh hơn
    rate  ×= descent_scale

# 3. Cộng lại, giới hạn bằng slew
ΔU = clamp(trim + sign(err)·rate, ±max_delta_per_cycle)

# 4. Sàn bước — bất kỳ ΔU nào khác 0 mà nhỏ hơn min_step_pct
#    thì nâng lên đúng min_step_pct (cùng chiều).
#    ΔU = 0 thì giữ nguyên — sàn không tự sinh hành động.
min_step = min(min_step_pct, max_delta_per_cycle)
if 0 < ΔU < min_step: ΔU = +min_step
if -min_step < ΔU < 0: ΔU = -min_step

U = clamp(U_prev + ΔU, min_output_pct, max_output_pct)
```

Ngoài ra: vượt `setpoint + t_over_c` → **snap thẳng** về `min_output_pct`,
không slew, xóa lịch sử lỗi.

Điểm quan trọng: `Kp·(e−e_prev)` là **rate term**, không phải positional term.
Cây cảm biến chậm, mỗi tick chỉ đổi ~0.05 °C, nên `14 × 0.05 ≈ 0.7%`.
Đó là lý do bộ cũ bò **+1%/tick** ở dưới `t_band` — nguyên nhân thật của
"leo nhiệt quá chậm", **không** phải slew.

---

## 2. Từng tham số

| Tham số | Đơn vị | Nó là cái gì | Cách chọn số |
|---|---|---|---|
| `deadband_c` | °C | Sai số mà controller cố tình bỏ qua. Trong vùng này kênh drive = 0, chỉ còn trim. | **Đặt theo dung sai vật lý**, không phải theo đường cong đẹp. Zone 49 chịu ±0.2 °C → `0.20`. Nhỏ hơn nhiệm sự chẩn đoán của sensor là vô nghĩa. |
| `t_band_c` | °C | Sai số mà tại đó drive chạm trần (`rate = max_delta_per_cycle`). | Phải **lớn hơn deadband nhiều** — nếu gần bằng, controller bão hoà quá sớm và mất dự trữ công suất để sửa sai số. Quy tắc thực nghiệm: `t_band ≈ 4×deadband`. |
| `max_delta_per_cycle` | % | Trần của ΔU mỗi tick — bậc thang dốc nhất mà thiết bị chịu được. | Lấy từ **giới hạn cứng phần cứng/inverter**, không lấy từ "cảm thấy ổn". Zone 49: 20 %/tick @5 s = 240 %/phút. |
| `descent_scale` | × | Nhân tố tăng tốc phía **nóng** (`err < 0`, temp > setpoint). | Đặt theo **bất đối xứng của rủi ro**: cắt công suất rẻ và an toàn, cộng lại thì đắt và tiêu tốn thời gian vì cây chậm. Overshoot 0.2 °C vô hại; undershoot làm lạnh đàn. Zone 49 đo được: 0→90 % mất 450 s lên, 20 s xuống. → `1.5–2.0`. `1.0` = đối xứng tuyệt đối. |
| `trim_rate_pct` | % | Trần của riêng kênh trim. | Đây là **van an toàn của kênh trim**. Nếu Kp/Ki/Kd bị chỉnh sai và trim phát điên, tham số này giữ cho nó không phá hệ thống. `0` = đóng băng cứng (hành vi cũ). **Lưu ý tương tác:** nếu `min_step_pct > trim_rate_pct` thì sàn bước thắng — `trim_rate_pct` không còn có tác dụng bên trong band. |
| `min_step_pct` | % | Sàn bước: nhỏ nhất một lần PID được phép nhúc công suất, **mỗi channel**. | Lấy từ **ngưỡng nhiệt lượng thực tế của sợi carbon**, không lấy từ độ chính xác số. Dưới ngưỡng này, thay đổi là "ảo" — con số đổi, nhiệt không đổi. Zone 49: nâng lên **12 %/channel** sau khi 6 % vẫn bị thấy là quá mịn. Đây là tham số chống leo 1 %/tick. Luôn bị chặn bởi `max_delta_per_cycle`. `0` = tắt. |
| `Kp` | — | Hệ số P của trim, trên **độ dốc** của err. | Bù lỗi tích luỹ khi có nhiễu/độ trễ. Bắt đầu nhỏ (14) và tăng cho tới khi nhìn thấy nhiễu trong tín hiệu công suất. |
| `Ki` | 1/s | Tích phân err × dt. | Chỉ dùng để **xoá lệch dài hạn** (ví dụ sensor lệch 0.1 °C). Giữ rất nhỏ. Cảnh báo: giá trị lớn ở đây tích luỹ nhanh vì `dt` là giây, không phải phút. |
| `Kd` | — | Vi phân err — phanh khi err đổi dấu. | D-term là thứ **gây ra** chuyển động bất thường, không phải thứ gây ra nó. Xem mục 4. |
| `t_over_c` | °C | Ngưỡng snap về `min_output_pct`. | Phải lớn hơn **biên dao động quan sát được** của zone, nếu không controller snap 0 % giữa chừng. Đo trước rồi mới đặt (mục 3). |
| `ramp_rate_c_per_min` | °C/phút | Tốc độ dồn setpoint nội bộ sau khi thoát boost/standby. | Nhỏ = vào lại mềm. Không phải tham số cần chỉnh gấp. |
| `min_output_pct` / `max_output_pct` | % | Chặn cứng đầu ra. | `max_output_pct` quyết định **headroom** — mà headroom quyết định tốc độ sửa sai số (`discussion-log` §15). Zone 49 chạy 100 % trong 41 % thời gian ban đêm → headroom về cơ bản bằng 0. Xem §12.5-1 (thang 200 %). |

> **Bảng trên không chứa `P*` — và đó là cố ý.** `P*` là *trạng thái ước lượng*,
> không phải tham số. Tương tự `G`. Xem mục cảnh báo ở đầu file và `discussion-log`
> §16.1. Nếu sau này thấy ai định thêm `P*` vào đây — đó là dấu hiệu đã quay
> lại tư duy fit.

---

## 3. Quy trình chỉnh (đã dùng cho zone 49, 2026-09-30)

**Bước 1 — Đo trước, chỉnh sau.** Không đo thì không có căn cứ để đổi bất kỳ
tham số nào. Lấy từ `brooder_power_history`:

```sql
SELECT power_pct, setpoint_c, pid_input_c, source, created_at
FROM brooder_power_history
WHERE zone_id = 49
  AND created_at > now() - interval '30 minutes'
ORDER BY created_at;
```

`err = pid_input_c − setpoint_c` (cơ sở dữ liệu lưu ngược dấu so với controller).

**Bước 2 — Đặt `deadband_c` theo dung sai vật lý.** Zone 49: ±0.2 °C → `0.20`.

**Bước 3 — Đặt `t_band_c = 4 × deadband_c`** → `0.8`. Đây là tham số gây
dao động nhiều nhất: quá nhỏ thì controller bão hoà ở sai lệch nhỏ.

**Bước 4 — Đặt `descent_scale` theo bất đối xứng đo được**, không theo cảm
tính. Zone 49 cần 1.5.

**Bước 5 — Đặt `t_over_c` SAU khi đã thấy biên dao động thật.** Giá trị phải
vượt trên p95 của |err|. Ban đầu đặt 0.5 khi biên mới là ±0.28 → snap 0 %
sau mỗi lần vượt. Đo lại rồi mới siết.

**Bước 6 — `Kp`/`Ki`/`Kd` để nguyên.** Chỉ đụng tới khi các bước trên đã ổn
định. Đây là bước cuối cùng, không phải bước đầu tiên.

**Bước 7 — Đo lại cùng cửa sổ 30 phút, so sánh.** Ghi lại cả hai bảng số.

### Kết quả đo trước / sau (zone 49)

Cùng một phép đo, cửa sổ 30 phút trước vs 4 phút ngay sau khi đổi:

| | Trước | Sau |
|---|---|---|
| `deadband_c` / `t_band_c` / `descent_scale` | 0.12 / 0.40 / 2.0 | 0.20 / 0.80 / 1.5 |
| err min | −0.359 | −0.218 |
| err p05 | −0.281 | −0.214 |
| err p50 | +0.065 | −0.203 |
| err p95 | +0.482 | −0.174 |
| err max | +0.501 | −0.172 |
| \|err\| > 0.5 | 2/666 | 0/84 |
| **Dải công suất** | **0 – 100 %** | **23 – 33 %** |
| Dòng audit `pid_heartbeat` | 52 | 0 |

Điểm cần hiểu về "sau": trung điểm err là **−0.203**, tức controller-side
`err = +0.203` — vừa đúng bằng `deadband_c`. Kênh drive = 0, chỉ còn trim
giữ. Đây là **điểm cân bằng dự kiến**, không phải lệch: công suất hạ cố
định ~28 % là mức giữ nhiệt thật của zone đó. Dao động biên độ 0.05 °C.

Dải công suất co lại từ 0–100 % xuống 23–33 % là kết quả quan trọng nhất:
controller không còn "đập sàn / đập trần" mỗi vài phút nữa.

---

## 4. Những cách chỉnh sai đã mắc phải (đừng lặp lại)

- **Tăng Kp để "leo nhanh hơn".** Kp nhân với **độ dốc** của err. Cây chậm
  thì độ dốc nhỏ, Kp lớn cũng vô dụng. Muốn leo nhanh thì tăng
  `max_delta_per_cycle` hoặc **giảm `t_band_c`** — đó là kênh thực sự
  điều khiển tốc độ.
- **Tăng `descent_scale` để phía nóng "mạnh hơn".** Được, nhưng đừng để
  `t_band_c` nhỏ cùng lúc — sẽ snap 0 % rồi vọt ngược lên, tạo dao động
  0↔100 %.
- **Để D-term tạo ra chuyển động nhanh.** Bản cũ trông "phản ứng nhanh" ở
  phía nóng nhờ **spike D-term** lúc err đổi dấu, kẹt ΔU ở −20 %/tick. Đó
  là tai nạn, không phải thiết kế. `descent_scale` thay thế nó một cách có
  chủ đích.
- **Đặt `t_over_c` nhỏ hơn biên dao động thật.** Controller sẽ snap 0 %
  giữa lúc đang ổn.
- **Tinh chỉnh Kp để đạt một bước nhỏ.** Trên sợi carbon, bước dưới
  `min_step_pct` không tồn tại về mặt nhiệt. Mọi nỗ lực "chỉnh mượt hơn"
  bằng cách giảm ΔU chỉ tạo ra con số đẹp, không tạo ra nhiệt — đàn gà vẫn
  lạnh. Muốn mượt thì phải giảm **tần suất** hành động, không phải giảm
  **biên độ** hành động.

## 4b. Vì sao cần sàn bước (bằng chứng thực tế)

Sau khi siết `deadband 0.12→0.20 / t_band 0.4→0.8 / descent 2.0→1.5`, zone 49
**ổn định quá mức**: công suất rơi về **0–1 %** và đứng đó. Sai số dừng ở
−0.20…−0.23, tức controller-side `err ≈ +0.20` — đúng bằng `deadband_c`, nên
kênh drive = 0 và kênh trim (trần 2 %) **không đủ bù nổi sai số dư**.

Nhưng 0–1 % trên sợi carbon **không làm nóng được gì**. Con số 28 % mà ta
tưởng là điểm cân bằng thực ra chỉ là điểm mà controller *đang cố bò tới*,
và nó không bao giờ tới nổi. Zone lạnh dần trong im lặng.

Đây chính là lý do `min_step_pct` tồn tại: khi kênh drive = 0, kênh trim
vẫn phải nhúc công suất **một cách có ý nghĩa**, hoặc không nhúc gì cả.
Nhúc 1 % là nói dối cả hai bên — cả controller lẫn người vận hành.

---

## 5. Thứ KHÔNG nên tự động hoá, và dữ liệu để tự ước lượng

Bản nháp đầu file này từng đề xuất thay phần "đoán bằng tay" bằng một bộ
**auto-tuner** fit tham số từ `brooder_power_history`. **Ý đó bị rút lại.**
Fit tham số từ lịch sử là hình thức tinh vi nhất của tư duy fit: nó tối ưu
trên dữ liệu quá khứ rồi đóng băng kết quả, và hỏng ngay khi zone đổi.

**Chia làm hai việc khác nhau:**

| | Cách làm | Ai quyết định | Ví dụ |
|---|---|---|---|
| **Tham số thiết kế** | đo một lần, chốt, không ai sửa nữa | con người | `τ`, `deadband_c`, `t_band_c`, `descent_scale` |
| **Trạng thái của cây** | **tự ước lượng liên tục, trong bộ điều khiển** | hệ thống | `P*`, `G` |

Bảng dưới đây chỉ nói về nhóm thứ nhất. Dữ liệu cho nhóm thứ hai nằm ở
`discussion-log` §16.2–16.3, và cần một nguồn khác:

| Cần ước lượng | Nguồn tín hiệu | Ghi chú |
|---|---|---|
| `P*` | `dT/dt` tại công suất đang chạy: `dT/dt > 0` ⟹ cân bằng cao hơn `P` | Tự thích nghi với gà, không gian, heater, mùa |
| `G` | hệ số của `dT/dt` theo `P` | nhiễu lớn hơn tín hiệu ~4× → phải lọc dài |

**Chặn cản về dữ liệu (đã được sửa 2026-09-30):** `brooder_power_history` với
`source='plus_time'` chỉ ghi **khi công suất đổi**, giãn ~60 s. **Không được
suy ra hành vi từng tick từ các dòng liên tiếp trong bảng này.**

> Nhưng bản ghi tick-resolution **đã tồn tại sẵn**: `sensor_data.sensor_type =
> 'brooder_power'` ghi **đúng 5,00 s**, ghép 1:1 với `brooder_temp` trên
> `esp32-2588` (~31.400 cặp mẫu / 48 giờ). Kiểm tra `discussion-log` §14.0.
> Bản nháp trước đây kết luận nhầm rằng thiếu bản ghi này, vì chỉ tra
> `brooder_power_history`.

| Tham số thiết kế | Phép đo thay thế |
|---|---|
| `deadband_c` | Dải `|err|` mà operator coi là "ổn" — suy ra từ phân bố lịch sử `sensor_data` + setpoint. |
| `t_band_c` | Sai lệch ổn định + ngân sách dự phòng công suất. |
| `descent_scale` | **Tỉ lệ thời gian thật giữa lúc leo và lúc xuống** ở cùng một biên độ err. |
| `t_over_c` | p95/p99 của `|err|` trong 30 ngày. |
| `max_delta_per_cycle` | **Không lấy từ "cảm thấy ổn"** — lấy từ `headroom/τ`, xem `discussion-log` §15.3. Hiện đang lệch 240×. |
