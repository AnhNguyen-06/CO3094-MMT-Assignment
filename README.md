# StreapRous - Stream-based Webapp Routing for Course CO3093/CO3094

Webapp Routing Framework with streaming-based socket HTTP server for HCMC University of Technology Course CO3093/CO3094.

Kiến trúc tầng transport (reliability, flow control, congestion control CUBIC, handshake): xem [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Cài đặt

Python 3 và thư viện `netifaces` (bắt buộc: mọi file `start_*.py` đều import `daemon` rồi `streaprous_socket`, và module này import `netifaces`):

```bash
pip install netifaces
```

Bộ kiểm thử và mô phỏng ở mục "Chạy kiểm thử" KHÔNG cần `netifaces`, không cần root.

Trên Ubuntu 24.04 không có lệnh `python` (chỉ `python3`), nên khi chạy trên Linux hãy thay `python` bằng `python3` trong các lệnh dưới đây (hoặc cài gói `python-is-python3`). Nếu `pip` không có sẵn, `netifaces` có thể cài bằng `sudo apt install python3-netifaces`.

## Run http server backend - must be sudo Linux due to the socket raw capture
Backend dùng raw socket nên cần root trên Linux. Tham số lấy từ `start_backend.py`:

```bash
sudo python start_backend.py --server-ip 192.168.56.x --server-port 9000 --interface enp0s8
```

- `--server-ip` mặc định `0.0.0.0`, `--server-port` mặc định `9000`.
- `--interface` mặc định `lo0` (macOS) hoặc `lo` (Linux); nếu để mặc định, `detect_interface()` tự dò card mạng theo IP.
- Còn hỗ trợ kiểu cũ dùng đối số vị trí: `sudo python start_backend.py 192.168.56.x 9000 [interface]`.
- Không dùng `127.0.0.1`/`localhost`: `run_backend` (`daemon/backend.py`) từ chối địa chỉ loopback bằng `ValueError`. Dùng IP của một card mạng thật hoặc cặp veth (xem mục Linux bên dưới).
- Trên máy không phải localhost, `start_backend.py` tự chặn RST của kernel (`iptables` trên Linux, `pfctl` trên macOS) để raw socket tự xử lý kết nối.

## Run http server proxy
Proxy dùng socket thường (xem `daemon/proxy.py`), không cần root. Tham số lấy từ `start_proxy.py`; cấu hình định tuyến nằm ở `config/proxy.conf`:

```bash
python start_proxy.py --server-ip 192.168.56.x --server-port 8080
```

- `--server-ip` mặc định `0.0.0.0`, `--server-port` mặc định `8080`.
- `start_proxy.py` không nhận đối số vị trí (README cũ ghi `python start_proxy 192.168.56.x 9000` là sai).

## Run http webapp StreapRous
```bash
python start_sampleapp.py --server-ip 0.0.0.0 --server-port 2026
```

Mã tương ứng:
```python
#    Entry point for launching the server. This block parses command-line
#    arguments to determine the server's IP address and port.
#    :arg --server-ip (str): IP address to bind the server (default: 127.0.0.1).
#    :arg --server-port (int): Port number to bind the server (default: 9000).
    parser = argparse.ArgumentParser(prog='Proxy', description='', epilog='Proxy daemon')
    parser.add_argument('--server-ip', default='0.0.0.0')
    parser.add_argument('--server-port', type=int, default=PROXY_PORT)

    args = parser.parse_args()
    ip = args.server_ip
    port = args.server_port

# From start_proxy.py
from daemon import create_proxy

routes = parse_virtual_hosts("config/proxy.conf")
create_proxy(ip, port, routes)

# From start_backend.py
from daemon import create_backend

create_backend(ip, port)

# From start_sampleapp.py
from daemon.streaprous import StreapRous

# Prepare and launch the RESTful application
app.prepare_address(ip, port)
app.run()
```

## Chạy kiểm thử

Chạy từ thư mục gốc của repo. Không cần root, không cần `netifaces`, chạy được trên Windows và Linux (raw socket được thay bằng socket giả trong process).

Unit test (hiện có 60 test):
```bash
python -B -m unittest -v review_tmp.test_receiver_ooo
```

Mô phỏng end-to-end: sender thật (`run_conn_send`) gửi qua một đường có nút cổ chai (1 MB/s, hàng đợi 10 gói, trễ 10 ms mỗi chiều) tới receiver thật (`run_conn_recv`); gói là byte IP/TCP thật có checksum. Kết thúc in một dòng `ok=... time=... goodput=... data_pkts=... dropped=... retx=... fast=... rto=... max_cwnd=...`.
```bash
python -I review_tmp/simulate_congestion.py . "H2 2MB" 2000                       # 2 MB
python -I review_tmp/simulate_congestion.py . "H2 2MB wrap" 2000 4294467296       # sequence number đi qua mốc 2^32
python -I -X utf8 review_tmp/simulate_congestion.py . "H2 trace" 2000 1000 --trace --full > review_tmp/e2e_trace.txt  # toàn bộ log [CUBIC]/RETRANSMIT
```
Tham số theo thứ tự: `thư_mục_repo  nhãn  [payload_kb]  [start_seq]  [--trace] [--full]`. Lệnh `--trace` cần `-X utf8` vì log có tiếng Việt (nếu không, console Windows dùng cp1258 sẽ báo `UnicodeEncodeError`).

Phân tích trace (chuỗi pha CUBIC, `ssthresh` so với `flight`, số lần RTO): `python -I -X utf8 review_tmp/analyze_trace.py review_tmp/e2e_trace.txt`.

Ghi chú về thư mục `review_tmp/`: chứa cả test (`test_receiver_ooo.py`), harness mô phỏng và các file kết quả/ghi chú (`AUDIT.md`, `e2e_*.txt`). Chưa đổi tên thành `tests/` vì nhiều lệnh và tài liệu đang trỏ vào đường dẫn này; nếu muốn đổi, chỉ cần chuyển 3 file `test_receiver_ooo.py`, `simulate_congestion.py`, `analyze_trace.py` và cập nhật các lệnh ở trên.

## Kiểm thử trên Linux thật (raw socket)

Các script trong `review_tmp/linux_e2e/` chạy backend thật (`start_backend.py`, raw socket) trong một cặp veth và tải file bằng TCP của kernel từ một network namespace khác, rồi so SHA-256. Cần root. Đã chạy trên Ubuntu 24.04 trong WSL2 (kernel 6.18.33.2-microsoft-standard-WSL2, Python 3.12.3).

```bash
sudo bash review_tmp/linux_e2e/setup.sh        # sao repo sang /root/e2e/repo, tạo file www/big30.html, big500.html, big2m.html kèm hash
sudo bash review_tmp/linux_e2e/net_up.sh       # netns "cli", veth vs(10.200.0.1, server) <-> vc(10.200.0.2, client)
sudo bash /root/e2e/run_case.sh "nhãn" big500 none          # một lần chạy; tham số cuối là netem, vd "loss 3%" hoặc "delay 20ms"
sudo bash /root/e2e/campaign.sh                              # toàn bộ chiến dịch, kết quả ở /root/e2e/results/campaign.jsonl
sudo python3 review_tmp/linux_e2e/summarize.py               # tóm tắt
sudo bash review_tmp/linux_e2e/net_down.sh     # dọn netem, rule iptables, veth, netns
```

Lưu ý: veth bật TX checksum offload nên gói của kernel client có checksum chưa tính, `verify_tcp_checksum` sẽ loại gói; `net_up.sh` tắt offload (`ethtool -K ... tx off`). NIC thật gửi checksum đúng nên không cần bước này.

## Ghi log

Các dòng log của sender có tiền tố `[CUBIC]`, in bởi `log_congestion()` trong `streaprous_socket/streaprous_raw_connection.py`:

```
[CUBIC] event=ACK conn=10.0.0.2:5000 cwnd=2920 ssthresh=65536 phase=SLOW_START
```

| Trường | Ý nghĩa |
|---|---|
| `event` | `ACK`: nhận ACK mới (xác nhận thêm dữ liệu). `FAST_RETRANSMIT`: đủ 3 duplicate ACK, vừa giảm cửa sổ và sẽ gửi lại segment cũ nhất. `RTO`: timer hết hạn, cwnd về 1 MSS |
| `conn` | IP:port của peer |
| `cwnd` | congestion window (byte) sau sự kiện |
| `ssthresh` | ngưỡng slow start (byte) sau sự kiện |
| `phase` | `SLOW_START` (cwnd < ssthresh), `CONGESTION_AVOIDANCE`, hoặc `RECOVERY` (đang sửa lỗi sau mất gói) |

Dòng `[Streap_raw] wait_for_ack: RETRANSMIT seq=... reason: ...` ghi lần gửi lại segment, lý do là `RTO expired` hoặc `fast retransmit (3 duplicate ACK hoặc partial ACK)`.

## License

See [LICENSE](LICENSE) — educational use only for CO3093/CO3094.
