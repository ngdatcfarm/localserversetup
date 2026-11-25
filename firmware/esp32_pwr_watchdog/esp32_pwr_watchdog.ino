/**
 * =========================================================
 * CFarm Power Watchdog — Transmitter (LAN/UDP, standalone)
 * Version: 1.0.3
 *
 * Giám sát mất điện 4 đường 24V qua opto cách ly, báo UDP về
 * receiver độc lập trong LAN. KHÔNG thuộc MQTT/local server
 * điều khiển — đăng ký inventory type 'pwr_watchdog'
 * (migration 111/112, device esp32-8962 trong DB).
 *
 * ── PHẦN CỨNG ──────────────────────────────────────────────
 *   ESP32 38P + W5500 Ethernet (SPI):
 *     SCLK=18  MISO=19  MOSI=23  CS=5  INT=4  RST=27
 *   4 kênh opto 3.6-30VDC (ngõ vào chịu 24V trực tiếp):
 *     OUT1..4 → GPIO 32, 33, 25, 26
 *     Có điện 24V  → opto dẫn → GPIO LOW
 *     Mất điện     → opto ngắt → pull-up nội kéo GPIO HIGH
 *   ⚠ Phía OUTPUT opto phải cấp VCC 3.3V (hoặc open-collector
 *     thật). Pull-up lên 5V sẽ đập mức HIGH=5V vào GPIO (max 3.6V).
 *   Nguồn: backup 1-2h khi mất điện → gói LOST vẫn gửi được.
 *
 * ── WIRE PROTOCOL (UDP 8123 → 192.168.1.188) ───────────────
 *   Sự kiện:  PWRWATCH2026;DEV=esp32-8962;CH=1;STATE=LOST;SEQ=12
 *   Heartbeat (10s): PWRWATCH2026;DEV=esp32-8962;HB;OK=15;SEQ=14
 *     OK = bitmask 4 kênh (bit i = kênh i+1 đang OK; 15 = cả 4).
 *   SEQ tăng đơn điệu mỗi boot; bản sao lặp của gói LOST dùng CHUNG
 *   một SEQ — receiver dedup theo (DEV, SEQ), không phải bản sao
 *   nào cũng là sự kiện mới.
 *
 * ── HỢP ĐỒNG VỚI RECEIVER ──────────────────────────────────
 *   1. Im lặng > 30s (3 chu kỳ HB) → báo động "monitor DEAD /
 *      đứt cáp / switch chết". Đây là lớp bảo vệ CHÍNH khi
 *      monitor chết hẳn (hết pin backup) hoặc switch mất điện.
 *   2. Còi phải LATCH đến khi người bấm tắt — không tự clear
 *      khi gói OK kế tiếp tới (mất điện chập chờn).
 *   3. Phân biệt "kênh X LOST" vs "monitor DEAD".
 *   4. SEQ reset về 0 = monitor vừa reboot, không phải lỗi.
 *
 * ── GIA CỐ ĐỘ TIN CẬY ──────────────────────────────────────
 *   - LOST gửi 3 lần cách 200ms (UDP fire-and-forget, rơi 1 gói
 *     không được để cảnh báo trễ 10s). OK gửi 1 lần.
 *   - v1.0.1: hàng đợi lặp LOST là RING BUFFER 8 slot — 4 kênh
 *     mất điện cùng lúc (1 nguồn nuôi chung) không đè nhau nữa
 *     (bug v1.0.0: 2 slot dùng chung, kênh sau đè kênh trước).
 *   - Kiểm tra return của endPacket() + log mọi lần gửi fail.
 *   - Link up trở lại (kể cả lần đầu) → gửi lại full trạng thái
 *     4 kênh ngay, không chờ heartbeat.
 *   - Debounce 50ms: nhiễu đổi trạng thái reset timer, chỉ chốt
 *     khi ổn định đủ 50ms.
 *   - WDT phần cứng 30s (core 3.x: esp_task_wdt_reconfigure).
 *
 * ── KHỞI TẠO MẠNG THEO CHUẨN CORE 3.x (v1.0.1) ─────────────
 *   - Dang ky Network.onEvent TRUOC ETH.begin; set hostname
 *     "pwr01" trong ARDUINO_EVENT_ETH_START (goi sau begin thi
 *     DHCP discover da bay di mat - bug v1.0.0).
 *   - v1.0.3: DHCP-first. KHONG con dat IP tinh truoc begin, khong
 *     con ep lai static o ETH_GOT_IP. Router cap IP nao thi dung
 *     IP ay; ten "pwr01" + MAC efuse in ra serial de tra tren
 *     router. IP tinh .189 chi con la FALLBACK trong loop: link UP
 *     10s ma khong co IP (day truc tiep PC) -> ap .189, toi da 2 lan.
 *   - In MAC + IP that moi moc ETH_START/CONNECTED/GOT_IP.
 *   - KHONG doi MAC phan cung: ioctl ETH_CMD_S_MAC_ADDR lech netif
 *     -> W5500 loc bo chieu nhan (fix 22/11, xem comment canh
 *     ham printCurrentNetInfo).
 *
 * ── LƯU Ý API CORE 3.x (đã compile kiểm trên 3.3.8) ────────
 *   ETH.begin cho W5500 BẮT BUỘC tham số spi_host + chân SPI
 *   tường minh. Không gọi SPI.begin() ở đây — global SPI là
 *   VSPI/SPI3, khác bus ETH dùng; driver tự init bus.
 * =========================================================
 */

#include <SPI.h>
#include <ETH.h>
#include <WiFiUdp.h>
#include <esp_task_wdt.h>

// ==================== CẤU HÌNH ====================

// Token để receiver xác thực gói tin (chống nhận nhầm, KHÔNG phải bảo mật)
const char* TOKEN = "PWRWATCH2026";

// Danh tính thiết bị — khớp device_code trong DB (esp32-8962, Watchdog-elec).
// Mother generator trên server thay DEVICE_CODE cho từng child khi sinh firmware.
const char* DEVICE_CODE      = "esp32-8962";
const char* DEVICE_TYPE      = "pwr_watchdog";
const char* FIRMWARE_VERSION = "1.0.3";

// IP tĩnh mong muốn cho ESP32 phát
IPAddress DEVICE_IP(192, 168, 1, 189);
IPAddress GATEWAY(192, 168, 1, 1);
IPAddress SUBNET(255, 255, 255, 0);
IPAddress DNS_SERVER(192, 168, 1, 1);

// IP receiver cảnh báo tại nhà
IPAddress RECEIVER_IP(192, 168, 1, 188);

// Cổng UDP
const uint16_t UDP_PORT = 8123;

// Chan noi W5500 - ESP32 38P
#define ETH_PHY_ADDR   1
#define ETH_CS_PIN     5
#define ETH_INT_PIN    4
#define ETH_RST_PIN    27
#define ETH_SCK_PIN    18
#define ETH_MISO_PIN   19
#define ETH_MOSI_PIN   23

// Chân input 4 kênh từ mạch cách ly quang
const uint8_t INPUT_PINS[4] = {32, 33, 25, 26};

// Cấu hình logic quang
const bool GPIO_LOW_WHEN_24V_PRESENT = true;
const bool VOLTAGE_PRESENT_MEANS_OK  = true;

// Chống rung, heartbeat, watchdog
const uint32_t DEBOUNCE_MS   = 50;
const uint32_t HEARTBEAT_MS  = 10000;
const uint32_t WDT_TIMEOUT_S = 30;

// Gói LOST gửi tổng cộng 3 lần, cách nhau 200ms (bản sao dùng chung SEQ)
const uint8_t  LOST_REPEATS       = 3;
const uint32_t LOST_REPEAT_GAP_MS = 200;

// Ring buffer lặp LOST: 8 slot — đủ cho 4 kênh × 2 bản sao lặp,
// không kênh nào đè kênh khác (fix bug v1.0.0).
const uint8_t REPEAT_QUEUE_SIZE = 8;

// Link UP mà chưa có IP quá ngưỡng này → ép lại static (xem loop)
const uint32_t STATIC_FORCE_AFTER_MS = 10000;

// ==================== BIẾN HỆ THỐNG ====================

WiFiUDP udp;

struct ChannelState {
  bool rawLast = false;
  bool stableOK = false;
  unsigned long lastChange = 0;
};

ChannelState channels[4];
uint32_t seq = 0;
unsigned long lastHeartbeat = 0;
bool wasLinkUp = false;
uint8_t staticIpRetries = 0;

// ÉP static trong loop: core 3.3.8 BỎ QUA ETH.config() gọi trước
// ETH.begin() (chứng minh 21/11: direct-PC, không DHCP, vĩnh viễn
// không có ETH_GOT_IP → fallback trong handler không bao giờ chạy).
// Link vật lý UP mà IP vẫn 0.0.0.0 quá STATIC_FORCE_AFTER_MS →
// gọi lại ETH.config, tối đa 2 lần.
unsigned long linkNoIpSince = 0;

struct PendingSend {
  unsigned long due = 0;
  char payload[160];
  bool active = false;
};

PendingSend repeatQueue[REPEAT_QUEUE_SIZE];

// ==================== TIỆN ÍCH LOG MẠNG ====================

void printMac(const char* prefix, const uint8_t mac[6]) {
  Serial.printf("%s %02X:%02X:%02X:%02X:%02X:%02X\n",
                prefix, mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}

// v1.0.3: XÓA cơ chế đổi MAC. Lý do giữ comment nguyên văn —
// CẤM ioctl đổi MAC (chứng minh 22/11, direct-PC): esp_eth_ioctl
// ETH_CMD_S_MAC_ADDR đổi SAR + destination-filter của W5500 sang
// DE:AD:… NHƯNG netif/lwIP vẫn gửi ARP với hwaddr efuse 3A:3E:…
// → PC học 3A:3E, trả lời unicast vào 3A:3E → W5500 lọc bỏ →
// hai chiều ARP chết, "UDP SEND FAILED" vĩnh viễn. Muốn MAC đẹp
// thì phải đổi ĐỒNG BỘ cả netif (API an toàn: set trước khi
// interface up, chưa có ở wrapper 3.3.8). Cho tới lúc đó: dùng
// MAC efuse in ra ở log ETH_START/CONNECTED để đặt DHCP
// reservation theo MAC thật — fallback đã ghi trong changelog 115.
void printCurrentNetInfo(const char* reason) {
  uint8_t activeMac[6] = {0};
  ETH.macAddress(activeMac);
  Serial.printf("--- [%s] ---\n", reason);
  printMac("MAC (efuse)  :", activeMac);
  Serial.printf("Link UP      : %s\n", ETH.linkUp() ? "YES" : "NO");
  Serial.printf("Local IP     : %s\n", ETH.localIP().toString().c_str());
  Serial.printf("Gateway      : %s\n", ETH.gatewayIP().toString().c_str());
  Serial.printf("Subnet       : %s\n", ETH.subnetMask().toString().c_str());
}

// ==================== EVENT MẠNG (core 3.x) ====================

// Core 3.x: Network.onEvent() đòi callback void(*)(arduino_event_t*)
// (Arduino_OnEvent_t). Ký trước *theo id* → không match overload →
// "exit status 2" ở bước biên dịch.
void onEthEvent(arduino_event_t* event) {
  switch (event->event_id) {
    case ARDUINO_EVENT_ETH_START:
      // Hostname phải set TRƯỚC begin — xuất hiện trong DHCP client
      // list của router dưới tên "pwr01" (đọc từ serial, in ở ETH_START).
      ETH.setHostname("pwr01");
      printCurrentNetInfo("ETH_START");
      break;

    case ARDUINO_EVENT_ETH_CONNECTED:
      printCurrentNetInfo("ETH_CONNECTED");
      break;

    case ARDUINO_EVENT_ETH_GOT_IP:
      // v1.0.3: DHCP-first — IP nào router cấp cũng OK, không ép lại.
      // In IP ra serial: đó là địa chỉ thật của máy, không cần dò.
      printCurrentNetInfo("ETH_GOT_IP");
      break;

    case ARDUINO_EVENT_ETH_DISCONNECTED:
      Serial.println("[ETH_DISCONNECTED] Mat ket noi Ethernet");
      break;

    case ARDUINO_EVENT_ETH_STOP:
      Serial.println("[ETH_STOP] Ethernet driver stopped");
      break;

    default:
      break;
  }
}

// ==================== HÀM XỬ LÝ ====================

bool ethReady() {
  return ETH.linkUp() && ETH.localIP() != IPAddress(0, 0, 0, 0);
}

bool readVoltagePresent(uint8_t i) {
  bool isLow = (digitalRead(INPUT_PINS[i]) == LOW);
  return GPIO_LOW_WHEN_24V_PRESENT ? isLow : !isLow;
}

bool readChannelOK(uint8_t i) {
  bool voltagePresent = readVoltagePresent(i);
  return VOLTAGE_PRESENT_MEANS_OK ? voltagePresent : !voltagePresent;
}

// Gửi 1 gói UDP. LUÔN kiểm tra return + log khi fail — lỗi im lặng
// là lớp lỗi đã cháy repo này (checklist A3). Không reconnect khi
// fail: ETH là dây cứng, reconnect không giải quyết gì ngoài churn.
bool sendPacket(const char* payload) {
  if (!ethReady()) {
    Serial.printf("UDP DROP (link down): %s\n", payload);
    return false;
  }

  udp.beginPacket(RECEIVER_IP, UDP_PORT);
  udp.print(payload);
  int ok = udp.endPacket();
  if (!ok) {
    Serial.printf("UDP SEND FAILED (%u bytes): %s\n",
                  (unsigned)strlen(payload), payload);
    return false;
  }

  Serial.println(payload);
  return true;
}

// Lên lịch các bản sao LOST (cùng payload, cùng SEQ) vào ring buffer.
// Kênh sau KHÔNG đè kênh trước; chỉ đè slot cũ nhất khi_FULL_ (hiếm,
// có log cảnh báo).
void scheduleLostRepeats(const char* payload) {
  unsigned long now = millis();
  for (uint8_t r = 1; r < LOST_REPEATS; r++) {
    int slot = -1;
    for (uint8_t s = 0; s < REPEAT_QUEUE_SIZE; s++) {
      if (!repeatQueue[s].active) { slot = s; break; }
    }
    if (slot == -1) {
      slot = 0;  // full: hy sinh slot lâu nhất, thà mất 1 bản sao
                 // còn hơn mất cảnh báo của kênh mới
      Serial.println("WARN: repeatQueue full, ghi de slot 0");
    }

    repeatQueue[slot].due = now + LOST_REPEAT_GAP_MS * r;
    strncpy(repeatQueue[slot].payload, payload, sizeof(repeatQueue[slot].payload) - 1);
    repeatQueue[slot].payload[sizeof(repeatQueue[slot].payload) - 1] = '\0';
    repeatQueue[slot].active = true;
  }
}

void fireDueRepeats(unsigned long now) {
  for (uint8_t s = 0; s < REPEAT_QUEUE_SIZE; s++) {
    if (repeatQueue[s].active && (long)(now - repeatQueue[s].due) >= 0) {
      repeatQueue[s].active = false;
      sendPacket(repeatQueue[s].payload);
    }
  }
}

// Sự kiện đổi trạng thái 1 kênh. LOST gửi ngay + lặp 2 lần nữa;
// OK gửi 1 lần. SEQ chỉ tăng MỘT lần cho mỗi sự kiện.
void sendEvent(uint8_t idx, bool ok) {
  char buf[160];
  seq++;

  snprintf(buf, sizeof(buf), "%s;DEV=%s;CH=%u;STATE=%s;SEQ=%lu",
           TOKEN, DEVICE_CODE, idx + 1,
           ok ? "OK" : "LOST", (unsigned long)seq);

  sendPacket(buf);
  if (!ok) scheduleLostRepeats(buf);
}

void sendHeartbeat() {
  uint8_t okMask = 0;
  for (uint8_t i = 0; i < 4; i++) {
    if (channels[i].stableOK) okMask |= (1 << i);
  }

  char buf[160];
  seq++;
  snprintf(buf, sizeof(buf), "%s;DEV=%s;HB;OK=%u;SEQ=%lu",
           TOKEN, DEVICE_CODE, okMask, (unsigned long)seq);
  sendPacket(buf);
}

// Gửi lại full trạng thái — gọi ở MỌI cạnh lên của link (boot + recovery).
// Receiver xử lý từng gói CH= rời rạc qua applyChannel — 4 gói là bình thường.
void sendAllStates() {
  for (uint8_t i = 0; i < 4; i++) {
    sendEvent(i, channels[i].stableOK);
  }
}

void updateInputs() {
  unsigned long now = millis();

  for (uint8_t i = 0; i < 4; i++) {
    bool ok = readChannelOK(i);

    if (ok != channels[i].rawLast) {
      channels[i].rawLast = ok;
      channels[i].lastChange = now;
    }

    if ((now - channels[i].lastChange >= DEBOUNCE_MS) &&
        (ok != channels[i].stableOK)) {
      channels[i].stableOK = ok;
      sendEvent(i, ok);
    }
  }
}

// ==================== SETUP ====================

void setup() {
  Serial.begin(115200);
  delay(200);

  Serial.printf("\n=================================\n");
  Serial.printf("CFarm Power Watchdog TX v%s: %s\n",
                FIRMWARE_VERSION, DEVICE_CODE);
  // MAC that in o su kien ETH_START (khong dat MAC tinh duoc nua)
  Serial.printf("IP: DHCP (fallback %s) -> %s:%u\n",
                DEVICE_IP.toString().c_str(),
                RECEIVER_IP.toString().c_str(), UDP_PORT);
  Serial.printf("=================================\n");

  for (uint8_t i = 0; i < 4; i++) {
    pinMode(INPUT_PINS[i], INPUT_PULLUP);
  }
  delay(20);

  for (uint8_t i = 0; i < 4; i++) {
    bool ok = readChannelOK(i);
    channels[i].rawLast = ok;
    channels[i].stableOK = ok;
    channels[i].lastChange = millis();
    Serial.printf("CH%u initial state: %s\n", i + 1, ok ? "OK" : "LOST");
  }

  // WDT phần cứng 30s — core 3.x phải reconfigure, init bị bỏ qua âm thầm
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  esp_task_wdt_config_t wdt_config = {
    .timeout_ms     = WDT_TIMEOUT_S * 1000,
    .idle_core_mask = (1 << portNUM_PROCESSORS) - 1,
    .trigger_panic  = true
  };
  esp_task_wdt_reconfigure(&wdt_config);
#else
  esp_task_wdt_init(WDT_TIMEOUT_S, true);
#endif
  esp_task_wdt_add(NULL);
  Serial.printf("WDT: timeout set to %lus\n", (unsigned long)WDT_TIMEOUT_S);

  // Đăng ký event TRƯỚC khi khởi tạo ETH — ETH_START bắn từ trong
  // begin(), đăng ký sau là mất sự kiện (bug hostname v1.0.0).
  Network.onEvent(onEthEvent);

  // v1.0.3: KHONG dat IP tinh o day -> vao LAN la DHCP tu nhien.
  // IP tinh .189 chi con la FALLBACK trong loop, ap khi link UP ma
  // 10s khong co ai cap IP (day truc tiep PC, mang khong DHCP).
  // Core 3.x: spi_host BẮT BUỘC, chân SPI tường minh. Driver tự init bus.
  if (!ETH.begin(ETH_PHY_W5500, ETH_PHY_ADDR, ETH_CS_PIN, ETH_INT_PIN,
                 ETH_RST_PIN, SPI2_HOST, ETH_SCK_PIN, ETH_MISO_PIN, ETH_MOSI_PIN)) {
    Serial.println("ETH.begin FAILED — kiem tra day SPI / nguon W5500");
  }

  udp.begin(UDP_PORT);
  Serial.println("Dang cho ket noi Ethernet (DHCP)...");
}

// ==================== LOOP ====================

void loop() {
  esp_task_wdt_reset();

  unsigned long now = millis();

  updateInputs();
  fireDueRepeats(now);

  // FALLBACK static (xem giải thích ở khai báo linkNoIpSince): link
  // vật lý đã UP nhưng DHCP không bao giờ trả IP (day truc tiep PC /
  // mang khong DHCP) -> tu ap IP tinh .189.
  // Dùng ETH.linkUp() thuần, KHÔNG dùng ethReady() — ethReady đòi IP
  // nên sẽ deadlock chính tình huống này.
  if (ETH.linkUp() && ETH.localIP() == IPAddress(0, 0, 0, 0)) {
    if (linkNoIpSince == 0) {
      linkNoIpSince = now;
    } else if (now - linkNoIpSince >= STATIC_FORCE_AFTER_MS) {
      linkNoIpSince = 0;
      if (staticIpRetries < 2) {
        staticIpRetries++;
        Serial.printf("LINK UP KHONG IP sau %lus — ep static (lan %u)\n",
                      (unsigned long)(STATIC_FORCE_AFTER_MS / 1000), staticIpRetries);
        ETH.config(DEVICE_IP, GATEWAY, SUBNET, DNS_SERVER);
      } else {
        Serial.println("EP STATIC DA DU 2 LAN VAN 0.0.0.0 — kiem tra mang");
      }
    }
  } else {
    linkNoIpSince = 0;
  }

  // Cạnh lên của link (boot hoặc recovery) → full state ngay.
  // Cạnh xuống → log; receiver tự dead-man khi im lặng > 30s.
  bool up = ethReady();
  if (up && !wasLinkUp) {
    printCurrentNetInfo("LINK_UP_READY");
    Serial.println("Ethernet UP — gui full trang thai 4 kenh");
    sendAllStates();
    lastHeartbeat = now;
  } else if (!up && wasLinkUp) {
    Serial.println("Ethernet DOWN — mat link, cho noi lai");
  }
  wasLinkUp = up;

  if (up && (now - lastHeartbeat >= HEARTBEAT_MS)) {
    lastHeartbeat = now;
    sendHeartbeat();
  }

  delay(5);
}
