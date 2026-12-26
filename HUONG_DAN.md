# Hướng Dẫn Sử Dụng — LAN Multi-Room Audio Sync v2

Hệ thống thu toàn bộ âm thanh đang phát trên Windows (YouTube, Spotify, trình duyệt, game...) qua **WASAPI Loopback** và phát đồng thời ra nhiều điện thoại / loa Bluetooth trong cùng mạng Wi-Fi, kèm căn chỉnh độ trễ, EQ 3 dải, giới hạn chống rè (Soft Limiter), cân âm lượng tự động và chế độ nén nhẹ **Stereo IMA-ADPCM 4-bit**.

---

## 1. Cách khởi động

### Cách A — Chạy ngầm dưới khay hệ thống Windows (khuyên dùng, không hiện cửa sổ đen)
- Nhấp đúp **`start_tray_hidden.vbs`** (hoặc **`start_tray.bat`**).
  - Biểu tượng loa sẽ xuất hiện dưới **System Tray** (góc dưới bên phải thanh taskbar Windows) và tự mở Dashboard `http://127.0.0.1:8000`.
  - **Chuột phải vào icon khay hệ thống** để:
    - **Mở Dashboard**
    - **Sao chép Link Kết Nối (LAN)** (dán nhanh gửi sang thiết bị khác)
    - **Bật/Tắt khởi động cùng Windows** (tự tạo/xóa shortcut trong thư mục Startup)
    - **Khởi động lại Server**
    - **Xem Log (`logs/tray.log`)** — tự xoay vòng giới hạn 1MB
    - **Thoát**
  - Server tự lưu và khôi phục cấu hình (`config.json`): chế độ truyền tải (`ADPCM`/`PCM`/`Mono`), bộ đệm chống giật, nguồn thu Loopback, micro đo và `Local Output Delay` (kể cả `volume` 0–200% và `muted`). Nếu thiết bị đã lưu không còn cắm, hệ thống tự fallback về mặc định mà không crash.

### Cách B — Chạy kèm cửa sổ console (dễ xem log trực tiếp)
- Nhấp đúp **`start.bat`** (tự kiểm tra Python 3.10–3.13, tạo `.venv`, cài thư viện trong `requirements.txt`, chạy `server.py` và mở Dashboard).

---

## 2. Kết nối điện thoại & cài như App (PWA)

1. Đảm bảo laptop và điện thoại dùng **cùng mạng Wi-Fi**.
2. Quét **mã QR** trên Dashboard để mở `http://<IP_LAN>:8000/client`.
3. *(Tùy chọn)* Thêm ra màn hình chính như ứng dụng:
   - **iPhone (Safari):** bấm nút **Chia sẻ (Share)** → **Thêm vào Màn hình chính**.
   - **Android (Chrome):** bấm menu **⋮** → **Cài đặt ứng dụng / Thêm vào màn hình chính**.
4. Nhập tên loa (ví dụ: `Loa Xanh`, `Koleer`, `Loa Đồng Hồ`) rồi bấm **`KẾT NỐI & BẬT LOA`**.
5. Bấm **`🌙 Chế độ màn hình đen (Tiết kiệm pin)`** khi đặt loa xa — màn hình chuyển đen tuyệt đối `#000000` giúp giữ kết nối không bị tắt nhạc (chạm đúp để mở lại).

> **Lưu ý:** Toàn bộ chức năng trên `/client` chạy thuần `Web Audio API` (`AudioBufferSourceNode`, `BiquadFilterNode`, `DynamicsCompressorNode`, giải mã IMA-ADPCM bằng JS) — **không dùng `AudioWorklet`**, tương thích tốt qua HTTP thường trên cả iOS Safari & Android Chrome.

---

## 3. Mở port `8000` trên Windows Firewall (nếu điện thoại không vào được)

- **PowerShell (quyền Administrator):**
  ```powershell
  New-NetFirewallRule -DisplayName "LAN Audio Sync 8000" -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow
  ```
- **CMD (quyền Administrator):**
  ```cmd
  netsh advfirewall firewall add rule name="LAN Audio Sync 8000" dir=in action=allow protocol=TCP localport=8000
  ```
- Đảm bảo Wi-Fi trên Windows đặt là **Private network**, và bấm **Quét lại IP** trên Dashboard nếu vừa đổi mạng.

---

## 4. Cân loa chuẩn (Độ trễ + Âm lượng + EQ)

### A. Cân độ trễ (3 bước với Click Test)
1. Bấm **`Đưa Delay về 0ms`** trên Dashboard rồi bật **`Click Test (1Hz)`**.
2. Nghe xem loa nào phát tiếng "tích" **chậm nhất** → giữ nguyên loa đó ở **`0ms`**.
3. Tăng **Delay Offset** (`-5` / `+5` ms) cho các loa còn lại đến khi tiếng "tích" chập hoàn toàn thành **1 tiếng duy nhất**.

### B. Cân âm lượng tự động (Auto Leveling)
1. Đặt laptop ở vị trí nghe chính, giữ phòng yên tĩnh.
2. Chọn **micro vật lý** (hệ thống tự ưu tiên `Microphone Array`, tránh chọn nhầm `CABLE Output`) ở mục **Cân âm lượng tự động** rồi bấm **`Cân âm lượng tự động`**.
3. Nếu tín hiệu Micro thấp bất thường (`< -75 dBFS`), Dashboard sẽ hiện **cảnh báo đỏ** nhắc kiểm tra phím Mute Micro hoặc quyền Windows Privacy trước khi phát Pink Noise.
4. Hệ thống đo độ ồn nền (`0.8s`), sau đó phát **Pink Noise lần lượt từng loa (`2.5s/loa`)** — **bao gồm cả loa máy tính (`Local Output`) nếu đang bật** — rồi tự tính Volume (`0%–200%`, có **Soft Limiter / soft-clipper**) đưa tất cả loa về cùng độ lớn thực tế.

### C. Chỉnh EQ 3 dải, Thử loa & Chỉnh đều âm lượng tổng
- Mỗi loa có 3 thanh trượt **Bass (120Hz)**, **Mid (1kHz)**, **Treble (6.5kHz)** biên độ `-12..+12 dB` kèm **4 preset nhanh** (`Phẳng`, `Bass+`, `Giọng hát`, `Sáng rõ`), đồng bộ 2 chiều và tự lưu vào `localStorage`.
- Bấm nút **`🔔 Thử`** cạnh tên loa để phát chuông định vị riêng trên chiếc loa đó (kể cả khi đang Mute).
- Dùng nút **`-10% Tất cả` / `+10% Tất cả`** để tăng giảm âm lượng cả dàn loa mà vẫn giữ nguyên tỷ lệ đã cân.

---

## 5. Chọn chế độ băng thông mạng & Local Output Delay

- **3 chế độ truyền tải:**
  - **Stereo PCM (`~1536 kbps`):** Chất lượng gốc cao nhất cho 1–3 loa khi Wi-Fi mạnh.
  - **Stereo ADPCM 4-bit (`~387 kbps`):** Giảm **~75% băng thông** nhưng vẫn giữ nguyên **Stereo**, khuyên dùng khi phát **5–10 loa** cùng lúc.
  - **Mono PCM (`~768 kbps`):** Giảm 50% băng thông dạng PCM không nén.
- **Bộ đệm chống giật chung:** `80ms (Thấp)` / `100ms (Chuẩn)` / `140ms (Ổn định)`.
- **DTX (Discontinuous Transmission):** Khi máy tính im lặng hơn `1.5s`, server tự tạm nghỉ truyền gói PCM rỗng và phát lại tức thì khi có âm thanh.
- **Phát kèm loa máy tính (`Local Output Delay`):** Chỉ bật khi nguồn thu là thiết bị âm thanh ảo (ví dụ **VB-Cable** đặt làm Default Playback của Windows). Hỗ trợ **Volume `0%–200%` (kèm soft-clipper)**, nút **Mute riêng**, và tự tham gia vòng đo **Auto Leveling**. Hệ thống có khóa an toàn tự động chặn nếu bạn chọn phát ra trùng thiết bị đang thu Loopback để tránh hú/vòng lặp tiếng.
- **Mở Dashboard ngay trên điện thoại:** Giao diện `/` đã tối ưu responsive (`<= 640px`), thanh trượt và nút bấm lớn dễ kéo bằng ngón tay mà không tràn ngang.
