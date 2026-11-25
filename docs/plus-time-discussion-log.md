# PLUS TIME — nhật ký bàn luận & thiết kế

Tài liệu này vừa là **nhật ký làm việc** của phiên 2026-09-30, vừa là **nơi trao đổi
thiết kế** cho những gì chưa quyết định. Mục tiêu: mọi quyết định sau này đều
phải truy ngược được về một lập luận đã được ghi ở đây.

Kèm theo: [`plus-time-tuning.md`](plus-time-tuning.md) — bảng tham số, quy trình
chỉnh, cách chỉnh sai. File này không lặp lại bảng đó.

---

> ## ⚠ NGUYÊN TẮC CHỈNH — đọc trước mọi thứ khác
>
> **Cái chúng ta đang xây là một MÔ HÌNH, không phải một đường FIT.**
>
> Bộ điều khiển phải là một mô hình đầu não chỉ huy cho zone: nhìn tình
> huống hiện tại rồi **tự quyết định** nên tăng hay giảm bao nhiêu công suất
> để duy trì setpoint — kể cả khi chưa từng thấy tình huống đó.
>
> **Lịch sử là *prior* (dự đoán ban đầu), không phải *truth*.** Số đo được từ
> quá khứ dùng để **khởi tạo** và để **kẹp** — không dùng để quyết định.
>
> Dấu hiệu của việc quay lại tư duy FIT — phải chặn lại ngay khi thấy:
> - đóng bảng tra cứu theo giờ / theo setpoint rồi chạy theo;
> - biến một con số đo được thành hằng số cứng trong code;
> - gọi một tham số là "cần chỉnh" khi thực ra nó là **hằng số vật lý của cây**;
> - xây `auto-tuner` fit tham số từ `brooder_power_history` — đây là hình thức
>   tinh vi nhất của cùng một lỗi.
>
> **Phép thử:** hệ thống có còn đúng khi gà lớn thêm, úm rộng thêm, đổi cảm
> biến, đổi heater, sang mùa khác, sang zone khác không? Nếu câu trả lời là
> không — thì đó là fit, không phải mô hình.
>
> Xem mục nguyên tắc này được chỉnh sau ở **§16**.

---

## 0. Nguyên tắc làm việc (thống nhất từ đầu phiên)

> **Đo trước, chỉnh sau. Không suy luận rồi hành động.**

Có hai lần trong phiên này tôi kết luận từ suy luận thay vì đo, và cả hai đều
sai theo hướng ngược nhau:

1. Tôi nói bước 12% "đang gây hại". Không có số liệu nào chứng minh điều đó.
   Đo ra thì nhiệt giữ **±0.36 °C, lệch trung bình 0.001 °C** — rất tốt.
2. Tôi nói vòng lặp "không có quyền lực ở nhịp 5 giây, đang điều khiển bằng
   nhiễu" và suy ra cần viết lại toàn bộ thuật toán. Số đo đúng, **kết luận sai**:
   `deadband_c` đã chặn kênh drive về 0 trong băng, nên vòng lặp hầu như không
   hành động. Nó *không quyền lực* và *không gây hại* — cùng một sự thật.

Bài học: một phép đo đúng có thể dẫn tới kết luận sai nếu bỏ qua bối cảnh kiểm
soát. Phải hỏi "con số này có được dùng để làm gì" trước khi kết luận.

---

## 1. Nhật ký phiên 2026-09-30

### 1.1 Thay đổi thuật toán

| Việc | Kết quả |
|---|---|
| Thay luật Zone1/Zone2 nhị phân bằng luật tốc độ liên tục | Sửa vấn đề leo 1 %/tick |
| Thêm `descent_scale` | Cắt nhanh hơn leo — bất đối xứng theo rủi ro |
| Thêm `trim_rate_pct` | Van an toàn cho kênh trim |
| **PLUS TIME thành mặc định, bỏ PID positional** | Chuỗi ưu tiên: boost > chờ gà > PLUS TIME |
| Sửa nhãn `pid_heartbeat` sai | Trước đây mọi heartbeat PLUS TIME bị gắn nhãn `pid`, nhìn như hai controller đang đánh nhau |
| Thêm `min_step_pct` | Bước tối thiểu có ý nghĩa |

### 1.2 Hai quyết định đã bị đảo ngược trong phiên

- **Tăng `descent_scale` + siết `t_band_c`:** tin rằng đang chạy ổn. Đo thì
  zone rơi vào kẹt **0–1 %**. Hóa ra không phải do siết, mà do **thiếu bước
  tối thiểu** — cả hai đều là triệu chứng của cùng một việc.
- **Đề xuất viết lại luật điều khiển (ngưỡng kép + vòng trong tìm cân bằng):**
  đề xuất trên lập luận "vòng lặp điều khiển bằng nhiễu". Người vận hành bác
  bỏ, và **bác bỏ đúng**. Xem mục 6.

### 1.3 Trạng thái đang chạy (đã xác nhận với server)

```
min_step_pct 12.0   descent_scale 1.5   deadband_c 0.20   t_band_c 0.80
max_delta_per_cycle 20   t_over_c 0.5   kp 14   ki 0.12   kd 25
```

Kết quả đo 20 phút trên zone 49: err −0.358…+0.283, trung bình **−0.001 °C**,
**378/378 mẫu trong ±0.5 °C**. Người vận hành xác nhận hài lòng. **Hệ thống đang
ổn — không động vào logic hiện tại.**

---

## 2. Đặc tính hệ thống đo được

Những con số này là nền cho mọi thảo luận về mô hình. Tất cả đo trên zone 49.

| Đại lượng | Giá trị | Cách đo |
|---|---|---|
| Quét 0→100% công suất | **0.03 °C / 50 giây** | `brooder_power_history` 17:58–17:59 |
| Dải công suất 20 phút | 0–100 %, TB 48.7 % | |
| Quãng đường công suất | ~5.664 đơn vị %/giờ ≈ **57 lần toàn dải/giờ** | |
| Thời gian ghim 0% / 100% | 12 % / 10 % thời gian | |
| Sai số giữ được | ±0.36 °C, lệch TB 0.001 °C | |

**Hệ quả quan trọng:** nhịp tick 5 giây **không có quyền lực nhiệt**. Một bước
công suất bất kỳ ở 5 giây đều không tạo ra thay đổi nhiệt đo được. Hệ quả thứ
hai: **số liệu đang trải ngang sạch là nhiễu đo của SHT40** (sai số ±0.1 °C,
phân giải 0.05 °C) — nên bất kỳ mô hình nào dùng `dT/dt` ở cửa sổ ngắn đều vô
dụng. Cửa sổ hợp lệ là **vài phút**, không phải vài giây.

### 2.1 Một xung đột thật, chưa xử lý

`min_step_pct = 12` **giết luôn cơ chế tích phân**:

```
Ki × err × dt = 0.12 × 0.05 × 4 = 0.024 %/tick
→ cần ~20 phút mới tích lũy đủ 6 %
→ nhưng sàn nâng bất kỳ giá trị khác 0 lên 12 %
→ tích phân chỉ có hai trạng thái: 0 hoặc 12 %. Không bao giờ hội tụ.
```

Sàn 12 % ta thêm để có **quyền lực nhiệt thật**. Nhưng tích phân hội tụ chính
là cách duy nhất để dựng neo mà **không cần mô hình** (xem mục 5). Sàn chặn
đúng cái cơ chế có thể giúp ta không cần quyền lực lớn nữa.

Đây **không phải mâu thuẫn logic** — chỉ là cái nghẽn cần biết khi nào bắt
đầu dựng neo.

---

## 3. Bài toán mở: thiếu neo công suất

Hệ thống hiện tại là **1DOF**: công suất chỉ được quyết định từ *sai số quá
khứ*. Nó không có ý tưởng "bây giờ cần bao nhiêu".

**Hiện tượng:** sau một chu kỳ ủ ấm, công suất tăng tới đỉnh rồi tụt rồi lại
leo — trong khi nhiệt vẫn đúng. Đây không phải lỗi. Đó là **đặc trưng của 1DOF**:
mỗi lần gặp nhiễu nó phải đi săn tìm lại điểm cân bằng bằng phản hồi, và con
đường đi săn **luôn biến thiên lớn**.

### 3.1 Neo vật lý gồm hai thành phần rất khác nhau

Cân bằng nhiệt chuồng:

```
C · dT/dt = P·η  +  Q_gà  −  UA·(T − T_amb)
```

- **`UA·(T − T_amb)` — tổn thất vỏ bọc.** Đổi chậm theo thời tiết, mùa vụ.
  Có thể dự đoán nếu đo được nhiệt môi trường.
- **`Q_gà` — nhiệt chuyển hóa của đàn.** Đổi mạnh khi gà èn nhau. **Đây chính
  là nguồn của hiện tượng nhảy công suất.**

Thành phần thứ hai là nhiễu mà vòng hồi tiếp **luôn chậm hơn**, vì phải chờ
nhiệt lệch mới động được.

---

## 4. Đề xuất thí nghiệm nhận dạng (có công thức)

Ý tưởng của người vận hành: **1 giờ làm 2 lần đo** — nâng nhiệt lên trên
setpoint một chút, quan sát tốc độ nguội, suy ra công suất bù trừ.

Ý tưởng này **đúng về mặt nhận dạng hệ thống**, và có thể làm chính xác hơn
một lần đo đơn lẻ — đây là điểm cần nói rõ:

### 4.1 Vì sao MỘT lần đo không đủ

Giữ công suất `P` cố định và để nhiệt tự nguội, ta thu được **nhiều** cặp
`(T, dT/dt)` chứ không phải một, vì T đổi liên tục còn T_amb gần như đứng yên
trong ~30 phút. Quan hệ giữa chúng là **tuyến tính**:

```
dT/dt = a + b·T ,   b = −UA/C ,   a = (P·η + Q_gà)/C
```

Một đường thẳng có 2 tham số → **một lần đo suy giảm cho đủ 2 tham số**. Đó là
ý do phương án này khả thi.

Sau đó:

```
UA    = −b·C
Q_gà  = a·C − P·η
P*    = [ UA·(T_set − T_amb) − Q_gà ] / η
      = P + C·[ −b·(T_set − T_amb) − a ] / η
```

`C/η` (độ nhạy của zone, °C trên mỗi % công suất) đo được riêng — đó chính là
hệ số 0.03 °C/50 s ở mục 2.

### 4.2 Ba cảnh báo nghiêm trọng

**(a) Hiện tượng mà ta đang đo lại thay đổi chính nó.**
`Q_gà` **không hằng số trong lúc đo**. Khi chuồng nguội đi, gà **èn chặt hơn**
→ sinh nhiệt nhiều hơn → nhiệt giảm chậm hơn. Đây là **vòng phản hồi dương
bên trong phép đo**: phần "tổn thất" mà ta ước lượng sẽ nuốt một phần phản
ứng của gà. Mô hình sẽ lệch theo hướng *đánh giá thấp* tổn thất.
→ *Giảm thiểu:* fit trên cửa sổ ngắn (~10 phút, Q_gà gần hằng), và **trung bình
hoá nhiều lần thí nghiệm** thay vì tin một lần.

**(b) Cái giá phải trả là nhiệt độ của gà.**
Cố ý đẩy nhiệt vượt setpoint 2 lần/giờ = đàn gà chịu 2 chu kỳ dao động nhiệt
mỗi giờ. Với gà con, **tính đồng đều nhiệt độ quyết định đồng đều lớn n**. Vài
ngày đầu nuôi là lúc điều này quan trọng nhất.
→ Đây là điểm cần người vận hành quyết, không phải điểm tôi tự quyết.

**(c) Chi phí chuyển mạch.**
Hiện hệ thống đã quét toàn dải **57 lần/giờ**. Hai lần thí nghiệm chủ động mỗi
giờ là **không đáng kể** so với cái đang diễn ra. Nói cách khác: vấn đề này
không mới — hệ thống đã trả tiền cho nó rồi mà không nhận ra.

---

## 5. Kiến trúc hai tầng — nhận xét

Đề xuất: giữ nguyên logic cơ bản làm tầng dưới; thêm "bộ não" tầng trên có
**quyền điều chỉnh neo** khi nhiệt nằm lânh setpoint.

**Cấu trúc này đúng.** Lý do cụ thể, không phải mỹ quan:

Tầng trên **chỉ có tác dụng bên trong băng deadband**. Ở đó tầng dưới gần như
không làm gì, nên tầng trên gần như miễn phí — mà nhiệt vẫn được giữ. Đó là
điều kiện lý tưởng để thêm một tầng quyết định mà không đánh đổi an toàn.

**Điều kiện an toàn then chốt:** tầng trên là **mở vòng**, nên nó *tiêm* sai số
vào hệ thống thay vì sửa. Mô hình sai là rủi ro thật.

→ Điều kiện đề xuất: **neo luôn bị kẹp trong một dải quanh công suất mà tầng
dưới đang chạy** (ví dụ ±20 %, và luôn trong 0–100 %). Khi đó một bộ não hỏng
hoàn toàn cũng chỉ gây sai số tối đa 20 %, mà tầng dưới sửa được ở tốc độ bình
thường. **Bộ não không bao giờ là lớp bảo vệ cuối cùng.**

### 5.1 Xung đột với sàn 12 % (nối với mục 2.1)

Nếu tầng trên dùng tích phân chậm để dâng neo, nó sẽ bị sàn 12 % nghiền nát.
Nếu tầng trên dùng mô hình từ thí nghiệm nhận dạng, nó **không bị sàn ảnh
hưởng** — vì nó đặt neo trực tiếp, không phải điều chỉnh dần.

→ Nghiêng mạnh về **mô hình tường minh (2.5B) hơn tích phân (2.5A)**, chính vì
nó tránh được xung đột sàn bước. Đổi lại phải chấp nhận rủi ro mở vòng, và
đó là lý do cần kẹp neo trong dải an toàn ở trên.

---

## 6. Những gì đã cân nhắc và không nên đề xuất lại

| Ý | Phán đoán | Lý do |
|---|---|---|
| Viết lại luật: ngưỡng kép 0.1/0.2 + vòng trong giải cân bằng từ `dT/dt` | **Đã bác bỏ** | `deadband_c` **đã là** một trigger Schmitt đối xứng ±0.2 và đang giữ nhiệt rất tốt (±0.36 °C). Chỉ là tinh chỉnh, không phải cứu. |
| Tăng `descent_scale` / siết `t_band_c` để hết kẹt 0–1 % | **Sai nguyên nhân** | Kẹt 0–1 % do **thiếu bước tối thiểu**, không phải do cấu hình band. |
| Coi nhịp 5 s là đơn vị quyết định | **Sai** | Đúng về mặt nhận dạng (0.03 °C/50 s) nhưng vòng lặp đã bị băng chặn nên không dùng sai nhịp đó. |

---

## 7. Hiện trạng dữ liệu (đã kiểm tra)

| Cần | Có không |
|---|---|
| Lịch sử công suất | ✅ 174.008 dòng cho zone 49 |
| Cảm biến nhiệt trong chuồng | ✅ 2 SHT40 (`esp32-6796`, `esp32-6798`) |
| **Cảm biến nhiệt môi trường ở barn-05** | ❌ **Không có** |
| Cảm biến môi trường ở barn khác | ✅ 5 barn (`esp-80433`, `esp-78867`, `esp-41399`, `esp-54420`, `esp-87317`) — hạ tầng có sẵn, barn-05 chưa lắp |
| `sensor_data.brooder_day_age` | ⚠️ **Cột có, nhưng 0 dòng được ghi** |
| Tuổi gà / số gà theo thời gian | ⚠️ Có thể join từ `cycles.start_date`, `cycles.current_count` |
| Ghi audit **mỗi tick** | ❌ `brooder_power_history` chỉ ghi **khi công suất đổi** |

**Hai thiếu sót này chặn mô hình `Q_gà`:** không có T_amb thì môi trường bị
nhét vào hệ số `UA` và không tách được với nhiệt gà; không có tuổi gà thì không
biết nhiệt chuyển hóa đang lớn hay nhỏ.

---

## 8. Khuyến nghị: đo trước, đừng thí nghiệm có chủ đích

> ⚠️ **Mục này đã bị bác một phần ở §11.1.** Quan sát "hệ thống đã làm thí nghiệm
> nhận dạng 57 lần/giờ" là **sai**: chu kỳ 63 giây, SNR 0.22, toàn trạng thái quá
> độ. Không khai thác được. Giữ lại mục này chỉ để thấy mình đã suy luận thế nào.

Quan sát quan trọng nhất của phiên này:

> **Hệ thống hiện tại đã làm thí nghiệm nhận dạng liên tục và miễn phí rồi.** Nó
> quét hết dải công suất 57 lần/giờ — mỗi lần đều là một phép đo suy giảm. Nó
> đang **trả tiền** cho dữ liệu nhận dạng mà không lấy được gì, vì:
> 1. bảng audit chỉ ghi khi đổi → chuỗi thời gian bị rách,
> 2. không lưu công suất *ra lệnh* ở độ phân giải tick,
> 3. không có T_amb.

Nghĩa là: **rẻ nhất là sửa phép đo, không phải thêm phép đo.** Đề xuất thứ tự:

1. **Ghi log mọi tick** (nhiệt + công suất + thời điểm) — không đổi logic.
2. **Lắp cảm biến môi trường cho barn-05** — hạ tầng đã có ở 5 barn khác. *(Lý do
   đã viết lại ở §10.6: không phải để bổ sung ẩn cho mô hình, mà để **dự đoán**
   giữa hai lần đo và thấy xu hướng mùa.)*
3. **Bắt đầu điền `brooder_day_age`** — cột đã có sẵn.
4. Thu vài ngày dữ liệu, **fit mô hình ở mục 4.1 trên dữ liệu đã có**.
5. *Chỉ khi 1–4 cho ra kết quả đáng tin* mới bàn tới việc lắp thí nghiệm chủ
   động — và lúc đó mới trả giá mục 4.2(b).

Nếu sau bước 4 mà phép fit tốt, có thể **không cần** bước 5. Khả năng này đáng
đặt ra, vì dữ liệu săn có sẵn 174 nghìn dòng.

---

## 9. Câu hỏi đang mở

1. **Đàn gà hiện tại ở ngày tuổi nào?** Ngày đầu thì đồng đều nhiệt quan trọng
   nhất, và cái giá của thí nghiệm chủ động cao nhất — lúc đó dễ bỏ qua.
2. ~~**Có sẵn sàng lắp cảm biến môi trường cho barn-05 không?**~~ **Đã quyết:
   lắp** (2026-09-30). Lý do đã được viết lại ở §10.6 — không còn là "tách được
   môi trường với nhiệt gà", mà là "dự đoán được giữa hai lần đo, và thấy được
   xu hướng mùa".
3. **Vòng lặp săn 57 lần/giờ có làm hao contactor / sợi carbon không?** Chưa có
   số liệu, và ta cũng chưa biết tuổi thọ danh định để so. Không nên suy đoán.
4. **Chấp nhận dải đo 2 °C thay vì 0.7 °C cho một lần thí nghiệm?** (mục 10.4)

---

## 10. Vòng thảo luận 2 (2026-09-30) — đo tổn thát bằng SHT40 trong úm

Người vận hành đặt câu hỏi thẳng vào lý do của mục 7, và phản bác nó:

> *"Câu chuyện cần cảm biến môi trường đâu quá quan trọng? Sự thất thoát nhiệt
> chúng ta sẽ đo bằng chính SHT40 Dual trong khu úm chứ. SETPOINT là 33.0 độ C,
> tăng công suất lên một chút đạt 33.7 đi rồi giảm công suất về 0% — đo xem sau
> bao lâu nó giảm về 33.0. Từ đó tính ra sự thất thoát của môi trường úm."*

Quyết định cùng phiên: **sẽ lắp cảm biến môi trường** — nhưng lý do đã đổi.

### 10.1 Chỗ đúng, và đúng hơn lý do tôi đưa ra

Tôi lập luận ở §7 rằng cảm biến môi trường là chặn vì không tách được nhiệt tòa
nhà với nhiệt gà. Người vận hành phản bác đúng chỗ đó: **cái ta cần là tổn thát ở
biên của cái úm**, qua vỏ, qua khe hở, qua ống thông gió — không phải nhiệt không
khí giữa chuồng. Cảm biến giữa chuồng là **đại lượng thay thế**: có thể đọc 28 °C
trong khi mặt úp cạnh đối lưng chỉ 26 °C. Suy ra tổn thát từ đại lượng thay thế là
suy ra gián tiếp, và sai **đúng chỗ ta dùng để quyết định**.

Tổn thát tính từ chính SHT40 trong úm là tổn thát thật. Nhận đúng.

### 10.2 Chỗ cần sửa: "sau bao lâu về 33.0" là MỘT con số, ta cần HAI

Lúc suy giảm, `P = 0`:

```
C·dT/dt = Q_gà − UA·(T − T_amb)
```

"Thời gian từ 33.7 → 33.0" cho **một** phương trình với **hai** ẩn: `UA` và
`T_amb` (kèm `Q_gà`). Không có gì phá vỡ được bậc nhất đó bằng cách chờ lâu hơn.

Đó chính là lý do cảm biến môi trường vẫn có chỗ đứng: nó **bổ sung ẩn thứ hai**.

Cách thoát không phải là chờ — mà là lấy **cả đường cong** thay vì một mốc. Vì
`T_amb` đứng yên trong ~40 phút, mỗi phút trong lúc suy giảm là một cặp
`(T, dT/dt)` khác nhau, và quan hệ giữa chúng là **đường thẳng** `dT/dt = a + b·T`.
Hai tham số, một lần đo — đúng §4.1. Đề xuất của người vận hành là đúng bản chất,
chỉ thiếu bước "ghép hai ẩn vào".

### 10.3 Công thức không cần `T_amb` (và không cần `Q_gà`)

Ghép **hai** phép đo, mỗi phép một ẩn, thì tử số và mẫu số triệt tiêu:

```
P* = P₁ · r_loss(T*) / r_heat(P₁)

r_heat(P₁) = tốc độ lên nhiệt khi ép công suất ở mức ĐÃ BIẾT P₁
r_loss(T*) = tốc độ xuống nhiệt khi cắt về 0 %
P*         = công suất giữ nhiệt tại T*
```

Cả hai vế **đo được bằng SHT40 trong úm, không cần gì khác ngoài ra**. Và điểm
mấu chốt: **`Q_gà` biến mất khỏi phương trình** — nhiệt đàn nằm ở cả hai vế với
dấu giống nhau nên triệt tiêu. `T_amb` cũng không xuất hiện.

Điều kiện còn lại duy nhất: hiệu suất `η` phải tuyến tính theo `P`. Với sợi
carbon trở thì đúng, chấp nhận được.

Hệ quả thực tế, đáng ghi lại vì nó làm thay đổi cả bài toán:

> **Suy giảm không cần biết nhiệt môi trường để cho ta neo công suất.** Nó cần
> biết nhiệt môi trường chỉ để **kiểm chứng** mô hình dự đoán.

Điều này **không** làm cảm biến môi trường mất chỗ đứng — mục 10.6 giải thích
lý do.

### 10.4 Nhưng thời lượng dài hơn nhiều so với dự kiến

Đây là con số cần nói trước khi tổ chức thí nghiệm, không phải sau khi.

Số đo thật ở §2: quét full 0→100 % dịch nhiệt **0.03 °C / 50 s** ⇒
`r_heat(100%) ≈ 0.036 °C/phút`.

Nếu `P*` nằm quanh 50 % (con số **đoán** — chưa đo, cần đo), thì tổn thất rò rì
cùng cỡ:

```
r_loss ≈ 0.018 °C/phút  →  rơi 0.7 °C cần ~39 phút
```

- **Một lần thí nghiệm khoảng 40 phút, không phải vài phút.**
- Kế hoạch "2 lần/giờ" ở §4.2(b) là **sai số nhân**. Thực tế tối đa ~1 lần/giờ,
  và làm nghiêm ngặt thì **1 lần vài giờ**.
- Dải đo 0.7 °C còn có vấn đề tệ hơn thời lượng: `dT/dt` hầu như không đổi trên
  0.7 °C, nên **`b` gần như không nhận dạng được** từ một lần đo. Muốn có `b` phải
  đo trên dải rộng hơn. **33.0 → 35.0 (2 °C)** là mức tối thiểu hợp lý, và cùng
  lúc đó tín hiệu tổn thát lớn hơn nên lại dễ đo hơn. Đổi lại: 2 °C thay vì
  0.7 °C cho gà chịu. *(Câu hỏi mở #4.)*

### 10.5 Mâu thuẫn cấu trúc: thí nghiệm cần im lặng, mà neo cần nhất lúc hệ thống rối

Phép đo chỉ đúng khi **không** boost, **không** chờ gà, **không** đổi setpoint,
**không** đổi ngày tuổi, **không** ai mở cửa úm. Tức là chỉ đúng khi mọi thứ bình
thường.

Nhưng lý do cần neo là để xử lý **lúc mọi thứ không bình thường**: trời lạnh,
úp thủng, đàn mới chuyển vào. Thời điểm ta cần nhất cũng chính là thời điểm phép
đo hỏng.

→ **Hệ quả thiết kế, không phải nhận xét bên lề:**

- Neo là **thước đo chậm**: cập nhật hiếm, bằng một phép đo im lặng, rồi đem ra
  dùng lúc ồn ào.
- Neo phải **bị kẹp trong dải** (giữ §5, điều kiện an toàn) — não là vòng hở,
  không bao giờ được làm tuyến phòng thủ cuối.
- Cần **pha trộn khi cập nhật** (ví dụ 10 % mỗi lần) để một phép đo sai không
  kéo neo đi xa, và để neo bám theo từng mùa thay vì nhảy.
- Ước lượng `dT/dt` phải là **hồi quy trên cửa sổ 1–2 phút**. Trên một tick 5 s
  tính ra ~0.0015 °C — vô dụng. Nghĩa là "bộ não" **không** dùng đạo hàm trực
  tiếp khi chạy thật; nó chỉ hồi quy trong đúng phút đo, rồi dùng giá trị đã
  đóng băng.

### 10.6 Lý do lắp cảm biến môi trường — đã viết lại

Khuyến nghị **không đổi**, nhưng lý do đổi hoàn toàn so với §7/§8. Cảm biến
không còn là "bổ sung ẩn thứ hai cho phương trình suy giảm" (§10.3 đã giải
quyết ẩn đó bằng cách khác). Nó còn lại vì ba lý do, theo thứ tự quan trọng:

1. **Dự đoán.** Có `T_amb` liên tục ⇒ mô hình tự tính `P*` **giữa hai lần đo**,
   không phải chờ tới phép đo kế tiếp. Đây là lý do chính.
2. **Vị trí đo.** Phép đo suy giảm chỉ cho tổn thát tại **đúng lúc đó**, tại
   **đúng 33.7 °C**. Neo cần tổn thát tại `T* = 33.0`. Sai lệch nhỏ, nhưng là
   sai có hệ thống.
3. **Xu hướng mùa.** Đây là thứ mà một lần đo 40 phút **không thể** nói: tháng
   12 tổn thát gấp đôi tháng 4. Neo phải đi theo mùa; phép đo rời rạc thì không
   bám được.

Nếu buộc phải chọn một trong hai: **lắp cảm biến** — rẻ hơn, ít rủi ro hơn nhiều,
và có sẵn hạ tầng ở 5 barn khác. Phép đo suy giảm để **kiểm chứng**, không phải
để chạy hằng ngày.

### 10.7 Những gì mục này **không** thay đổi

- **Mục 4.2(a) vẫn đúng**: `Q_gà` không hằng trong lúc đo. Công thức §10.3
  triệt tiêu nó khỏi *điểm cân bằng*, nhưng nó vẫn làm **phép đo bị nhiễu theo
  thời gian** — gà èn chặt hơn khi nguội thì `r_loss` bị đánh giá thấp. Vẫn phải
  trung bình hoá nhiều lần, vẫn nên fit trên cửa sổ ngắn.
- **Mục 4.2(b) vẫn đúng**, và §10.4 làm nó nặng hơn: phép đo dài 40 phút, dải
  đo rộng 2 °C, tức tổng cộng gà chịu một chu kỳ dài thay vì hai chu kỳ ngắn
  mỗi giờ. Người vận hành cần cân lại.
- **Hệ thống đang chạy ổn, không động vào nó.** Toàn bộ mục này là nghiên cứu, chưa
  có dòng code nào.

---

## 11. Đợt rà soát bên ngoài + 4 thông số thực địa (2026-09-30)

Nhật ký này được một chuyên gia điều khiển rà soát lại từ góc nhìn triển khai thực
chiến. 4 điểm chuyên gia nêu: 3 đúng, 1 sai. Cả hai phía đều ghi lại, vì chỗ sai
cũng là chỗ đáng nhớ nhất.

### 11.1 BÁC BỎ: khai thác 57 lần/giờ làm dữ liệu nhận dạng (chuyên gia đúng)

Tôi đề xuất ở §8 rằng hệ thống *đang chạy sẵn* phép thí nghiệm nhận dạng miễn
phí 57 lần/giờ và chỉ cần sửa cách ghi. **Sai. Rút hoàn toàn.**

```
3600/57 = 63 giây/chu kỳ
```

Đối chiếu `brooder_power_history`: 60→48→36→24→12→0, **12% mỗi 5 giây**, rồi
đứng 0% ~30 giây, rồi leo lại — chu kỳ ~65 giây, khớp ước lượng.

SNR trên cửa sổ 63 giây, dùng đúng công thức ở §11.3:

```
σ_slope = 3.46×0.04 / (63 × √(31.5/12)) = 0.081 °C/phút
Tín hiệu r_loss ≈ 0.018 °C/phút  →  SNR = 0.22
```

Tín hiệu nhỏ hơn nhiễu **4.5 lần**. Cộng thêm 30–45 giây đầu mỗi chu kỳ nằm trọn
trong quán tính sợi đốt, và 8 giây trễ vỏ cảm biến. **Không còn cửa sổ sạch nào để
hồi quy.**

Cái duy nhất 57 lần/giờ còn dùng được: nó là **bằng chứng chẩn đoán** cho thấy
vòng điều khiển đang quá tay — không phải công cụ nhận dạng.

> Bài học ghi lại: tôi đã lập luận "dữ liệu miễn phí đã có sẵn" mà **không hề kiểm
> chu kỳ đo có đủ dài để đo không**. Chính vì câu hỏi đó quá hiển nhiên mà lại
> bị bỏ qua.

### 11.2 BÁC BỎ: time-proportioning / Bresenham (chuyên gia sai — giả định sai về phần cứng)

Chuyên gia đề xuất thay bước 12% cứng bằng điều chế rộng xung (PWM chậm 10–20 s)
để tầng trên chỉ cần rung ±2–3%. Hợp lý **nếu** phần cứng không băm pha được. Nó
băm pha được, và điều đó là **quyết định phần cứng có biên bản**.

Chuỗi tín hiệu thật:

```
ESP32 DAC 8-bit (GPIO 25/26) → 0–3.3V
  → mạch áp-dòng "mạch xanh" → vòng dòng 4–20mA
  → SEMCON SCM-1 LA4825 (phase-angle SSR) → sợi carbon
```

Tầng chấp hành là toàn bộ hàm này (`firmware/esp32_brooder/esp32_brooder.ino:103-125`):

```cpp
int dac = map(pct, 0, 100, 0, 255);
dacWrite(DAC1_PIN, dac);
```

Mức analog tĩnh, băm pha 50Hz liên tục. **Không có timer, không có chu kỳ, không
có PWM.** Độ phân giải 1% = 2.55 LSB. Có thể băm 1% ngay bây giờ.

`docs/inverter-heat.txt:14` — người vận hành đã **chủ động bác burst-fire** và ghi
lý do:

> *"Tải sưởi là sợi carbon hồng ngoại xa. Khi dùng Burst-fire bật/tắt chu kỳ 2s,
> sợi carbon sẽ phát xạ nhấp nháy liên tục (lúc đỏ ấm lúc nguội ngắt), gây giảm
> tuổi thọ sợi carbon và làm đàn gà con bị giật mình/stress quang nhiệt. Giữ
> SSR-LA + 4–20mA cho phép băm pha vô cấp 50Hz, sợi carbon tỏa nhiệt đều chằn
> chặn 24/7."*

**Ba lý do bác time-proportioning:**

1. **Đi ngược quyết định phần cứng đã ghi**, và cái nó gây ra (sợi đốt nhấp
   nháy, gà stress quang nhiệt) chính là lý do đó sinh ra để tránh.
2. **Không sửa đúng chỗ hỏng.** `min_step_pct` không phải do giới hạn phần cứng
   (`inverter_temp_controller.py:412-424`); nó là giới hạn **nhiệt của cây**:
   quét full 0→100% chỉ dịch 0.03 °C / 50s. Time-proportioning sửa độ phân giải
   actuator — thứ không hỏng — và đụng vào độ nhạy nhiệt — thứ đang hỏng:
   ```
   1% của 0.03°C/50s = 0.0006 °C/phút;  nhiễi SHT40 = ±0.04 °C
   → sau 5 phút: tín hiệu 0.003 °C, nhiễu 0.04 °C.  Tỉ số 1/13.
   ```
   Nó làm cho tầng đo sáng hơn, để đo cái tầng kia.
3. **Mục tiêu của chuyên gia vẫn đạt được, không cần sửa firmware.** Lệnh công
   suất là số nguyên 0–100 — nhưng nếu trim di chuyển **1% mỗi vài phút** thì lệnh
   vẫn mượt, vì cái ta cảm nhận là nhiệt độ. Lệnh đi 33→34→35%, mỗi bước giữ vài
   phút; người và gà đều không thấy nhảy. Đây đúng là thứ cấu trúc **neo + bộ lọc
   thông thấp** ở §5 đã tạo ra.

> Chuyên gia đúng về **mục tiêu** (trim mịn, giảm dao động công suất), sai về
> **công cụ**. Mục tiêu đã nằm sẵn trong kiến trúc hai tầng.

### 11.3 BỔ SUNG: cửa sổ đo phải dài hơn nhiều so với "1–2 phút"

Tôi đề xuất hồi quy 1–2 phút ở §10.5. **Sai.** Sai số hệ số hồi quy trên cửa sổ
`W` giây, `N = W/2` mẫu, nhiễu `σ = 0.04 °C`:

```
σ_slope ≈ 3.46·σ / (W·√(N/12))
```

| Cửa sổ | σ_slope (°C/phút) | Tín hiệu r_loss | SNR |
|---|---|---|---|
| 2 phút | 0.031 | 0.018 | **0.6** — vô dụng |
| 15 phút | 0.0015 | 0.018 | **12** — dùng được |
| 30 phút | 0.00076 | 0.018 | **24** — tốt |

`τ_63% ≈ 8s` của SHT40 không thành vấn đề khi cửa sổ ≥ 15 phút; chỉ cần loại
~30 giây đầu.

### 11.4 CHỐT: phương pháp đo hai mức quanh điểm cân bằng

Chuyên gia đưa ra và được chấp nhận — công thức hai mức, kiểm chứng lại:

```
r_A = (ηP_A − NetLoss)/C
r_B = (ηP_B − NetLoss)/C
r_B − r_A = η(P_B − P_A)/C          ← NetLoss triệt tiêu
C/η = (P_B − P_A)/(r_B − r_A)      ← độ nhạy zone, không cần T_amb
P* = (P_A·r_B − P_B·r_A)/(r_B − r_A) ✓
```

Ưu điểm: chỉ dùng hai trạng thái **bình thường quanh cân bằng**, ΔP ≈ 15–20%,
không làm lạnh gà, không sốc nhiệt.

Cái giá phải trả, nêu rõ để chốt: tín hiệu là **hiệu**, nên tỉ lệ tín
hiệu/nhiễu tệ đúng tỉ lệ khoảng cách hai mức.

| Phương án | Tín hiệu | Cửa sổ cho SNR ≥ 10 |
|---|---|---|
| 0% / 100% | 0.018 °C/phút | ~15 phút |
| Hai mức, ΔP = 20% | 0.0072 °C/phút | **~35 phút** |

Chốt: **cửa sổ 30–40 phút, chu kỳ mỗi 2–3 giờ.** Lý do 2–3 giờ không phải tùy
tiện: nếu chu kỳ nhận dạng dài 30–45 phút thì nó tự đồng bộ với chu kỳ biến thiên
của môi trường (nhiệt ngoài trời, gió, nhịp sinh học đàn) — lấy mẫu chậm hơn thế
là lấy mẫu thừa.

Chẩn đoán thêm: nếu `r_B ≈ r_A`, `P*` chạy ra vô hạn — nghĩa là **cả mức cao hơn
cũng không đủ giữ nhiệt**. Đó là điều kiện phải có để chấp nhận `P*`, không phải
con số.

### 11.5 Bốn thông số thực địa do người vận hành chốt (2026-09-30)

| # | Thông số | Nội dung |
|---|---|---|
| 1 | **Thang công suất 200%** | Zone = 2 chao sưởi sợi carbon, mỗi chao 1500 W max → tổng 3000 W. Thang điều khiển tổng 200% (1% zone = 15 W, 100% zone = 1500 W). Điều khiển đối xứng: `P_Ch1 = P_Ch2 = P_zone/2`. |
| 2 | **`min_step_pct` = 12%/kênh giữ nguyên** | Hai kênh cùng ních = 24/200% = 12% tổng = **360 W**. Lý do: 1–2% (15–30 W) bị nuốt trọn bởi khối tích nhiệt của chao và dòng đối lưu. 360 W là điểm ngọt thực tế — đủ tạo chênh lệch thông lượng bức xạ rõ trên sàn úm, mà vẫn êm. |
| 3 | **Vi khí hậu lồng trong** | Khu úm nằm lọt trong lòng trại lớn. Không có gió lùa xung lực động học làm méo đồ thị, và cả khối không khí trại lớn là bể hấp thụ nhiệt khổng lồ biến thiên theo nhiệt thực tế ngày/đêm. Nhờ vậy `ΔP` 360–600 W đủ tạo tín hiệu `r_B − r_A` vượt trội nhiễu SHT40. |
| 4 | **Failsafe + vá chốt quá nhiệt** | Nâng mức failsafe khi mất server, và khôi phục chốt quá nhiệt mềm độc lập. Xem §11.6. |

**Hệ quả thức tế, cần nhớ khi đụng code:** đổi thang 100% → 200% là thay đổi
*hợp đồng*, không chỉ là hằng số. Phải rà lại ít nhất `max_output_pct`, chặn
`0..100` trong firmware, mọi chỗ đọc `power` từ payload, và toàn bộ giả định
"100% = hết tải" trong tài liệu.

### 11.6 CHỐT an toàn (mục 4) — và hai chỗ phải làm rõ trước khi vá

Chuyên gia và tôi **cùng kết luận** một lỗ hổng thật, không phải tranh luận:

- `brooder_service.py:420-427` mô tả firmware có chốt nhiệt mềm
  `EMERGENCY_MAX_TEMP_C = 35.1 °C` và coi `MAX_SAFE_TEMPERATURE = 34.6` là chốt
  hai lớp.
- Firmware **v2.0.1 hiện tại không còn chốt đó.** Nó thuần cơ cấu hành: không đọc
  nhiệt độ, bỏ qua trường `setpoint` trong payload.
- Nghĩa là nếu server chết, chốt nhiệt **dưới** chỉ còn **rơ-le bimetal 38 °C**
  trên dây L. Failsafe firmware `FAILSAFE_POWER_PCT = 40` là chống **lạnh**, không
  phải chống **nóng**.

**Hai chỗ phải chốt lại trước khi sửa — cả hai đều là lỗi đơn vị, sửa sai là hỏng
an toàn:**

**(a) Số failsafe không cộng đúng.** Hằng số là **trên mỗi kênh**:

```cpp
setChannelPower(1, FAILSAFE_POWER_PCT);
setChannelPower(2, FAILSAFE_POWER_PCT);
```

| | Mỗi kênh | Tổng zone |
|---|---|---|
| Hiện tại `40` | 600 W | **1200 W** |
| Theo mô tả "70%/200% = 1050 W" | 35% = 525 W | **1050 W** |

35 < 40. Nghĩa là con số 1050 W **nhỏ hơn** mức đang chạy, trong khi chủ đích là
*tăng*. So sánh "600 W cũ" với "1050 W mới" là so **một kênh** với **tổng**. Phải
chốt lại số W tổng mong muốn rồi suy ra giá trị kênh, không gán ngược.

**(b) "Đọc trực tiếp SHT40" chưa làm được trên node chấp hành.** Cả hai SHT40 nằm
trên **node cảm biến riêng** (`esp32_dual_sht40`, còn phải dùng hai bus I²C riêng
vì cả hai đều ở địa chỉ 0x44), không phải trên node sưởi:

> `firmware/esp32_brooder/esp32_brooder.ino:24` — *"Pure actuator: KHÔNG đọc
> SHT40, KHÔNG tính PID local, KHÔNG cache NVS."*

Nên "firmware tự đọc SHT40" đòi hỏi **thay đổi phần cứng — đấu thêm SHT40 vào node
sưởi**. Đường đi không cần phần cứng: node sưởi **subscribe** thẳng telemetry của
node cảm biến và tự cắt tải khi vượt ngưỡng. Nó vẫn bảo vệ được đúng lỗ hổng cần
vá — mất **server** — vì đường đó không đi qua server. Mất WiFi thì không cứu
được, nhưng đó là ranh giới chấp nhận được và không cần động vào dây điện.

Chi tiết triển khai, tiêu chí nghiệm thu và các lựa chọn còn lại nằm ở task
`failsafe-over-temp`.

### 11.6b ĐÃ LÀM (2026-09-30): sưởi nền 50%/kênh, chỉ trong khung 18:30–07:00

Quyết định cuối của người vận hành:

- **Khôi phục chốt quá nhiệt mềm: KHÔNG.** Gạt bỏ. Ô quá nhiệt phần mềm khi mất
  server hiện không có — rơ-le bimetal 38 °C là chống *quá nhiệt*, không phải
  chống *quá setpoint*. Rủi ro đã biết, đã được chấp nhận.
- **Failsafe = 50% mỗi kênh = 1500 W tổng = 100% thang zone.**
  `FAILSAFE_POWER_PCT` 40 → 50. (Số W tổng do người vận hành chốt, không suy
  ngược từ % — xét lại bảng ở §11.6(a): 1050 W thực ra *nhỏ hơn* 1200 W cũ.)
- **Chỉ chạy trong khung 18:30–07:00 giờ Việt Nam.** Ban ngày thì tắt hẳn.

**Vấn đề kỹ thuật phát sinh: firmware không biết giờ.** Không có NTP, không có
`configTime` — chỉ có `millis()`. Giải pháp chọn: **hạt giống từ trường `ts`**
(ISO-8601 UTC) trong payload `/power`, rồi chạy tiếp bằng `millis()`.

Cách này chắc chắn khả dụng vì failsafe đòi `lastServerCmdMs > 0` — tức là đã
nhận lệnh ít nhất một lần, nên hạt giống luôn tồn tại đúng lúc cần. Không cần
Internet, không cần NTP. Nếu về sau muốn thiết bị giữ giờ thật qua lúc reboot
lúc mất server, thì phải thêm NTP — hiện tại reboot khi mất server thì
`lastServerCmdMs == 0` nên failsafe không kích hoạt, heater đứng ở 0%.

Hai chi tiết đáng ghi:

- **Ranh giới khung giờ được đánh giá lại liên tục, không chỉ lúc mất kết nối.**
  Nếu chỉ kiểm một lần, server chết lúc 17:00 thì cả đêm heater không bật. Giờ
  `wantFailsafeHeat` được so sánh với trạng thái đang áp dụng mỗi vòng lặp, nên
  heater tự bật đúng 18:30 và tự tắt đúng 07:00.
- **Không lấy được giờ thì coi như ban đêm** (bật sưởi nền). Hướng mặc định chọn
  theo an toàn gà, không phải theo tiết kiệm điện.

*Không nhất thiết phải khớp* với `night_now` phía server (`brooder_service.py`
dùng `hour >= 18 or hour < 6` cho mục đích khác — chọn profile, standby). Hai bên
hoạt động trong hai tình huống loại trừ nhau: server sống thì firmware không
chạy failsafe.

### 11.7 Bảng chốt toàn bộ

| Vấn đề | Kết luận |
|---|---|
| Logic `P* = P₁·r_loss/(r_heat+r_loss)` | Chuẩn hoá, giữ nguyên. |
| Cửa sổ hồi quy 1–2 phút | **Sai** → ≥ 15 phút, thực tế 30–40 phút (§11.3). |
| Khai thác 57 lần/giờ | **Bác bỏ.** Chu kỳ 63 s, SNR 0.22, toàn trạng thái quá độ. |
| Phương pháp đo | **Hai mức** quanh điểm cân bằng, ΔP ≈ 15–20%, cửa sổ 30–40 phút, chu kỳ 2–3 giờ. |
| `min_step_pct` = 12% | **Giữ.** Không có giới hạn phần cứng; là giới hạn nhiệt của cây. Không dùng time-proportioning. |
| Tầng dưới sau khi có neo | Cầu an toàn bước lớn; trim mịn do neo + bộ lọc thông thấp, tốc độ vài phút / 1%. |
| Cấu trúc neo | Pha trộn 10%, kẹp dải, chốt cứng độc lập. |
| Thang công suất | **200%** (3000 W/zone), chia đôi đối xứng 2 kênh. |
| Failsafe + chốt quá nhiệt | Tách task riêng — §11.6, **hai chỗ còn phải chốt số**. |

**Hệ thống đang chạy ổn, không động vào nó.** Toàn bộ từ §10 trở đi là nghiên cứu
và thiết kế. Task vá firmware **chưa chạy cho tới khi hai câu hỏi ở §11.6 được
trả lời.**

---

## 12. Bản ghi thay đổi đã áp dụng (2026-09-30)

Mục này ghi **đã sửa gì, ở đâu, chưa nghiệm thu được gì** — để khi quay lại thảo
luận thì không phải dò lại.

### 12.1 `firmware/esp32_brooder/esp32_brooder.ino`

| Dòng | Thay đổi |
|---|---|
| 79 | `FAILSAFE_POWER_PCT` **40 → 50**. Kèm bảng đường tính W, vì đây là hằng số PER KÊNH. 50% × 1500W = 750W/kênh = **1500W tổng** (cũ 1200W). |
| 83-84 | Thêm `FAILSAFE_WIN_START_MIN = 18*60+30`, `FAILSAFE_WIN_END_MIN = 7*60`. |
| 119-123 | Thêm trạng thái `haveClock`, `clockSeedMin`, `clockSeedMs`, `failsafeHeatApplied`. |
| 157-165 | `seedClockFromIso()` — hạt giống đồng hồ từ `ts` ISO-8601 UTC, cộng 7. |
| 168-172 | `currentVnMinuteOfDay()` — chạy tiếp bằng `millis()`. |
| 176-180 | `inFailsafeWindow()` — không lấy được giờ thì trả `true` (coi như ban đêm). |
| 274 | Trong `mqttCallback` (nhánh `/power`): hạt giống đồng hồ từ `doc["ts"]`. |
| 279 | Reset `failsafeHeatApplied = false` khi nhận lệnh hợp lệ. |
| 410-436 | Viết lại khối failsafe trong `loop()`. |

**Hai quyết định thiết kế đáng nhớ:**

- **Vì sao hạt giống từ `ts` chứ không NTP.** Failsafe đòi `lastServerCmdMs > 0` —
  tức đã nhận lệnh ít nhất một lần — nên hạt giống luôn tồn tại đúng lúc cần. Không
  cần Internet. Nếu về sau cần giữ giờ thật qua lúc reboot khi mất server thì
  phải thêm NTP.
- **Vì sao đánh giá ranh giới khung giờ mỗi vòng lặp, không kiểm một lần.** Nếu
  chỉ kiểm lúc mất kết nối thì server chết lúc 17:00 → cả đêm heater không bật.
  `wantFailsafeHeat` được so với trạng thái đang áp dụng, nên tự bật đúng 18:30
  và tự tắt đúng 07:00.

### 12.2 `src/iot/brooder_service.py`

Dòng 419-436: comment cũ mô tả firmware có chốt nhiệt mềm
`EMERGENCY_MAX_TEMP_C` (35.1 °C) và "firmware clamps incoming setpoints". **Sai
với firmware v2.0.1.** Đã thay bằng mô tả đúng thực tế + ghi rõ rủi ro đã biết
và đã được chấp nhận. Giá trị `MAX_SAFE_TEMPERATURE = 34.6` **không đổi**.

### 12.3 CHƯA nghiệm thu — bắt buộc làm trước khi tin

Tôi không compile được Arduino và không có phần cứng. Ba việc trên bàn:

1. **Cắt server lúc ~17:00, xác nhận heater tự bật đúng 18:30.** Cao nguy hiểm
   nhất — nếu đồng hồ hạt giống sai thì cả đêm gà không có sưởi dự phòng.
2. Serial in `--> Bat suoi nen du phong 50%/kenh` **đúng một lần**, không lặp.
3. Ban ngày mất server → in `--> Ngoai khung 18:30-07:00, TAT heater`.

### 12.4 Rủi ro đã biết, đã được chấp nhận

- **Không còn chốt quá nhiệt phần mềm khi mất server.** Ô duy nhất còn lại là
  rơ-le bimetal 38 °C trên dây L — chống *quá nhiệt*, không phải chống *quá
  setpoint*. Người vận hành gạt bỏ ý định khôi phục (2026-09-30).
- **Reboot lúc mất server → failsafe không chạy.** `lastServerCmdMs == 0` nên
  `isServerAlive` sai, nhưng điều kiện `lastServerCmdMs > 0` chặn, heater đứng 0%
  cho tới khi có lệnh. **Hành vi sẵn có từ trước, không phải do thay đổi hôm
  nay** — nhưng giờ có ý nghĩa khác: ban đêm mà reboot thì mất sưởi dự phòng.
  Vá thì cần NTP. Người vận hành: chưa cần.

### 12.5 Việc chưa làm, nằm chờ thảo luận

| # | Việc | Vì sao chưa làm |
|---|---|---|
| 1 | **Thang công suất 200%** (§11.5) | Là thay đổi *hợp đồng*, không chỉ hằng số. Hiện code vẫn chạy thang 100%: `max_output_pct = 95`, firmware chặn `0..100` mỗi kênh, zone 49 chỉ dùng 1500W. Cần rà controller + firmware + payload + tài liệu cùng lúc. **Chưa được phép động vào hệ thống đang chạy ổn.** |
| 2 | **Công cụ nhận dạng `P*`** | Chỉ là nghiên cứu. Cần bước 1 ở §8 (ghi log mọi tick) trước. |
| 3 | **Cảm biến môi trường barn-05** | Đã quyết sẽ lắp, chưa lắp. Lý do đã viết lại ở §10.6. |
| 4 | **`brooder_day_age`** | Cột có, 0 dòng. Chặn mô hình `Q_gà`. |
| 5 | **57 lần/giờ có hại contactor/sợi carbon?** | Chưa có số liệu. Không suy đoán. |
| 6 | **`night_now` phía server 18–06** | Không nhất thiết phải khớp 18:30–07:00 của firmware — hai bên hoạt động trong hai tình huống loại trừ nhau. Nêu để không ai "sửa cho khớp" nhầm về sau. |

---

## 13. Dựng kịch bản: bật nguồn lúc 28.5 °C, setpoint 33.5 °C (2026-09-30)

Bài toán đặt ra: hệ thống leo lên sao, giữ sao, và **lấy gì để biết rằng môi trường
đã đổi**. Truy vết bằng thông số đang chạy thật, đọc từ `brooder_plus_time_tuning`:

```
kp=14  ki=0.12  kd=25   deadband=0.2  t_band=0.8  t_over=0.5
max_delta=20  min_step=12  descent_scale=1.5  trim_rate=2
max_output=100  min_output=0  ramp=0.4°C/min
```

**Quy ước dấu (quan trọng, dễ đọc sai):** trong `IncrementalInverterController`,
`err = _sp_internal − temp_c`. Vậy **`err > 0` nghĩa là LẠNH**, và `err < 0` nghĩa
là NÓNG. Ngược với quy ước PID thông thường.

### 13.1 Ba tick đầu: lên 100% trong chưa đầy 15 giây

`_current_output = None` → bootstrap ở giữa dải = (0+100)/2 = **50%**
(`inverter_temp_controller.py:599`). Sau đó mỗi tick:

| Tick | err | rate | trim | ΔU | Công suất |
|---|---|---|---|---|---|
| 1 | +5.0 | 20.0 | +2.0 (kẹp) | +20 | 50 → **70%** |
| 2 | +5.0 | 20.0 | −2.0 (D đảo dấu) | +18 | 70 → **88%** |
| 3 | +5.0 | 20.0 | +2.0 | +20 | 88 → **100%** |

Từ đó **kẹt ở 100%**. Với `max_delta=20` và `|err| ≫ t_band`, `rate` luôn bão hoà
nên không có gì điều chỉnh được nữa.

**Thời gian leo 5 °C:** theo số đo 0.036 °C/phút ở 100% (§2) → **≈ 139 phút, tức
hơn 2 giờ**. Đây là **cận dưới**: lúc 28.5 °C thì chênh lệch với môi trường nhỏ
hơn lúc 33.5 °C, nên tổn thát nhỏ hơn và tốc độ leo thực tế *nhanh hơn* con số
này — nhưng chưa đo, chưa biết nhanh hơn bao nhiêu.

Phần tốt: suốt 2 giờ đó công suất bằng phẳng 100%, không dao động. Đây là hành
vi **đúng**. Đẩy hết công suất lúc lạnh là chính xác.

### 13.2 LỖI 1 — 17 phút cuối không có quyền hành động

Công suất đã kẹt ở 100% từ tick 3. Nhưng `rate` vẫn tính như thể còn dư quyền:

| Nhiệt | err | rate | Nghĩa |
|---|---|---|---|
| 32.7 | +0.8 | 20.0/tick | hết cửa số 1 |
| 33.1 | +0.4 | 6.7/tick | hết cửa số 2 |
| 33.3 | +0.2 | 0 | trong deadband |
| 33.5 | 0 | 0 | |

Kênh `rate` **không biết** rằng công suất đã kẹt trần. Nó vẫn yêu cầu +20%/tick
suốt từ 32.7 °C tới 33.3 °C — tức **17 phút cuối** của đường leo, công suất chẳng
thay đổi vì không còn chỗ nào để tăng.

Không hỏng (công suất đúng là 100%), nhưng **vòng điều khiển mù trong 17 phút
cuối**, và thời điểm nó mù đúng là lúc cần kiểm soát để khỏi vọt.

### 13.3 LỖI 2 — `trim_rate_pct=2` và `min_step_pct=12` mâu thuẫn, kênh trim chết

Đây là lỗi nghiêm trọng nhất, và nó là **hệ quả của hai quyết định đúng đặt biệt
nhau**.

```
trim_rate_pct = 2.0   →  |trim| ≤ 2   (dòng 563-566, kẹp cứng)
min_step_pct  = 12.0  →  mọi 0 < |ΔU| < 12 bị nâng lên đúng 12  (dòng 589-593)
```

Vì `|trim| ≤ 2 < 12`, **kênh trim không bao giờ tạo ra được bước nhỏ hơn 12% — nó
luôn bị sàn hất lên đúng 12%.** Biên độ của kênh trim vô nghĩa hoàn toàn; chỉ
**dấu** của nó còn ý nghĩa.

Hệ quả trực tiếp, ngay cả bên trong deadband ±0.2 °C:

> **Hệ thống không thể điều khiển mịn ở bất kỳ đâu.** Nó là bang-bang với lượng
> tử 12%/kênh = 360 W/zone. 0% hoặc ±12%, không có gì ở giữa.

Điều này giải thích trọn vẹn hiện tượng "57 lần quét full dải/giờ" mà trước đây
chúng ta chỉ mô tả triệu chứng, không tìm ra nguyên nhân. Và nó có nghĩa là mục
tiêu *"duy trì nhiệt độ mà không cần biến thiên công suất quá nhiều"* — mục tiêu
anh đặt ra từ đầu — **hiện không thể đạt được bằng tham số hiện tại, dù có chỉnh
gain thế nào.**

### 13.4 LỖI 3 — `descent_scale=1.5` bị slew cap vô hiệu hoá gần như toàn bộ

```python
if err < 0: rate *= self.descent_scale      # dòng 552-553
...
if delta_u > self.max_delta_per_cycle: delta_u = self.max_delta_per_cycle   # dòng 574
```

Pha lạnh: `rate = 20`. Pha nóng: `rate = 20 × 1.5 = 30` → **bị kẹp về 20**. Không
còn tác dụng gì.

Chỉ còn tác dụng khi `|err|` nằm trong khoảng hẹp:

```
1.5 × 20 × (|err|−0.2)/0.6 ≤ 20   →   |err| ≤ 0.6
```

**Hiệu lực thật: chỉ trong khoảng 0.6 < |err| < 0.8 °C.** Ngoài đó nó là hằng số
chết. Tham số bất đối xứng mà anh dành công suy luận (§ của memory) chỉ tác
động trong một dải rộng 0.2 °C, ở đúng vùng mà động cơ thì ít quan trọng nhất.

Và tiền đề của nó — *"cắt nhanh hơn thêm"* — **chưa bao giờ được đo**: tốc độ
lên 0.036 °C/phút, tốc độ xuống ước lượng 0.018 °C/phút. Tức cây nhiệt **lên
nhanh hơn xuống**, trái với giả định mà `descent_scale` dựa trên. Số đo §2 có
thể lấp đúng chỗ trống này, chưa ai lấp.

### 13.5 LỖI 4 — môi trường đổi thì hệ thống không "biết", nó đi săn lại

**Trời khuya lạnh dần, mất nhiệt nhanh hơn:**

1. Nhiệt tụt. err dương tăng.
2. Vượt 0.2 °C → `rate` mở. Vượt 0.8 °C → rate bão hoà 20%/tick.
3. Công suất leo tới mức mới mà `P·η = NetLoss(mới)`.
4. Nhiệt ổn định. **Trung bình đúng.**

Vậy hệ thống **có** tìm ra đúng công suất cân bằng mới — nhưng nó tìm bằng cách
dò, không phải bằng ký ức. Nó không biết mình đã tìm ra 33% lúc 20 giờ và giờ
cần 51%. Nó phải dò lại từ đầu, mỗi lần môi trường đổi.

**Trời nắng lên, ấm dần:** đối xứng, nhưng tệ hơn một chút — công suất phải đi
xuống, mà phía xuống là phía bị `min_step` + slew cùng giới hạn. Hệ thống phải đi
qua đúng vùng bang-bang 12% để tìm được mức thấp hơn.

**Đây chính là nơi neo công suất có ý nghĩa.** Không phải để làm đẹp biểu đồ, mà
vì:
- Hệ thống hiện **không có chỗ nào để nhớ** `P*` cũ.
- Mỗi lần môi trường đổi là một lần săn lại từ đầu, với biên độ 12% mỗi bước.
- Thời gian hồi phục do **hằng thời gian của cây nhiệt** quyết định, không phải
  bội của controller. Chỉnh gain **không** làm nó nhanh hơn.

### 13.6 LỖI 5 — thoát standby giữa lúc đang leo: mục tiêu bị kéo về nhiệt hiện tại

```python
elif standby_pct is not None:
    h.compute_power_plus_time(temp)
    h.plus_time_pid.sync_state_to_dispatched(standby_pct, temp)   # dòng 4076
```

` sync_state_to_dispatched` đặt `_sp_internal = temp` — **tức đặt mục tiêu nội
bộ bằng nhiệt độ hiện tại, không phải setpoint 33.5**. Và nó chạy **mỗi tick** suốt
thời gian standby, nên trong suốt thời gian đó ramp của `setpoint` không bao giờ
tích luỹ được gì.

Kịch bản đúng bài toán này — "chờ gà" (standby) chính là lúc khu úm còn lạnh:

```
Vào standby lúc 28.5 °C, standby giữ nhiệt dần lên
Thoát standby lúc 31.0 °C  →  _sp_internal = 31.0, setpoint = 33.5
→ ramp 0.4 °C/min phải mất 2.5/0.4 = 6.25 phút mới về lại 33.5
```

Trong 6.25 phút đó controller coi mục tiêu là 31.0 chứ không phải 33.5. Vì cây
nhiệt leo chậm (0.034 °C/phút ≪ 0.4 °C/min của ramp), `_sp_internal` lập tức vượt
lên trên nhiệt thực → err dương → sàn 12% kích hoạt → công suất bật 100% trong
**chưa đầy 30 giây**.

Trường hợp này **may mắn**: chính sàn 12% đã cứu nó. Nhưng đó là hai cơ chế
chống nhau — sàn 12% vốn gây ra dao động ở §13.3 thì ở đây lại cứu được một
sai lệch mục tiêu. Cùng một tham số, hai hậu quả đối nghịch, tuỳ ngữ cảnh.

### 13.7 Vì sao neo là bắt buộc chứ không phải xa xỉ

Ghép lại §13.2 và §13.3, có một **mâu thuẫn không thể giải bằng tham số**:

```
Cây nhiệt:  quét full 0→100% chỉ dịch 0.03 °C / 50 s
            → muốn dịch 0.1 °C (một bước "có nghĩa") phải giữ 100% suốt ~3 phút
Tầng chấp hành: DAC 8-bit, băm 1% được dễ dàng
```

**Tầng chấp hành giải quyết được mức 1%. Cây nhiệt không đáp ứng được mức 1%.**
Nên "trim mịn 1–2%" là **bất khả thi bằng cách trim công suất** — mọi bước đủ
lớn để cây nhiệt cảm nhận đều lớn hơn nhiều so với nhiễu, và mọi bước nhỏ hơn
đều là nhiễu.

Đó chính là lý do khiến chuyên gia đề xuất time-proportioning ở firmware — và
đó cũng là lý do phương án đó không cứu được: nó làm mịn *tín hiệu điện*, không
làm mịn *nhiệt độ*.

**Đường thoát không nằm ở tầng chấp hành mà ở tầng quyết định.** Sửa mức cân bằng
`P*` bằng 1% mỗi vài phút *không* đòi cây nhiệt phải đáp ứng trong 1% — nó chỉ
đòi hệ thống nhớ được `P*` và biết nó đã lệch bao nhiêu. Đó chính là neo, và đó là
lý do tại sao ở §11.2 tôi kết luận mục tiêu của chuyên gia vẫn đạt được mà không
cần sửa firmware.

Tóm lại: **trim mịn không phải là yêu cầu thẩm mỹ, mà là hệ quả bắt buộc của việc
thiếu mô hình.** Không có neo thì bước tối thiểu bị chặn dưới bởi cây nhiệt và
trên bởi sàn 12%, và hệ thống bị kẹt ở bang-bang 12% — không phải vì gain sai, mà
vì **không có chỗ nào để ghi nhớ**.

### 13.8 Cần đo mới, đo được thì chốt được

| # | Cần đo | Vì sao chặn quyết định |
|---|---|---|
| 1 | Tốc độ **lên** ở 100%, đo ở 28.5 °C (không chỉ 33.5) | Con số 2.3 giờ ở §13.1 là cận dưới. Biết thật mới dựng được kế hoạch khởi động. |
| 2 | Tốc độ **xuống** khi cắt 0% tại 33.5 °C | Quyết định tiền đề của `descent_scale` là đúng hay sai (§13.4). |
| 3 | Có thực sự tới được 100% không, hay bị kẹt dưới trần nào đó | `max_output=100` **không** chừa đầu dự phòng nào như comment lớp hành nói. Nếu kẹt ở 100% thì mọi tình huống khẩn cũng không còn quyền hành động. |
| 4 | `P*` thật ở 33.5 °C, ban ngày và ban đêm | Chưa có neo, nhưng đây là số để hiệu chỉnh mọi thứ khác. Đo được bằng phương pháp hai mức ở §11.4. |

Không nên sửa tham số nào trước khi có 4 số này. Cả ba lỗi §13.2–13.4 đều là
**hệ quả của thông số**, nhưng thông số nào là sai thì chỉ biết sau khi đo.


---

## 14. Đo lại từ dữ liệu sẵn có — 4 phép đo của §13.8 đã không cần thiết (2026-09-30)

Câu hỏi đặt ra: *dựng phép đo cho §13.8 có làm phiền gà không?* Trả lời:
**không, vì phần lớn dữ liệu đã nằm sẵn trong `sensor_data`.** Toàn bộ §14 này
là truy vấn `SELECT` thuần — không chạm controller, không phát lệnh MQTT,
không ghi gì. Gà không biết có phép đo.

### 14.0 Sửa một kết luận cũ: log tick-resolution đã tồn tại từ trước

§7 và §8 kết luận "không có bản ghi công suất ở độ phân giải theo tick". **Sai.**
`sensor_data` có `sensor_type = 'brooder_power'` ghi **đúng 5.00 s**, ghép khớp
1.439/1.439 mẫu với `brooder_temp` trên `esp32-2588` (id 31).

Lý do sai: §7/§8 chỉ tra `brooder_power_history`, vốn chỉ ghi *khi có thay đổi* và
throttle ~60 s. Bảng ghi tick thật là đã có sẵn, ~31.400 mẫu ghép cặp / 48 giờ.

**Đừng lặp lại lỗi này:** audit dữ liệu phải tra `sensor_data` trước, không
được dừng ở bảng tổng hợp.

### 14.1 Phân bố vận hành: bài toán là của BAN ĐÊM

30 giờ gần nhất, chỉ `IncrementalInverterController`:

| | % thời gian ~0 % | % thời gian 100 % | P trung bình | Nhiệt độ TB |
|---|---|---|---|---|
| Ban ngày 07:00–18:30 | **77,0 %** | 4,9 % | 14,4 % | 34,05 °C |
| Ban đêm 18:30–07:00 | 6,1 % | **41,2 %** | 76,3 % | 32,78 °C |

Ban ngày zone nằm **trên** setpoint và tự trôi, heater tắt 3/4 thời gian. Toàn bộ
bài toán neo công suất — và toàn bộ lý do cần thang 200 % — nằm ở ban đêm.

### 14.2 Đường gain tĩnh, tách ngày/đêm (7 ngày, dải 32.5–33.5 °C)

| P (%) | Ban ngày °C/phút | **Ban đêm °C/phút** |
|---|---|---|
| 0–9 | −0,036 | **−0,176** |
| 20–29 | +0,026 | −0,116 |
| 40–49 | −0,036 | −0,053 |
| 60–69 | +0,054 | −0,051 |
| 70–79 | +0,106 | −0,026 |
| 80–89 | +0,147 | −0,023 |
| 90–99 | +0,112 | **+0,016** |
| 100 | +0,044 | +0,054 |

**`P*` ban đêm ≈ 90 %** — crossing nằm giữa nhóm 84,5 % (−0,023) và 94,9 % (+0,016),
tức giữa hai nhóm dấu trái–phải rõ ràng. Đường này đơn điệu, không bậc nhảy.

> ⚠ **Đây là số đo của zone 49 trong tuần cuối tháng 9 — KHÔNG phải hằng số để
> đưa vào code.** Nó là *giá trị khởi tạo* (prior) cho ước lượng tự học của
> bộ điều khiển, và là *biên kẹp* để một phép đo hỏng không kéo neo đi đâu.
> Xem [NGUYÊN TẮC CHỈNH](#-nguyên-tắc-chỉnh--đọc-trước-mọi-thứ-khác) ở đầu file
> và §16.

**Mất nhiệt ban đêm gấp 4,9 lần ban ngày** (−10,6 °C/giờ so với −2,2 °C/giờ).
Đây là con số lượng hoá chính xác lý do failsafe chỉ bật 18:30–07:00 (§11.6b).
Ngoài khung đó, giữ 1500 W là lãng phí thật sự.

### 14.3 `P*` ban ngày: KHÔNG xác định được, và lý do đã đổi

Giả thuyết ban đầu của tôi: bảng ban ngày phi đơn điệu vì lẫn *boost*. **Sai.**

Lọc theo `source` (số mẫu trong dải 32.5–33.5 °C): `boost` chỉ **4 mẫu**,
`standby` 2, `plus_time` ~1.100, `cmd_ack` ~8.300, `pid` ~2.300. Boost không giải
thích được gì.

Nguyên nhân thật: ban ngày nhiệt môi trường trôi (nắng), nên ở công suất cố định
vẫn có xu hướng riêng. **Quan hệ P ↔ dT/dt ban ngày không phải một gain tĩnh.**

> Hệ quả thay đổi so với §13.8: **anchor chỉ cần chạy ban đêm.** Ban ngày zone
> tự trôi ở 77 % thời gian, đặt anchor cho nó là lãng phí, và dữ liệu ở tầng
> công suất thấp ban ngày lẫn nhiễu nặng nhất.

### 14.4 Các đoạn chạy liên tục: bằng chứng thực nghiệm cho thang 200 %

Tách từng đoạn giữ nguyên công suất ≥ 25 phút, hồi quy nhiệt độ theo thời gian
*bên trong từng đoạn*:

| | Đoạn | Mẫu | TB thời lượng | **dT/dt** | Nhiệt độ |
|---|---|---|---|---|---|
| Ban ngày, P = 0 % | 2 | 4 | 4,3 phút | −0,056 °C/phút (−3,4 °C/giờ) | 33,21 °C |
| **Ban đêm, P = 100 %** | 4 | 10 | 4,2 phút | **−0,0028 °C/phút** | 32,60 °C |

**Ban đêm ở 100 % toàn công suất mà nhiệt độ vẫn tụt.**

> ⚠️ **Chỉ 14 mẫu.** Đủ để chỉ hướng, **không đủ làm bằng chứng**. Không dựng
> kết luận nào lên 14 điểm này.

Khớp với §14.2: nhóm 100 % ban đêm trung bình **+0,054 °C/phút** — nhưng đó là các
*cú bùng ngắn* đi trên nhiệt dự trữ. Ở trạng thái chạy liên tục thì âm. Đây là lập
luận thực nghiệm mạnh nhất cho thang 200 %, mạnh hơn mọi lý thuyết đưa ra trước:
**41 % thời gian ban đêm kẹp trần mà vẫn không đủ.**

### 14.5 Cảm biến — ĐÃ SỬA 2026-09-30, bản gốc SAI

> 🔴 **Bản gốc của mục này sai theo hai cách. Đã sửa ở dưới.**
>
> **Sai 1 — so chéo zone.** Bản gốc ghép `esp32-6798` vào cùng nhóm với
> `esp32-2588` và kết luận "khớp gần như tuyệt đải". Nhưng
> `brooder_zone_sensors` ghi rõ: `esp32-6796` → zone **49** (gắn `esp32-2588`),
> `esp32-6798` → zone **50**. Hai zone khác nhau. Dòng `6798` **phải gạch bỏ**.
>
> **Sai 2 — phóng đại độ chính xác.** Bản gốc viết *"0,02 °C, thấp hơn nhiều lần
> độ phân giải SHT40"*, chỉ nhìn **trung bình** và bỏ qua **độ lệch chuẩn**.
> Trung bình khớp 0,02 °C thật, nhưng độ rải thì **cùng cỡ `deadband_c`**.
>
> Chi tiết về chỗ sai 2 và hệ quả: **§14.8b**.

#### 14.5b So sánh đúng (cùng zone 49, trung bình theo bucket 10 phút)

| So sánh | Sai lệch TB | Độ lệch chuẩn | R² |
|---|---|---|---|
| `esp32-2588.brooder_temp` − `esp32-6796` (SHT40 trong úm zone 49) | **+0,044 °C** | **0,19** | 0,969 |

**Kết luận đúng, và yếu hơn bản gốc nhiều:**

- Sai lệch trung bình rất nhỏ (0,04 °C) → node đọc đúng vùng, **không cần đổi
  cảm biến, không cần lắp thêm gì**. Phần này giữ nguyên.
- **Nhưng độ rải 0,19 °C là cùng cỡ `deadband_c = 0,2`.** Bản gốc bỏ qua điều này.
  Hệ quả: dùng `brooder_temp` làm đầu vào cho ước lượng `P*` thì **nhiễu đo vào
  cùng cỡ vùng chết của controller** → phải lọc dài hơn đã tính ở §16.4.

> Bảng ở trên là bản so sánh hợp lệ duy nhất. Mọi phát biểu trong bản gốc §14.5
> về `esp32-6798` đã bị thu hồi.
- `brooder_power_history` hôm nay: `setpoint_c = 33.0` nhưng `pid_input_c` TB
  **33,43**. Trung bình này lẫn cả ban ngày (zone trôi ở 34 °C) nên **không kết
  luận** zone chạy vượt setpoint. Muốn biết thật phải tách theo khung giờ.

### 14.6 Hai cảnh báo về phương pháp

1. **Nhãn `source` là nhãn *sự kiện*, không phải nhãn *chế độ*.**
   `plus_time` chỉ ghi *khi công suất thay đổi*, nên "nguồn gần nhất" dính lâu
   hơn nhiều so với thời gian thực sự mà nguồn đó điều khiển. Dùng để tách *boost*
   thì được. Dùng để kết luận "ai đang chạy lúc này" thì **không**.
2. **Hồi quy tuyến tính 3 tham số `dT/dt = a·P + b·T + c` cho `R² = 0,03`** trên
   cùng dữ liệu — vô dụng. Bảng nhóm ở §14.2 đúng, nhưng `stddev` trong mỗi nhóm
   ≈ 0,2, tức **nhiễu lớn hơn tín hiệu gấp ~4 lần**. Sai số quanh `P*` ≈ 90 %
   có lẽ rộng vài chục phần trăm.
   → `P* = 90 %` là **ước lượng thô để bắt đầu, KHÔNG phải hằng số để hardcode.**
   Nó ủng hộ kết luận §13 rằng anchor phải là ước lượng chậm, có kẹp, trộn dần.

### 14.7 Chốt §13.8

| # | Mục §13.8 | Kết luận |
|---|---|---|
| 1 | Tốc độ lên ở 100 % | **Không cần** — có sẵn ở cột 100 % (§14.2) |
| 2 | Tốc độ xuống ở 0 % | **Không cần** — có sẵn ở cột 0 % |
| 3 | Có tới được 100 % không | **Có** — 5.265 mẫu đúng 100 % / 48 giờ ≈ 7,3 giờ; và bị kẹp 41 % thời gian ban đêm |
| 4 | `P*` thật ban ngày và ban đêm | **Ban đêm ≈ 90 % (đo được). Ban ngày: không xác định được** — nhưng cũng không cần (§14.3) |

**Thí nghiệm hai mức 35 phút ở §11.4 — khỏi cần, không phải vì đã đo xong, mà vì
nó gây khó chịu cho gà để lấy một con số mà dữ liệu ban đêm đã cho với độ tin cậy
tương đương.**

### 14.8 Điều chưa làm

- **Chưa sửa một dòng code nào.** Mọi thứ ở §14 là phép đo read-only.
- **Chưa ghi §14 này vào `docs/plus-time-tuning.md`.** Đoạn "đặt `descent_scale`
  từ tỉ lệ thời gian lên/xuống đo được" ở đó **chưa có số** — mục 2 của §13.8 bị
  đánh dấu là không cần, nhưng thực ra dữ liệu ban đêm chỉ cho tỉ lệ ở 0 % và
  100 %, chưa phải tỉ lệ thời gian lên/xuống cần cho `descent_scale`. Phải ghi
  caveat này khoảng 1 tiếng nữa khi triển khai.
- Thang 200 % vẫn **chưa triển khai** (mục §12.5-1). §14.4 là bằng chứng cho nó,
  không phải phép triển khai.

---

## 15. Công thức lý tưởng: thời gian tối thiểu để sửa xong một sai số (2026-09-30)

Xuất phát từ câu hỏi của operator: *nếu hệ thống phải tăng/giảm bao nhiêu thì
"gần đúng nhất"? Có bảng lý tưởng nào không, và tìm ra bằng cách nào?*

### 15.0 Sửa một cách trình bày sai của tôi

Ở §14 tôi đưa ra "ΔP = 27,3 × |e| %/tick" như thể đó là bước một phát để triệt
tiêu sai số. **Sai cách hiểu.** Một bước 27,3e %/tick chỉ tạo ra 0,0069e °C —
tức cần **12 phút** mới triệt tiêu xong e.

Số học thì đúng, **diễn giải thì sai**. Ta đã lẫn giữa *"bước"* và *"tốc độ"*.

Đây là manh mối dẫn tới toàn bộ §15: **thứ cần tìm không phải một bảng bước,
mà là một luật tốc độ.** Vật lý không quan tâm ta chia bước ra bao nhiêu tick —
nó chỉ quan tâm *tổng* công suất đổi trong *bao lâu*.

### 15.1 Công thức gốc

Triệt tiêu sai số `e` trong thời gian `τ` đòi hỏi tổng công suất đổi:

```
ΔP_total = e / (G · τ)
```

và bị ràng buộc bởi **đầu ra còn trống**:

```
ΔP_total ≤ headroom = max_output − P*
```

Ghép lại, ta được **thời gian tối thiểu bắt buộc** để hệ thống có thể sửa xong
một sai số — một đẳng thức của *vật lý*, không phải của *thuật toán*:

```
        e
τ_min = ───────────
        G · headroom
```

Ba số đo được đủ để sinh ra bảng, không cần thử–sai:

| Số | Giá trị | Nguồn |
|---|---|---|
| `G` | 0,00305 °C/phút cho mỗi 1 % công suất | hồi quy §14.2 |
| `P*` | 90 % ban đêm | §14.2 |
| `σ` | 0,039 °C / tick 5 s | đo trên `brooder_temp` |

### 15.2 Bảng: không có bảng bước nào cứu được khi thiếu công suất

**Thang 100 % hiện tại — headroom = 10 %:**

| Sai số `e` | `τ_min` |
|---|---|
| 0,1 °C | 3,3 phút |
| **0,2 °C (= `deadband_c`)** | **6,6 phút** |
| 0,5 °C | 16,4 phút |
| 1,0 °C | 32,8 phút |
| 2,0 °C | 65,6 phút |
| 5,0 °C (khởi động 28,5 → 33,5) | **2 giờ 44 phút** |

**Thang 200 % — headroom = 110 %, `G` gấp đôi:**

| Sai số `e` | `τ_min` |
|---|---|
| 0,2 °C | 0,6 phút |
| 0,5 °C | 0,7 phút |
| 1,0 °C | 1,5 phút |
| 2,0 °C | 3,0 phút |
| 5,0 °C | **15 phút** |

Kết luận cứng: **ở thang hiện tại, kể cả khi hệ thống "biết" sai, nó cũng không
thể sửa xong nhanh hơn 6,6 phút cho đúng một `deadband_c`.** Controller đang
yêu cầu một việc mà cơ cấu cơ không cho phép.

Và 2 giờ 44 phút cho cú khởi động 28,5 → 33,5 là câu trả lời cho câu hỏi của
operator: **không có bảng bước nào sửa được cái này**, vì bảng bước chỉ là cách
viết khác của cùng một tốc độ, mà tốc độ bị bóp bởi headroom.
**Thiếu công suất thì không cứu được bằng thuật toán.**

### 15.3 Controller hiện tại lệch 240 lần

Luật tốc độ lý tưởng:

```
dP/dt = (headroom / τ) · min(1, max(0, |e| − deadband) / (t_band − deadband))
```

Đây **chính là** cấu trúc `rate` sẵn có trong `inverter_temp_controller.py`.
Khác duy nhất: `max_delta` phải bằng `headroom/τ`, không phải con số 20 tùy ý.

Ở thang 100 % ban đêm, `headroom/τ` với `τ = 10` phút = **1 %/phút**.
Controller hiện dùng `max_delta = 20 %/tick` = **240 %/phút**.

> **Lệch 240 lần.** Controller không hỏng — **nó bão hoà.** Nó ra lệnh hết sức
> rồi bị chặn ở tường.

Đây là lời giải thích cuối cùng cho toàn bộ hành vi quan sát được: 43 % thời
gian ở 0 %, 18 % ở 100 %, ban đêm 41 % kẹp trần. Tất cả là **một hiện tượng
duy nhất**: tốc độ ra lệnh lớn hơn headroom 240 lần.

### 15.4 Hai biến để chỉnh — `P*` không phải là biến chỉnh

| Biến | Ý nghĩa | Nơi chỉnh |
|---|---|---|
| **`τ`** | Chấp nhận sai số bao lâu thì xong. **Biến thật sự duy nhất còn lại tự do** | `max_delta_per_cycle` (hiện 20) |
| **`deadband_c`** | Phải **nhỏ hơn** `τ_min` mà ta chọn, nếu không controller chốt trước kịp sửa | hiện 0,20 |

Ràng buộc liên kết: `deadband_c < τ_min(deadband_c)`.
Với `τ = 10` phút ở thang 100 %: `deadband < 0,3` — hiện đang 0,2, vừa khít,
**nhưng chỉ vì headroom đang bằng 10 %**.

> **`P*` KHÔNG phải là biến chỉnh.** Tôi đã liệt kê nó vào bảng trên như một
> "biến phải chỉnh" — sai. `P*` là **trạng thái ước lượng của hệ thống**, thay
> đổi liên tục theo mùa, theo tuổi gà, theo số con, theo cách đặt cảm biến.
> Nó không nằm trong bảng tham số và không được chỉnh tay.
>
> Tương tự, `G` **không phải tham số cần chỉnh** — nó là hằng số vật lý của
> cây, thay đổi theo mùa và theo zone. Hệ thống phải **tự đo lại** nó, không ai
> đặt tay vào.
>
> Đây là ranh giới quan trọng: **`τ` và `deadband_c` là quyết định thiết kế của
> con người; `P*` và `G` là thứ hệ thống phải tự biết.** Lấy nhầm nhóm là quay
> lại tư duy fit.

### 15.5 Bảng thang của operator — đánh giá

Operator đề xuất: `≥0,5 °C → 20 %`, `0,3–0,5 → 15 %`, `0,2–0,3 → 10 %`,
`0,1–0,2 → 6 %`, `≈0 → 2 %`.

So với `ΔP_ideal` theo `G` (một phát, τ = 1 tick):

| `\|e\|` | Operator | Theo `G` | Tỉ lệ |
|---|---|---|---|
| ≥ 0,5 | 20 % | 13,7 % | 1,46× |
| 0,3–0,5 | 15 % | 8,2 % | 1,83× |
| 0,2–0,3 | 10 % | 5,5 % | 1,83× |
| 0,1–0,2 | 6 % | 2,7 % | 2,2× |
| ≈ 0 | 2 % | 0 | ∞ |

**Hình dạng đúng, toàn bộ nhân quá ~1,8×.** Không ngẫu nhiên — đó là trực giác
đặt vào một cây chưa từng đo gain.

**Chỗ sai thật sự là vùng 2 %.** Một bước 2 % tạo ra 0,0005 °C trong một tick —
nhỏ hơn nhiễu 80 lần. Thời gian giữ tối thiểu để vượt 2σ (0,08 °C):

| ΔP | Thời gian giữ |
|---|---|
| 20 % | 1,3 phút |
| 6 % | 4,4 phút |
| **2 %** | **13,1 phút** |

Vấn đề **không phải 2 % quá nhỏ, mà là bước nhỏ phải được trải dài theo thời
gian, không phải chia nhỏ theo tick.** Cùng một tổng ΔP, trải ra 13 phút thì
thật; dồn vào một tick thì là rác.

> **Sửa một chỗ tôi đã nói sai ở §11.4:** tôi bác bỏ time-proportioning vì
> sợ chấn đốt flicker, tức băm cắt phần cửa (burst firing). **Lý do bác bỏ đó
> không áp dụng.** Time-proportioning ở đây *giãn công suất ra theo thời
> gian*, phần tử vẫn thấy một mức DC thay đổi chậm — không có burst firing,
> không nguy hiểm cho sợi carbon. `docs/inverter-heat.txt` cấm burst firing,
> **không** cấm việc điều chỉnh mức DC chậm.

**Ưu điểm thật của bảng thang:** nó **xoá sạch mâu thuẫn ở §13.3 LỖI 2**. Không
còn hai kênh (trim 2 % vs step 12 %) tranh nhau, chỉ còn một luật duy nhất:
bước là hàm của `e`. `trim_rate_pct` và `min_step_pct` cùng biến mất, và cái
chết của kênh trim không thể xảy ra nữa.

**Còn thiếu trong bảng thang:**
1. **Chiều giảm.** Bảng cho bước đối xứng, nhưng cây rất bất đối xứng (§14.4).
   Với bảng thang, chiều giảm nhận bước *nhỏ hơn* ở mọi tầng → phía giảm sẽ
   chậm lại, ngược với điều hệ thống cần. Phía nóng phải nhân thêm 1,5–2×.
2. **Không có tích phân.** Là tỉ lệ thuần → sai số dừng ở đâu đó giữa setpoint
   và vị trí hiện tại. Đó chính là "28 %" mà §4b gọi là *điểm controller đang
   cố bò tới và không bao giờ tới nổi*. Thang làm việc bò **đẹp hơn**, không
   làm nó **tới được**.
3. **Ở `|e| < deadband`, ΔU = 0** → tái tạo nguyên bệnh 0–1 % của §4b.

### 15.6 Cảnh báo vận hành

`brooder_power_history` chỉ ghi *khi công suất đổi*, throttle ~60 s. Một bước
2 %/phút sẽ **không bao giờ được ghi**. Sau khi áp luật tốc độ, timeline audit
sẽ **im lặng trong khi bộ điều khiển vẫn đang bò từng bước** — tạo đúng cảm
giác "không thấy gì thay đổi" mà §4b mô tả. Muốn thấy phải nhìn `sensor_data`
(5 s, đã có sẵn).

### 15.7 Chưa làm

- **Chưa sửa một dòng code nào.** §15 thuần túy là phép đo và phân tích.
- Thang 200 % vẫn **chưa triển khai** (§12.5-1). §15.2 cho thấy nó là **tiền đề**,
  không phải phần thưởng.
- `P*(33,2 °C)` chỉ **ước lượng** 92 % (nội suy từ 90 % ở 33,0 °C), chưa đo.
  Nhưng theo §16, con số này **không nên có mặt trong code dưới bất kỳ hình
  thức nào**, kể cả làm prior, cho tới khi `dP*/dT` đã được đo (xem §16.5).
- Chưa có `auto-tuner`. `docs/plus-time-tuning.md` §5 vẫn ghi "cần tín hiệu ở
  tần số tick thật" cho Kp/Ki/Kd — nay đã có: đó chính là `sensor_data` 5 s.
  **Nhưng** xem [NGUYÊN TẮC CHỈNH](#-nguyên-tắc-chỉnh--đọc-trước-mọi-thứ-khác):
  `auto-tuner` fit tham số từ lịch sử là hình thức tinh vi nhất của tư duy fit.
  Thứ cần build **không phải** tuner, mà là **ước lượng tự học** trong bộ điều
  khiển — xem §16.

---

## 16. Đây là MÔ HÌNH, không phải FIT (2026-09-30)

Operator nói đúng: *"thứ chúng ta xây dựng không phải fit như nào, mà là một
mô hình đầu não chỉ huy cho các zone biết được nó cần tăng giảm công suất
thế nào trong trường hợp này."*

Tôi đã ngộ nhận. Ở §14–§15 tôi đo được `P*` rồi bắt đầu nghĩ chuyện **đóng
bảng tra cứu theo giờ** và chạy theo. Đó là tư duy fit, và nó sẽ hỏng ngay khi
gà lớn thêm, úm rộng thêm, đổi cảm biến, đổi heater, sang mùa, hay sang zone
khác.

### 16.1 Ba loại thứ, không được trộn

| Loại | Ví dụ | Ai quyết định |
|---|---|---|
| **Quyết định thiết kế** | `τ`, `deadband_c`, `t_band_c` | con người, một lần, rồi để đó |
| **Hằng số vật lý của cây** | `G`, `P*` | **không ai** — hệ thống tự đo lại liên tục |
| **Số đo lịch sử** | `P*` tuần cuối tháng 9, bảng 24 giờ | chỉ làm *prior* khởi tạo + biên kẹp |

Lỗi của tôi ở §15.4 là đã xếp `P*` vào nhóm "biến phải chỉnh" — tức coi một
đại lượng trạng thái là một hằng số thiết kế.

### 16.2 Vì sao hệ thống **tự** ước lượng được

Cân bằng là chỗ `dT/dt = 0`. Ở công suất `P` đang chạy:

> `dT/dt > 0` ⟹ cân bằng nằm **cao hơn** `P`, và ngược lại.

Nên không cần biết gì về gà, không gian, hay heater — chỉ quan sát phản ứng
của chính mình. Đi lên và đi xuống, tìm chỗ `dT/dt` đổi dấu.

Và `dT/dt` đo được **đã bao gồm sẵn** nhiệt chồn gà, diện tích úm, hiệu suất
heater — vì giữa hai lần đo ở hai mức công suất, phần nhiệt chồn gà triệt tiêu.
Đây là lý do §10 kết luận **không cần cảm biến môi trường**.

| Thay đổi ngoài đời | Ai tự bù | Mất bao lâu |
|---|---|---|
| Gà lớn, thêm con, úm rộng thêm | ước lượng (qua `dT/dt`) | giờ → 1 ngày |
| Gà túm tụm / chạy nhiều khi đêm lạnh | ước lượng | vài chục phút |
| Dời cảm biến, thay heater | ước lượng | một cú nhảy, vài giờ |
| Sang mùa | ước lượng | liên tục, không ai phải sửa |

### 16.3 Kiến trúc ba tầng

| Tầng | Vai trò | Tốc độ | Nguồn |
|---|---|---|---|
| **Ước lượng** | Số dùng thật | phút → giờ | đo online từ `dT/dt` của chính nó |
| **Prior** | Khởi tạo + **kẹp** trong khoảng hợp lý | cố định | lịch sử đo được |
| **Vòng tỉ lệ** | Xử lý phần dư quanh `P*` | tick | `rate` sẵn có |

Prior có **đúng hai** nhiệm vụ: khởi động, và kẹp. Nếu phép đo điên thì neo
không được chạy ra 0 % hoặc 200 %.

### 16.4 Nghịch lý, và vì sao prior vẫn cần

**Càng thích nghi thì càng phải chậm.** `dT/dt` có nhiễu lớn hơn tín hiệu ~4 lần
(§14.6), nên ước lượng phải lọc hàng chục phút mới tin được — đổi lại khi *có*
thay đổi thật, nó phản ứng chậm.

Đó chính là lý do prior vẫn cần: **prior cung cấp phần lớn giá trị, ước lượng
chỉ sửa lệch.** Giống hệt kết luận §10 — *anchor phải là ước lượng chậm, có
kẹp, trộn dần; không bao giờ là tuyến phòng thủ cuối.*

### 16.5 Rút lại một kết luận tôi đã nói quá sớm

Tôi đã nói ở §14 rằng *"không cần bảng theo setpoint vì `P*` gần như phẳng"*.
**Câu đó chưa được chứng minh và có lẽ sai.**

| Dải nhiệt độ | `P*` ban đêm | `P*` ban ngày |
|---|---|---|
| 31,5–32,0 | 79,9 % | 19,3 % |
| 32,0–32,5 | 83,1 % | 31,3 % |
| 32,5–33,0 | 81,5 % | 33,9 % |
| 33,0–33,5 | 85,2 % | 22,4 % |
| 33,5–34,0 | 81,8 % | 7,4 % |

Ban đêm trông phẳng, nhưng ban ngày cùng dữ liệu cho `dP*/dT ≈ −30 %/°C`. Nếu
đúng, thì 33,0 và 33,5 chênh nhau ~15 điểm phần trăm — **không nhỏ**. Bảng ban
đêm chỉ phẳng vì hồi quy đêm **hỏng điều kiện** (R² chỉ 0,03–0,2), không phải
vì vật lý phẳng.

**Trong vòng kín, setpoint và công suất bị trói vào nhau** — đúng cái confounding
§14.3 đã nêu. Nên `dP*/dT` **chưa đo được** từ lịch sử hiện có; nó cần một phép
can thiệp có kiểm soát, chưa đề xuất vì đụng gà.

### 16.6 Bảng `P*` theo giờ — đo được, nhưng chỉ làm PRIOR

| Giờ | `P*` | | Giờ | `P*` |
|---|---|---|---|---|
| 00 | 94,3 % | | 16 | 21,4 % |
| 01 | 94,2 % | | 17 | 37,7 % |
| 02 | 92,9 % | | 18 | 68,0 % |
| 03 | 91,1 % | | 19 | 77,3 % |
| 04 | 91,4 % | | 20 | 71,9 % |
| 05 | 95,8 % | | 21 | 80,4 % |
| 06 | 79,1 % | | 22 | 85,8 % |
| 07 | 71,4 % | | 23 | 88,7 % |
| 08 | 50,0 % | | | |
| 09 | 5,8 % | | | |
| 10 | ~0 % | | | |
| 11–15 | ≤ 5 % (`P=0` cả giờ) | | | |

Điều đáng chú ý: **nhiệt độ zone suốt ngày nằm 33,0–33,2** (biến thiên chưa tới
0,4 °C) trong khi `P*` dao động **96 % → ~0 %**. Tỉ lệ 96 lần. Cái quyết định
công suất là **môi trường lúc mấy giờ**, không phải setpoint.

> ⚠ Bảng này là **7 ngày, một zone, cuối tháng 9**. Sang tháng 12–1 cái đêm sẽ
> dốc lên. Giờ 11–15 hồi quy không xác định được (`P=0` suốt giờ, thiếu tương
> phản) — ghi "≤ 5 %" chứ không ghi 0. Giờ 10 cho −20,9 % là nhiễu hồi quy.
> **Tuyệt đối không hardcode bảng này.** Nó chỉ là prior.

### 16.7 Chưa làm

- **Chưa sửa một dòng code nào.** §16 thuần túy là phân tích.
- `P*` online chưa tồn tại. §16.2 là lập luận, chưa phải mã.
- `dP*/dT` chưa đo được (xem §16.5).
- Prior vẫn chưa có nơi lưu. Cần quyết định: bảng trong DB (`sensor_data` suy
  ra) hay khởi tạo từ chính lịch sử `brooder_power_history` khi zone được tạo.

---

## 17. Thí nghiệm hai zone tự nhiên — THẤT BẠI, và lý do (2026-09-30)

### 17.1 Ý tưởng

Operator nói đúng rằng phép đo suy giảm kiểu "đưa zone về 0 %" là không khả thi —
gà vẫn ở trong đó. Và điều chỉnh quan trọng: **phép đo hai mức của §11.4 không
bắt buộc cần 0 %.** Nó chỉ cần **hai mức công suất khác nhau, đo cùng lúc, cùng
môi trường**; nhiệt chồn gà tự triệt tiêu giữa hai lần đo.

Tôi tưởng đã có sẵn: zone **49** (`esp32-2588`) và zone **50** (`esp32-1168`)
cùng ở `barn-05`, cùng controller, cùng bộ tham số, cùng đo cả công suất lẫn
nhiệt độ. Chúng chạy **không đồng pha**:

| Chỉ số (ghép bucket 5 s, 24 h) | Giá trị |
|---|---|
| Tương quan công suất | 0,56 |
| % thời gian lệch > 10 điểm | 58,3 % |
| % thời gian lệch > 25 điểm | 52,5 % |
| Chênh lệch TB | 26,3 điểm phần trăm |

Nghe như một thí nghiệm hai mức miễn phí, read-only, không đụng gà.

### 17.2 Kết quả: KHÔNG CÓ TÍN HIỆU

Hồi quy vi sai trên 31.228 cặp ghép đúng thời gian:

```
(rA − rB) = α·ΔP + β·ΔT
α =  0,00020     R²(ΔP) = 0,001
β = −0,08424     R²(ΔT) = 0,003
corr(ΔP, ΔT) = −0,658
```

**R² = 0,001. Hồi quy trả về rác.** Nguyên nhân là kinh điển: cả hai zone đều
**vòng kín**, nên `P` và `T` không độc lập — chúng bị trói vào nhau bởi chính
vòng điều khiển. Không có cách nào tách `G` ra khỏi nhiễu bằng dữ liệu vòng kín.

### 17.3 Và nguyên nhân thật còn tệ hơn: **không có zone thứ hai**

Đào sâu hơn, hai node **không độc lập**:

| So sánh nhiệt độ (bucket 10 phút, 24 h) | TB | Độ lệch chuẩn | R² |
|---|---|---|---|
| `esp32-1168` − `esp32-2588` | **0,029 °C** | **0,085** | **0,9937** |
| `esp32-1168` − `esp32-6796` | 0,074 | 0,187 | 0,968 |
| `esp32-2588` − `esp32-6796` | 0,044 | 0,189 | 0,969 |
| `esp32-1168` − `esp32-6798` | 0,199 | 0,592 | 0,917 |

Hai node khác nhau khớp nhau **0,085 °C, R² = 0,994** trong 24 giờ — chặt hơn
nhiều so với việc mỗi node khớp với SHT40 thật (0,19). Hai brooder vật lý riêng
biệt, có gà riêng, heater riêng, controller riêng, **không thể** khớp nhau tới
0,085 °C suốt 24 giờ.

Và công suất:

```
P(zone 50) = 0,954 × P(zone 49) − 1,1      R² = 0,935
```

> 🔴 **Zone 50 không phải là một zone độc lập. Nó là bản sao gần như y hệt của
> zone 49: cùng tín hiệu nhiệt độ vào, công suất ra nhân 0,954.** Hai controller
> riêng biệt (mỗi cái có `max_delta = 20` riêng) đang **điều khiển hai heater
> khác nhau từ cùng một tín hiệu nhiệt độ**.

Đây có thể là zone 50 (`ZoneB-WizardTest`, `brooder_heaters` id 62–65) bị ràng
buộc nhầm khi tạo. **Chưa kết luận là lỗi cấu hình hay là cùng một khu úm vật
lý** — cần kiểm tra `brooder_zone_sensors` và cách `HeaterController` ánh xạ
cảm biến cho zone 50. **Nhưng dù là gì thì thí nghiệm hai zone tự nhiên KHÔNG
tồn tại.** Nó phải bị gạch khỏi kế hoạch.

> ⛔ **TOÀN BỘ MỤC NÀY BỊ THU HỒI — xem `§17.3b`.** Cả bảng trên là **hiện tượng
> do bộ lọc**, không phải do ràng buộc nhầm. Zone 50 cấu hình đúng.

### 17.3b SỬA 2026-10-01 — zone 50 **KHÔNG** phải bản sao. Cả bảng trên là hiện tượng do bộ lọc, không phải do cấu hình.

Tôi đã kết luận ở §17.3 rằng zone 50 bị ràng buộc nhầm. **Kết luận đó sai**,
và nguyên nhân thật của cả bảng số liệu trên là một điều tôi đáng lẽ phải thấy
trước.

#### Lý do: `sensor_data.brooder_temp` KHÔNG phải là nhiệt độ đo được

`sensor_data` có hai cột được ghi bởi **server**, không phải bởi thiết bị:

- `brooder_service.py:1757` — `VALUES (NOW(), $1, $2, $3, NULL)` với biến `temp`
- `brooder_service.py:4175` — cùng câu, với biến `first_input`

Cả hai biến đó là **PID input** — tức nhiệt độ đã blend + low-pass α=0,3, chính là
tín hiệu mà controller dùng để quyết định. Không tồn tại đường nào trong server
ghi một giá trị `temperature` từ MQTT vào `sensor_data.brooder_temp` cho thiết bị
loại `brooder`.

Điều này khớp với phần cứng: `esp32-2588` (id 31) và `esp32-1168` (id 67) đều là
`device_type = 'brooder'` — firmware *pure actuator*, ghi chú dòng 24 nói rõ
*"KHÔNG đọc SHT40"*. Chúng **không có** cảm biến để báo nhiệt độ. Cảm biến thật
của chúng là `esp32-6796` (id 25) và `esp32-6798` (id 64), hai `dual_sht40` riêng.

Nên `brooder_temp` của hai node chính là **tiếng vọng của vòng kín**: đọc lại
chính tín hiệu mà vòng kín vừa dùng. Đó là lý do `dT/dt = a·P + b·T + c` cho
R² = 0,03 (§14.6) — **không phải nhiễu cây thật mạnh, mà là tự tương quan.**

#### Vì sao hai node khớp nhau 0,085 °C

Không phải vì chung nguồn tín hiệu, mà vì **cùng kết quả**:

- hai zone cùng setpoint 33 °C, cùng `max_total_w` 3000, cùng loại heater 2 kênh;
- hai controller cùng luật, cùng `max_delta`, cùng deadband;
- mỗi vòng đều bị kéo về setpoint.

Hai vòng kín giống nhau, trên hai khối nhiệt gần giống nhau, chạy 24 giờ, **phải**
hội tụ về cùng một đường cong. Khớp 0,085 °C là **hệ quả**, không phải nguyên nhân.
Bằng chứng: đường công suất `P(50) = 0,954·P(49) − 1,1` cũng chỉ là cả hai cùng
bám setpoint bằng một luật giống nhau.

#### Tier-1 của zone 50 chạy đúng

Truy vấn `brooder_service.py:4232` lọc `bzs.zone_id = $1 AND (heater_id = $2 OR
(is_shared AND heater_id IS NULL))`. Zone 50 có đúng 2 dòng, `heater_id = NULL`,
`is_shared = TRUE` → khớp. `sensor_latest` cho `esp32-6798` có đủ `temperature`
sub `a` và `b` → `LEFT JOIN` khớp, giá trị 32,10 °C lúc 01:32 UTC.

Và bằng chứng mạnh nhất là tương quan **phần dư** (đã trừ chu kỳ ngày đêm bằng
trung bình trượt 30 phút, bucket 5 phút, 48 h, n = 533):

| | vs `esp32-6796` (zone 49) | vs `esp32-6798` (zone 50) |
|---|---|---|
| `esp32-2588` (node 49) | **0,861** ✓ cặp của nó | 0,704 |
| `esp32-1168` (node 50) | 0,747 | **0,790** ✓ cặp của nó |

Ở phần dư thì **mỗi node khớp cảm biến của chính nó tốt nhất**. Bảng mean-abs ở
§17.3 bị sai lệch vì nó so trên giá trị thô, nơi chu kỳ ngày đêm chiếm hết tín
hiệu và bộ lọc α=0,3 triệt tiêu phần biên độ lớn của `esp32-6798`.

> 🔴 **Bài học về phương pháp (quan trọng hơn kết luận về zone 50).** Tôi đã dùng
> một bảng mean-abs trên dữ liệu thô để kết luận về *cấu hình*, trong khi dữ liệu
> thô bị chi phối bởi chu kỳ chung và bị bộ lọc bóp méo. Phải bỏ thành phần chung
> trước, rồi mới nói được về quan hệ giữa các nguồn. Và phải hỏi *"cột này đến
> từ đâu"* trước khi dùng nó làm chứng cứ.

#### Hệ quả cho §14 — cần đánh giá lại

`§14` lấy anchor từ cặp `brooder_temp` + `brooder_power` trong `sensor_data`. Cả
hai đều do server ghi ra trong **cùng một tick**, từ **cùng một vòng kín**:

```
sensor_data.brooder_power  ← avg trong channels
sensor_data.brooder_temp   ← PID input đã lọc
```

Nên con số `G = 0,00305 °C/min/%P` và `P* ≈ 90 %` ở §14.2 **không phải hằng số vật
lý của cây** — chúng là hệ số của một vòng kín đã đóng. Điều đó **giải thích** vì
sao regression 3 tham số chỉ cho R² = 0,03, và vì sao phân tích "sustained run"
(n = 14) lại cho kết quả trái chiều (−0,003 °C/min ở 100 %) — trong vòng kín, công
suất cao và nhiệt độ giảm là **điều kiện của controller**, không phải quan hệ vật
lý.

Việc sửa đúng không phải là sửa con số, mà là **đổi nguồn đo**: cặp đo đúng phải
là `sensor_data.temperature` của `esp32-6796` (đo thật) đặt cạnh
`brooder_heater_latest_power` hoặc `brooder_power_history` (lệnh thật), **không**
phải `sensor_data.brooder_temp`.

**Chưa làm:** chưa chạy lại §14 bằng cặp đo đúng. Đó là việc đầu tiên nên làm
trước khi dùng bất kỳ con số nào ở §14 vào thiết kế.

#### Vấn đề cấu hình thật của zone 50 (nhỏ, không liên quan control)

| Vấn đề | Mức độ |
|---|---|
| `brooder_zone_sensors.brooder_device_code` = `''` (chuỗi rỗng) ở zone 50, trong khi zone 49 là `esp32-2588` | vô hại — cột này không nằm trong truy vấn Tier-1 |
| `brooder_heaters` zone 50 có 4 dòng, 2 dòng `esp-brooder-WZB` ch1/ch2 để `is_active = false` | rác từ wizard |
| `esp32-6798` có đuôi nhiễu nặng hơn: min 28,76 / max 40,92, trong khi p01–p99 chỉ 30,87–36,66 | nhiễu SHT40, hiếm |

Không cái nào làm sai vòng điều khiển. **Không sửa** — cả ba đều ngoài phạm vi
nghiên cứu.

### 17.4 Điều này không làm hỏng gì ngoài §16

- Kết luận "zone 50 là bản sao" ở §17.3 **đã bị thu hồi** — xem `§17.3b`. Zone 50
  là một zone độc lập, cấu hình đúng, Tier-1 chạy đúng.
- **Nhưng `§17.3b` làm rỗng một thứ lớn hơn nhiều:** `sensor_data.brooder_temp`
  là PID input do server ghi lại, không phải nhiệt độ đo. Toàn bộ anchor ở `§14`
  lấy từ cặp cột đó → **phải đo lại bằng `sensor_data.temperature` của SHT40
  thật.** Việc này nằm trước mọi thứ khác.
- `P*` và `G` ở §14 phải tạm coi là **chưa có**, không phải "ước lượng y như cũ".
- `dP*/dT` vẫn chưa kiểm chứng ngoài đời; theo §11.4 phép can thiệp không nhất
  thiết phải tắt heater — hạ setpoint ngắn ở **một** zone là đủ.

### 17.5 Chưa làm

- **Chưa sửa cấu hình zone 50.** Đã kiểm tra: không có lỗi cấu hình. Ba điểm nhỏ
  ghi ở `§17.3b` để nguyên.
- **Chưa chạy lại §14 bằng cặp đo đúng** (`sensor_data.temperature` ×
  `brooder_heater_latest_power`). Đây là việc kế tiếp.
- `§14.5` đã sửa (xem `§14.5b`).

---

## 18. Chạy lại §14 bằng cặp đo ĐÚNG (2026-10-01)

Script: `scripts/_recheck_anchor.py` (read-only).

### 18.1 Cặp đo mới

| | §14 (sai) | §18 (đúng) |
|---|---|---|
| Nhiệt độ | `sensor_data.brooder_temp` dev 31 | **`sensor_data.temperature` dev 25 = `esp32-6796`** |
| Công suất | `sensor_data.brooder_power` dev 31 | `sensor_data.brooder_power` dev 31 (= `esp32-2588`) |
| Vì sao | nhiệt độ là **PID input** do server ghi lại cùng tick | SHT40 đo thật, độc lập với quyết định của controller |

### 18.2 Cách nhận dạng: chỉ dùng đoạn công suất **giữ nguyên**

Trong vòng kín, `P = f(SP − T)` nên `dT/dt` và `P` luôn tương quan, dù `T` là
phép đo thật. Cách thoát: chỉ giữ lại những đoạn mà **P không đổi**. Trong lúc
đó controller không phản ứng, `dT/dt` mang tín hiệu thuần của cây.

Bucket 60 s, cửa sổ 12 ngày (từ 2026-09-19 14:13, lúc `esp32-6796` bắt đầu ghi):

| | |
|---|---|
| Bucket có đủ 2 dòng | 6006 |
| Đoạn P hằng | 1629 |
| **Đoạn P hằng ≥ 12 phút** | **56** |
| Trong đó nằm trong dải vận hành 30–35 °C | 47 |

> 🔴 **Con số 56/1629 là một phát hiện, không phải giới hạn của phương pháp.**
> Controller **gần như không bao giờ giữ công suất đứng yên** — 96 % thời gian
> nó đang trượt. Đó chính là hệ quả của `min_step_pct = 12` mà operator đã đặt.
> Nó cũng có nghĩa: **không thể đo trực tiếp đường cong truyền động của cây từ
> dữ liệu vận hành** — dữ liệu chỉ có 2 điểm công suất thực sự đứng yên
> dưới 100 %.

### 18.3 Kết quả

**Ban đêm (19:00–06:00 HCM), dải 30–35 °C:**

| P (%) | n | `dT/dt` (°C/phút) | sd | nhiệt độ |
|---|---|---|---|---|
| 80 | 3 | **+0,0037** | 0,0078 | 33,33 → 33,27 |
| 100 | 26 | **+0,0295** | 0,0311 | 32,58 → 33,27 |

**Ban ngày (08:00–18:00 HCM), dải 30–35 °C:**

| P (%) | n | `dT/dt` (°C/phút) | sd | thời lượng |
|---|---|---|---|---|
| **0** | **7** | **−0,0004** | 0,0087 | 259 phút TB |
| 10 | 1 | +0,0170 | — | 43 phút |
| 50 | 1 | −0,0104 | — | 23 phút |

### 18.4 Số mới, và số cũ sai ở đâu

| | §14 (sai) | §18 (đúng) | Sai số |
|---|---|---|---|
| `G` ban đêm | 0,00305 °C/phút/%P | **0,0012** | nhỏ hơn **2,5×** |
| `P*` ban đêm | ≈ 90 % | **75–85 %** | thấp hơn ~10 điểm |
| Dấu của slope ở P=100% | **−0,003** (vẫn nguội) | **+0,0295 ± 0,0061** | **sai dấu** |
| Mất nhiệt ban ngày ở P=0 | −0,036 °C/phút | **−0,0004 ± 0,0033** | sai **~100×** |
| `P*` ban ngày | "không xác định được" | **≈ 0 %** | **xác định được, và bằng 0** |

Hai sai số này không phải nhiễu — chúng **đảo ngược kết luận**:

1. **§14.4 nói "chạy 100 % mà vẫn nguội đi, nên cần thang 200 %".** Đo thật
   nói ngược lại: ở 100 % zone **vẫn nóng lên** +0,03 °C/phút. 100 % **không
   phải** trần thật của cây.
2. **§14.2 nói ban ngày mất nhiệt 4,9× ban đêm, đó là cớ cho cửa sổ failsafe
   ban đêm.** Đo thật: ban ngày ở 0 % **phẳng tuyệt đối**. Không có mất nhiệt
   ban ngày để bù. Cửa sổ ban đêm vẫn đúng vì lý do khác (mất nhiệt ban đêm
   **mới** là thứ thật), nhưng con số dùng để biện minh thì sai.

**Về `G`:** hệ số nhỏ hơn 2,5× là do run 12–24 phút **chưa tới trạng thái
quasi-steady** (khối nhiệt của carbon-fibre + đáy úm còn nóng). Nó là **cận dưới**
của `G` thật, không phải `G` thật. Hệ quả: `τ_min` tính ở §15 bị **lạc quan**,
và khoảng headroom thật còn **rộng hơn** ta nghĩ (100 − 77 = 23 %, không phải 10 %).

**Về `P*` ban ngày ≈ 0:** đây không phải "không xác định được" như §14.3 đã kết
luận. Nó xác định được, và bằng 0. Ban ngày úm **thụ động** — gà + nắng đủ bù.
§14.1 ("77 % thời gian ban ngày ở 0 %") vẫn đúng, nhưng lý do thì sạch hơn nhiều
so với "boost chỉ có 4 mẫu / nhiễu nhiễu".

### 18.5 Một hệ quả phụ đáng chú ý

`ALL` (gộp cả ngày lẫn đêm) cho `R² = 0,175` và `P* = 26 %` — **vô nghĩa**. Không
phải vì dữ liệu bận, mà vì **mất nhiệt thay đổi theo giờ**, nên một đường thẳng
`dT/dt = G·(P − P*)` với `G`, `P*` cố định **về mặt vật lý là sai** — nó giả định
một cây tĩnh.

Đây là lý do kiến trúc 3 lớp ở §16 đúng: `P*` phải là **trạng thái ước lượng
thay đổi theo thời gian**, không phải một hằng số. §14 đã cố ép nó thành hằng
số và ra con số 90 %.

### 18.6 Chưa làm

- Chưa đo lại vùng 50–80 % ở ban đêm — **không có dữ liệu**, vì controller
  không bao giờ giữ yên ở đó. Muốn có phải can thiệp (giữ `max_delta = 0` vài
  chục phút ban đêm ở một mức cố định). Đây là phép thử sạch nhất còn lại.
- Chưa tách hiệu ứng khối nhiệt để ước lượng `G` thật (cần run ≥ 60 phút).
- `§14.2`, `§14.4`, `§14.3` **đã lỗi thời** — đọc `§18.4` thay cho chúng.

---

## 19. Cơ chế dò `G` trực tuyến — không cần thí nghiệm, không cần bỏ gà ra (2026-10-01)

Script: `scripts/_online_G_local.py` (read-only, chưa nối vào controller).

### 19.1 Tôi đặt sai tiêu chí ở §18.2

§18.2 tôi viết: *"controller không bao giờ giữ công suất đứng yên → không thể đo"*.
Đó là **đảo ngược tiêu chí**. Với bộ ước lượng dựa trên **đáp ứng bước**, "không
bao giờ đứng yên" chính là điều kiện lý tưởng — nó là tín hiệu kích thích.

Đếm số bước công suất `|ΔP| ≥ 6%` theo giờ (72 h gần nhất):

| Giờ (HCM) | bước ≥6% | bước ≥12% | max bước |
|---|---|---|---|
| 18:00 | 424 | 424 | 91 % |
| 19:00 | 750 | 750 | 81 % |
| 20:00 | **1006** | 1004 | 77 % |
| 21:00 | 828 | 827 | 100 % |
| 22:00 | 561 | 561 | 98 % |
| 09–17:00 | **0–7** | 0 | ≤10 % |

> 🔑 **Cái bậc thang 12 % mà operator đặt không phải lỗi — nó là tín hiệu kích
> thích miễn phí, vĩnh viễn, ~4000 bước mỗi đêm.** Không cần can thiệp, không
> cần dừng heater, không cần bỏ gà ra. Nó chỉ "lỗi" ở chỗ khác (§15.3: bão hoà
> slew), chứ ở bài toán nhận dạng thì nó là thứ duy nhất giúp ta đo được.

Ban ngày không có kích thích → **không lấy được `G` ban ngày**. Không sao: `G` là
hằng số vật lý của dây carbon, **không có giá trị ngày/đêm**. Chỉ cần nhận dạng
đúng trong những giờ vòng kín thực sự làm việc.

### 19.2 Vì sao phải hồi quy **cục bộ**, không hồi quy một lần

Cây là `dT/dt = G·P − L(t)`, với `L(t)` = tổng tổn thất (nhiệt độ môi trường +
nhiệt gà + UA). `L` **không hằng** — §18.5 đã cho thấy một đường thẳng toàn cục
`dT/dt = G(P − P*)` với `G`, `P*` cố định là **sai vật lý** và cho `R² = 0,175`.

Cách sửa: coi `L` là hằng **trong cục bộ**. Trong 1 giờ, tổn thất gần như không
đổi, nên trong cửa sổ đó `dT/dt = G·P − L_local` có **hai** ẩn số, và ta chỉ
cần `P` **biến đổi bên trong cửa sổ** — nó biến đổi hàng trăm lần mỗi giờ.
Trượt cửa sổ ⇒ ước lượng liên tục, và độ trôi của tổn thất bị **hấp thụ sẵn**
thay vì làm nhiễu độ lợi.

Cửa sổ trượt 1 giờ, `dT/dt` bằng sai phân trung tâm ±2 phút, chỉ nhận cửa sổ
có `span(P) ≥ 40 %` và `G > 0` (nhiều công suất không thể làm nguội).

### 19.3 Kết quả — 10 ngày, 34 635 mẫu 10 s

Cửa sổ hợp lệ: 14 833 / 34 635 (43 %).

| | n | `G` (°C/phút/%P) | IQR | `P*` | IQR | R² TB | span P |
|---|---|---|---|---|---|---|---|
| **Đêm, không lọc** | 9283 | +0,00243 | [0,00118; 0,00395] | 86,7 % | [67; 92] | 0,17 | 96 % |
| **Đêm, R² ≥ 0,30** | 3231 | **+0,00417** | [0,00299; 0,00629] | **85,8 %** | [76; 89] | 0,45 | 100 % |
| Ban ngày, R² ≥ 0,30 | 1437 | +0,00226 | [0,00194; 0,00273] | 51,2 % | [30; 75] | 0,40 | 100 % |

*(số ban ngày **phải bác** — không có kích thích, xem 19.1)*

Theo thời gian, trung vị 2 giờ, chỉ đêm, đã lọc R²:

```
09-28 02:11  G=+0.00271  P*= 79.6%  R2=0.57
09-28 22:49  G=+0.00431  P*= 79.6%  R2=0.41
09-29 06:53  G=+0.00431  P*= 72.9%  R2=0.45
09-29 19:25  G=+0.00408  P*= 76.2%  R2=0.47
09-29 20:43  G=+0.00614  P*= 86.9%  R2=0.53
09-29 22:30  G=+0.00658  P*= 89.3%  R2=0.40
09-30 00:42  G=+0.00654  P*= 88.3%  R2=0.40
09-30 06:19  G=+0.00643  P*= 87.2%  R2=0.39
```

### 19.4 Hai kết luận, khác nhau về độ tin cậy

**`P*` ước lượng TỐT.** 72,9 → 89,3 % qua 8 đêm, phần lớn dồn 78–89 %. Đây là
con số **ổn định**, và nó **cao hơn** ước lượng §18 (75–85 %) và gần §14 (90 %).
Nghĩa là §18 đã **đánh giá thấp** nó: các đoạn công suất-hằng của §18 là một
tập thiên lệch và nhỏ, không đại diện.

**`G` ước lượng KÉM.** Trải 0,0027 → 0,0066 (2,4×), và có một **bước nhảy rõ**
quanh 09-29 20:00 (0,0041 → 0,0061). Chưa rõ là vật lý (gà lớn, thời tiết) hay
do tham số controller đổi. **Chưa được dùng làm hằng số.**

### 19.5 Cổng chất lượng là bắt buộc, không phải để đẹp

| | G |
|---|---|
| Không lọc | trải **0,0002 → 0,0066 (35×)** |
| Lọc `R² ≥ 0,30` | trải **0,0030 → 0,0063 (2,1×)** |

Không có cổng `R²` thì con số dùng để hiệu chỉnh là **vô nghĩa**. Đây là
điểm thiết kế số một: **mọi ước lượng phải đi kèm thanh đo sai số, và feedforward
chỉ dùng nó khi thanh đo đó nhỏ.**

### 19.6 Cái đã thử và **không** dùng

**EKF 3 trạng thái `[T, L, G]`** (state-space, cập nhật mỗi tick 5 s): hội tụ về
`G = −1,0` và giữ nguyên đó suốt 8 ngày. Lý do: khi `P ≈ 0` (ban ngày) `G` không
hề xuất hiện trong phương trình dự đoán, bộ lọc mất phương hướng và trôi tới biên.
Muốn dùng EKF phải **khoá cứng `G > 0`** và **chỉ cập nhật khi `span(P)` đủ lớn** —
tức là phải bổ sung đúng cái cổng chất lượng của 19.5. Khi đó nó chậm hơn hồi
quy cục bộ và không cho thêm gì.

**Không dùng:** kẹp `max_delta = 0` để dò (đề xuất ở tin nhắn trước) — bỏ.

### 19.7 Chưa làm

- Chưa nối vào controller. Đây mới là bản offline chạy trên dữ liệu cũ.
- Chưa tách bước nhảy `G` lúc 09-29 20:00 (thay đổi vật lý hay đổi tham số).
- Chưa xử lý `P*` khi không đủ `span(P)`: hiện vẫn để giá trị cũ đứng yên.
- Chưa tính `G` với cửa sổ ngắn hơn (20–30 phút) để xem độ trễ tốt hơn không.

### 19.8 SỬA 19.4 — `G` **không được nhận dạng**; bước nhảy 09-29 20:00 là **hoàng hôn**

Tôi báo ở 19.4 rằng "bước nhảy `G` lúc 09-29 20:00 chưa rõ vật lý hay tham số".
Đã tách được. Cách tách: **đổi chính các nút của bộ ước lượng** (độ dài cửa sổ,
bán kính sai phân, ngưỡng span). Nếu `G` là vật lý thì nó không được nhúc.

Script: `scripts/_G_sensitivity.py`. Hai kỳ: `pre` = 09-29 17:00–19:00 HCM,
`post` = 09-29 19:00–06:00 HCM.

| cửa sổ | deriv | span | `G` pre | `G` post | tỉ số | `P*` pre | `P*` post |
|---|---|---|---|---|---|---|---|
| 30 | 1 | 40 | 0,00807 | 0,00958 | 1,19 | 48,7 | 87,4 |
| 30 | 1 | 60 | 0,00791 | 0,00896 | 1,13 | 34,5 | 85,1 |
| 30 | 2 | 40 | 0,00682 | 0,00606 | 0,89 | 50,0 | 85,7 |
| 30 | 2 | 60 | 0,00669 | 0,00487 | 0,73 | 36,4 | 82,0 |
| 30 | 4 | 40 | 0,00370 | 0,00225 | 0,61 | 43,3 | 82,9 |
| 30 | 4 | 60 | 0,00398 | 0,00216 | 0,54 | 34,6 | 82,5 |
| 60 | 1 | 40 | 0,00686 | 0,00893 | 1,30 | 47,6 | 88,5 |
| 60 | 2 | 40 | 0,00566 | 0,00526 | 0,93 | 45,3 | 86,4 |

**Tỉ số post/pre trải 0,54 → 1,30 và ĐỔI DẤU** chỉ vì đổi `deriv` từ 1 phút sang
4 phút. `G` tuyệt đối trải **0,0037 → 0,0081 (2,2×)** vì cùng lý do.

> 🔴 **Kết luận: `G` KHÔNG ĐƯỢC NHẬN DẠNG bằng phương pháp này.** 19.4 nói "ước
> lượng kém" là nói giảm. Nó không được nhận dạng.
>
> Nguyên nhân: `dT/dt` là một **trạng thái đã lọc thông thấp** (quán tính nhiệt),
> nên hệ số hồi quy và phần dư **tương quan với nhau** → ước lượng OLS bị lệch, và
> độ lệch phụ thuộc vào **hình dạng quỹ đạo `P` trong cửa sổ** — đúng thứ mà
> độ dài cửa sổ và bán kính sai phân điều khiển. Cửa sổ dài hơn **không** phải
> là cách sửa; nó chỉ đổi hệ số lệch.

**Trong khi `P*` thì vững**: 82,0 – 88,5 % ở cả 10 thiết lập, và khớp với công
suất thực tế đo được (86–87 %). Vì `P*` là **điểm cân bằng** (chỗ đường thẳng cắt
trục 0) nên nó miễn nhiễm với độ nghiêng bị lệch. Đây là lý do một đại lượng nhận
dạng được còn đại lượng kia thì không.

#### Vậy chuyện gì đã xảy ra lúc 09-29 19:00? **Hoàng hôn.**

Công suất trung bình mỗi giờ, hai zone, ngày 29/09:

| giờ HCM | T(6796) | P(2588) | T(6798) | P(1168) |
|---|---|---|---|---|
| 15 | 34,19 | 0,0 | 36,15 | 0,0 |
| 16 | 33,60 | 0,0 | 34,62 | 0,0 |
| 17 | 32,98 | 43,7 | 32,83 | 43,7 |
| 18 | 33,01 | 45,3 | 32,74 | 46,6 |
| **19** | 33,32 | **73,1** | 32,87 | **87,0** |
| 20 | 34,08 | 63,7 | 32,15 | 84,1 |
| 22 | 33,01 | 86,3 | 32,12 | 87,2 |
| 06 | 32,11 | 84,7 | 30,79 | 84,9 |
| **07** | 33,07 | **47,6** | 32,20 | **51,6** |

**Cả hai zone nhảy cùng giờ, và nhảy ngược lại khi bình minh** (06→07: 85%→48%).
Không có gì xảy ra lúc 19:00 ngoài việc mặt trời lặn. Đây là chu kỳ mất nhiệt
ngày/đêm bình thường — cùng thứ mà §14.2 và §18 đã nói, tôi chỉ là đọc nhầm
một cửa sổ 2 giờ trước hoàng hôn như một "bước nhảy vật lý".

Không có đổi tham số nào ở mốc đó: `brooder_plus_time_tuning.updated_at` =
2026-09-30 18:11 UTC; controller chuyển sang `plus_time` lúc 09-30 00:34 HCM.
Cả hai đều **sau**.

#### Hệ quả về ưu tiên — đây mới là điều quan trọng

Luật điều khiển **không dùng `G`**. Nó dùng
`rate = max_delta × min(1,(|e|−deadband)/(t_band−deadband)) × descent_scale`.
`G` chỉ xuất hiện trong `τ_min = e/(G·headroom)` ở §15 — đó là **một con số phụ
trợ để lên kế hoạch, không phải đầu vào điều khiển**.

Nên:

- **`P*` phải được ước lượng trực tuyến** — nó là phần **thay đổi theo thời gian**
  (mất nhiệt đổi 4,9× giữa ngày và đêm), và nó đã được nhận dạng vững. Đây là
  feedforward anchor mà §16 cần.
- **`G` không cần truy theo trực tuyến.** Nó là hằng số của dây carbon, và sai
  2,2× vẫn chấp nhận được cho một con số phụ trợ. Nếu muốn, đo **một lần offline**
  bằng cách **khớp mô hình bậc nhất** thay vì đường thẳng — mô hình hấp thụ động
  lực thay vì để nhiễm lệch bởi nó, đó là cách sửa đúng cho độ lệch ở trên.

**Đừng lãng phí công sức vào việc truy `G` mỗi tick.**
