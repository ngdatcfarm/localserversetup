# Đào sâu: hệ hiện tại có đạt ±0,5 °C quanh setpoint không?

06/12/2026. Bổ trợ `brooder_restructure_proposal.md`. Câu hỏi của operator:
*với các cảm biến đang có, hệ đủ sức "hiểu" và PID mượt ±0,5 °C không —
trên tiên đề hôm đó hệ đủ công suất?* Vì T_môi trường biến thiên theo thời
gian và làm **hệ số mất nhiệt cũng đổi theo**.

## 1. Các con số đo được từ dữ liệu thật (10–11/2026, 2 zone)

### Cây nhiệt RẤT CHẬM — đây là tin tốt
- Auto-correlation của (T_zone − T_out) giảm còn 0,5 sau **~5,3 giờ**
  (z49: 0,99/0,97/0,95/0,89/0,77/0,51 tại lag 5′→320′; z50 gần giống).
  → Hằng số thời gian nhiệt τ ≈ **2–5 giờ**. Quán tính lớn nghĩa là nhiễu
  nhanh bị chính chuồng lọc bớt; PID chỉ phải chống thành phần chậm.
- Hệ quả quan trọng: dao động 0%↔100% liên tục đang thấy **không phải do
  cây nhiệt** — một hệ τ≈3 giờ về bản chất là bộ tích phân mượt. Rung là
  **tự gây** (bug min_step promotion F2: mỗi bước lệnh bị nới ≥12% trong
  khi chỉ cần 0,1–1%/phút).

### T_out (esp32-6517) đủ sạch và đủ nhanh làm feedforward
- Nhịp công bố **~60 s**; nhiễu thô ban đêm: |Δ 2 mẫu liên tiếp| TB 0,066 °C,
  p99 0,283 °C → lọc trung bình 5′ còn <0,03 °C. Đứt quang so với band 0,5 °C.
- Tốc biến thiên: TB 0,6 °C/giờ; p95 1,9 °C/giờ; **mây/rain jump ≥1,5 °C
  trong 30′: ~4 lần/ngày**. Với τ chuồng ≈3 h, một cú nhảy 1,5 °C của trời
  chỉ kịp kéo zone ~0,24 °C trong 30 phút đầu — **nằm trong band**, và FF
  đọc T_out tức thời triệt được phần lớn.

### Nhiễu mặt trời mới là thứ phá band, không phải trời lạnh
- 9–14h VN, heater đã cắt 0%: zone **tăng tốc TB +0,4…+0,6 °C/h, p95
  +7,6…+8,5 °C/h** (nắng qua tường/tôn). Đây là disturbance dương lớn gấp
  nhiều lần mọi hiệu chỉnh PID và **không có actuator âm** để chống.
- Kết luận phân loại (tầng T3 trong proposal): ban ngày nóng vượt SP là
  **trạng thái môi trường một chiều** — spec ±0,5 °C chỉ áp dụng được cho
  "chế độ sưởi" (P>0), còn chế độ nắng phải định nghĩa khác:
  `zone ≥ SP → mặc nhiên đạt, cấm mọi alert/error`.

### Công suất giữ nhiệt đêm và trần
- 1–3h VN với P≥85%: z49 giữ ΔT (zone−trời) TB **6,0 °C** (max 9,1),
  z50 **5,6 °C** (max 8,9) → ngày đủ đàn, trần công suất thực ≈ +6…9 °C
  trên T_out lúc đêm khuya. Đúng tiên đề "hôm đó đủ sức" thì band achievable.

### Hệ số mất nhiệt đổi theo hôm — CÓ, nhưng chưa đo được trung thực
- Các attempt fit k_loss cho τ lệch nhau **10 lần** (21′ ↔ 240′) tùy cửa sổ.
  Ba lý do, đều là lỗi hệ thống chứ không phải cây nhiệt:
  1. **Nội sinh closed-loop**: P do chính PID chọn tương quan ngược với
     ΔT → hồi quy không tách được G khỏi k (dữ liệu 10/2026 100% là đóng vòng).
  2. **"Thực nghiệm miễn phí" (12 đêm 11/2026 heater tắt hẳn) bị bẩn**:
     zone vẫn ấm lên dù P=0 (tồn nhiệt + nắng sót + gà tự sinh nhiệt) →
     k âm, R²<0,3.
  3. **Chưa từng ghi cái cần ghi**: `pid_input_c` trên toàn bộ
     224.000 dòng power_history = **0 dòng có giá trị**; log 4 s chỉ chứa
     cmd_ack power=0. Không có chuỗi (lệnh thật, nhiệt thật, thời gian thật)
     → không có động học.
- **Phát hiện này đổi thứ tự ưu tiên**: muốn "kinh nghiệm từ dữ liệu" thì
  trước tiên dữ liệu phải *có thể* tạo ra kinh nghiệm. Cần 1 lần thử nghiệm
  mở (open-loop) có chủ đích — xem §3.

## 2. Phép tính khả thi điều khiển (chế độ sưởi, đêm/sáng sớm/tối)

Model thô với τ≈3 h, gain tĩnh b≈6–9 %/°C chênh (fit 2 tháng):

| Hạng mục | Số | So với band ±0,5 °C |
|---|---|---|
| Resolution actuator | 1% ≈ 0,003 °C/phút·% → trôi 0,19 °C/h mỗi 1% lệnh | ✅ 1% bước đủ mịn |
| dP/dt cần để bám trời | b·(dT_out/dt) ≈ 9·0,6 ≈ **5,4 %/giờ** TB; 17 %/h lúc p95 | ✅ trivial với lệnh mỗi 4 s |
| Mây jump 1,5 °C/30′ | zone kịp trôi ~0,24 °C nếu không làm gì; FF triệt ~còn 0,05–0,1 | ✅ trong band |
| Sai số FF do k đổi theo hôm (±30–60%) | residual ~0,5–1 °C/h trôi dần | ⚠️ **PI sửa được trong 30–60′** vì cây chậm; nhưng chỉ khi PI có anti-windup + reset đúng |
| Nhiễu sensor (SHT40 ×2 + LPF α=0.3) | <0,05 °C | ✅ |
| Dead time lệnh→nhiệt đo được | phút (so với τ 3 h) | ✅ PID cổ điển dễ tune |

**Kết luận có điều kiện:**

1. **CÓ — ±0,5 °C trong khung giờ sưởi (≈17h–08h sáng hôm sau) là đạt được
   với đúng bộ cảm biến hiện có** (6517 + SHT40 đôi trong zone), *sau khi*:
   - sửa F2 (hết tự rung 0↔100);
   - bật FF = b_zone·(SP−T_out) với b per-zone, refit hằng tuần từ dữ liệu
     (ống sẵn: ambient_feedforward, chỉ chờ số);
   - phân loại ban ngày: P=0 & zone>SP ⇒ trạng thái "nóng môi trường",
     đưa PID về nghỉ, **đừng đòi band hai chiều một chiều**;
   - spec ±0,5 đo theo *trung bình trượt 30′*, không theo mẫu tức thời —
     với τ 3 h, từng mẫu 5′ nhảy ±0,3 là chuyện bình thường và vô hại.
2. **KHÔNG — ban nắng (9–14h) không hệ PID nào đạt ±0,5 hai chiều** khi
   disturbance nắng tới +8,5 °C/h mà actuator chỉ có một chiều. Cái đạt
   được ở khung này là: cắt heater 0% + không windup + không alert + (nice
   to have) dự nắng để giảm P_ff sớm trước 9h — và máy đã có proxy miễn phí:
   **lux của dimmer esp32-7999 ngay trong chuồng** (tương quan nắng lọt
   chuồng đã ghi nhận mùa 10/2026: 100% dimmer mà vẫn 5–8 lux vs 60–130 lux
   ban ngày).
3. **Câu "hệ số mất nhiệt đổi theo hôm"**: đúng và dữ liệu xác nhận (biến
   thiên giữa các đêm rất lớn), nhưng phần lớn biên độ quan sát được hiện
   là *bóng ma nội sinh* — chưa có phép đo mở vòng nên chưa tách được "trời
   hôm đó nhiều gió" khỏi "PID đang phản ứng". Đây chính là việc phải làm.

## 3. Việc cần làm để có câu trả lời thật (không phải thêm cảm biến)

1. **F9′ — Log trung thực (điều kiện tiên quyết)**: mỗi lệnh power thật ghi
   (created_at, heater, P_lệnh, P_ack, pid_input, T_out, mode). Bỏ spam
   cmd_ack power=0 (215k dòng vô dụng). Không có cái này, mọi model đều mù.
2. **Một weekend thử nghiệm mở vòng** (đàn trống hoặc trước khi thả gà):
   - Đêm: đặt standby cố định 40% suốt 6 h → cooling curve sạch → k đêm đó;
     lặp 2–3 đêm khác thời tiết → phân bố k theo gió/nắng hôm trước.
   - Sáng: step 40%→90% lúc 5h, ghi response → G, τ, dead time thật.
   - 3–4 thí nghiệm thế này (giá trị bằng 1 đàn úm mất kiểm soát, làm lúc
     chuồng trống) cho mô hình cây nhiệt *chính xác* mà data đóng vòng
     2 tháng không bao giờ cho ra.
3. **Fit định kỳ + tự refit**: job hằng tuần khớp (a, b) per-zone từ
   ambient_log, chỉ đổi khi R², n đạt; lưu `brooder_zone_model` — vòng lặp
   "học" đóng lại ở đây, T1 của proposal.
4. **Nâng cấp cảm biến — xếp hạng theo giá trị thực**:
   - Đủ cho ±0,5 °C đêm: **cái hiện có là đủ** (6517 60′-nhịp + SHT40 đôi).
   - Đáng thêm nhất: **anemometer + rain (giá gió)** — vì phương sai k giữa
     các đêm chính là gió, hiện hệ mù hoàn toàn (bảng `weather_readings`
     có schema wind/rain nhưng **0 dòng từ trước tới nay**). Một ESP gió
     200k sẽ biến FF từ "bù nhiệt" thành "bù mất nhiệt thực".
   - Lux 7999 (đã có, miễn phí): proxy nắng để pre-empt giảm P trước 9h.
   - Không cần: thêm nhiệt độ trong zone (2 probe đã đủ + redundant check
     F3), thêm EV sensor ngoài (1 con/1 mái là đủ cho 2 zone cách nhau <15 m).

## 3b. Phản biện operator (06/12) + số đào sâu khung buổi tối

Operator phản bác: chính anh phải **tự dò P\\* = 84% bằng cảm tính**, hệ không
tự làm được; quán tính lớn, bù/giảm không đủ nhạy → vọt trên rồi tụt dưới SP
1–2 °C trong khi mục tiêu ±0,25 °C; và nhiều lúc **không chạm trần sưởi, không
phải nắng nóng** (soi các tối đã tắt mặt trời). Số liệu xác nhận tất cả:

- **Tối 18–24h**: z49 P≤5% chiếm **71%** + P≥95% 16% ; z50 75% + 17% →
  controller nằm ray hai đầu **88–92% thời gian**; P vùng giữa 40–90%
  (nơi 84% sống) chỉ **6–10%**. Biên err p5–p95 **7,4–8,4 °C** (trừ mẫu
  30′ sau đổi SP); **28/30 và 30/30 tối** có biên độ ≥1 °C.
- Cơ chế không phải "phản ứng chậm" — cây τ≈3 h là quá trình tích phân có
  trễ năng lượng: cắt 0% lúc 19h nhiệt vẫn rơi tới nửa đêm, đạp 100% nhiệt
  còn leo thêm giờ sau. Tăng Kp chỉ đổi dấu sớm hơn với biên to hơn. Cái sai
  là **không giữ đúng điểm làm việc giữa** — và hệ bị **cẤU TRÚC cấm giữ giữa**:
  anchor ratchet về 0 kẹp target ±25 (ghi nhận 06/10), `amb_gain=0.0` (FF tắt),
  F2 min_step ≥12%/nhịp. Ba tầng này cộng lại = bang-bang máy móc.
- **P\\* 84% của anh = hồi quy có thật**: z50 P\\*≈34,8+6,1·ΔT, tối ΔT≈7–8 °C
  → 78–84%; z49 → 89–98%. Máy không tự học ra được vì `pid_input_c`
  = 0/224k dòng — chưa từng ghi "lệnh nào giữ nhiệt ở bao nhiêu".
- **±0,25 °C** (nới từ ±0,5): đạt được khung đêm ổn định sau các sửa trên
  (nhiễu <0,05; 1% lệnh ≈ trôi 0,19 °C/h) nhưng biên mỏng hơn một bậc ⇒
  (i) thí nghiệm **open-loop thành bắt buộc** — FF sai ±30% out-band trước
  khi PI kịp sửa; (ii) **cảm biến gió nâng ưu tiên** — phương sai k giữa các
  đêm là phần tử to nhất còn lại; (iii) spec phải trừ coast-down 19–21h
  (một chiều) và các khoảnh khắc đổi SP tay.

## 4. Trả lời thẳng câu hỏi

> "Hệ thống có đủ sức hiểu và PID mượt ±0,5 °C quanh setpoint không?"

**Hiểu: chưa — nhưng không phải vì thiếu cảm biến, mà vì thiếu dữ liệu
mở vòng và log trung thực.** Bộ cảm biến hiện tại (T_out 60 s + SHT40 đôi
+ lux chuồng) về mặt lý thuyết điều khiển là **đủ** để giữ ±0,5 °C trong
khung giờ sưởi trên cây nhiệt τ≈3 h này; rào cản thực nằm ở 4 việc phần
mềm: F2 (controller tự gây rung), FF đang tắt (amb_gain=0), PID đang "sửa"
cả nắng (windup ngược), và log không ghi đủ để học (pid_input trống rỗng).
**±0,5 °C hai chiều ban nắng thì không bao giờ** — và đó không phải lỗi:
đó là định nghĩa lại spec theo thời gian trong ngày mà chính bạn đã nêu
("trời nóng vượt SP không phải lỗi") — proposal T3 gọi là phân loại
env_hot / capacity_gap / control_error.
