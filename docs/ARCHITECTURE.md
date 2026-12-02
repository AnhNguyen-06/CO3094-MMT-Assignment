# Kiến trúc tầng transport của StreapRous

Tài liệu mô tả đúng những gì đang có trong code. Tên file viết tắt:

- **R** = [`streaprous_socket/streaprous_raw_connection.py`](../streaprous_socket/streaprous_raw_connection.py)
- **CC** = [`streaprous_socket/streaprous_congestion_control.py`](../streaprous_socket/streaprous_congestion_control.py)
- **D** = [`streaprous_socket/streaprous_packet_dispatcher.py`](../streaprous_socket/streaprous_packet_dispatcher.py)

"Slide 3-xx" là slide chương 3 (Kurose & Ross, *Computer Networking: A Top-Down Approach*, 8th ed.). "RFC 9438" là CUBIC.
Phần giao tiếp giữa các hàm và dữ liệu nằm trong R; CC chỉ tính `cwnd`, không biết gì về socket hay segment.

## 1. Tổng quan luồng

```mermaid
flowchart LR
    NET["raw socket"] --> DISP["D: _packet_dispatcher (1 thread)"]
    DISP -- "SYN của client mới" --> SYNQ["SYN queue"]
    DISP -- "gói của connection đã biết" --> CQ["queue theo (client_ip, client_port)"]
    DISP -- "còn lại" --> DROP["bỏ"]
    SYNQ --> ACC["R: accept() - 3-way handshake"]
    ACC -- "tạo conn_struct, chạy run_conn_recv" --> WORKER
    CQ --> WORKER["R: _recv_worker (1 thread / connection)"]
    WORKER -- "cờ ACK" --> ONACK["R: on_ack"]
    WORKER -- "có payload" --> RX["R: classify_segment, commit_in_order_payload, buffer_out_of_order"]
    WORKER -- "FIN / RST" --> LIFE["peer_eof, state, error"]
    RX --> RBUF["conn.recv_buffer"]
    RBUF --> APPR["R: run_conn_recv (app đọc)"]
    APPS["R: run_conn_send (app gửi)"] -- "send_tcp_data_segment" --> NET
    APPS --> WAIT["R: wait_for_ack"]
    ONACK -- "cv.notify_all" --> WAIT
    ONACK -- "gọi sự kiện" --> CCM["CC: CubicCongestionControl"]
    CCM -- "cwnd" --> BUDGET["R: send_budget"]
    BUDGET --> APPS
    WAIT -- "gửi lại (RTO / fast retransmit)" --> NET
    WORKER -- "send_pure_ack" --> NET
```

Đồng bộ: mỗi connection có một `conn.cv` (`threading.Condition`, khóa là `RLock`).
- `_recv_worker` (thread nhận) gọi `on_ack`, `commit_in_order_payload`, `buffer_out_of_order`; mỗi khi đổi trạng thái thì `cv.notify_all()`.
- `run_conn_send` và `wait_for_ack` chạy ở thread của ứng dụng, ngủ trên `cv.wait(timeout=...)` tới khi `timer_deadline` hết hạn hoặc có `notify_all`.
- `run_conn_recv` (phía app đọc) cũng chờ trên `cv` tới khi `recv_buffer` có dữ liệu, `peer_eof`, hoặc `error`.

Các hàm đi kèm: `close_connection` (đóng), `close_all_connections` và `clean_expired_connections` (dọn). Hai hàm dọn và `register_keep_port_alive` được định nghĩa trong R nhưng **không có nơi nào trong repo gọi hoặc khởi động** (đã `grep` toàn repo).

## 2. Thuộc tính của `conn_struct` (R:`conn_struct`)

Cột "Ghi/Đọc" lấy từ phân tích `ast` (`review_tmp/attribute_usage.py`, kết quả ở `review_tmp/attribute_usage_output.txt`).

| Thuộc tính | Ý nghĩa | Ghi | Đọc | Bảo vệ bởi `cv` |
|---|---|---|---|---|
| `client_ip`, `client_port`, `server_ip`, `server_port` | 4-tuple (slide 3-20) | chỉ ở `__init__` | mọi hàm | không cần, bất biến |
| `state` | `SYN_RCVD`, `ESTABLISHED`, `CLOSE_WAIT`, `FIN_WAIT_1/2`, `CLOSING`, `LAST_ACK`, `TIMED_WAIT`, `CLOSED` (slide 3-96, 3-103/104) | `accept`, `_recv_worker` (FIN, RST), `close_connection`, `clean_expired_connections`, `close_all_connections` | gần như mọi hàm | ghi luôn dưới `cv`; vài lần đọc ngoài `cv` (`accept`, log trong `send_fin`) |
| `server_seq` | NextSeqNum: seq của byte dữ liệu mới kế tiếp (slide 3-146) | `accept`, `run_conn_send`, `close_connection` | `on_ack`, `send_budget`, `send_pure_ack`, `wait_for_ack` | ghi dưới `cv` |
| `send_base` | SendBase: byte cũ nhất chưa được ACK (slide 3-146) | `accept`, `on_ack` | `send_budget`, `wait_for_ack`, `close_connection`, `_recv_worker` | ghi dưới `cv` |
| `client_seq` | Byte kế tiếp mong đợi từ peer = giá trị ACK ta gửi (slide 3-79) | `accept`, `commit_in_order_payload`, `deliver_buffered_segments`, FIN trong `_recv_worker` | `_recv_worker`, `send_pure_ack`, `buffer_out_of_order`, `retransmit_oldest`, `send_fin` | ghi dưới `cv`; `_recv_worker` đọc ngoài `cv` vì sau handshake nó là thread duy nhất ghi |
| `expected_final_ack` | ACK cuối của handshake = ISN + 1 | tham số lúc tạo ở `accept` | `accept` | không cần |
| `unacked` | `deque[OutstandingSegment]`: dữ liệu đã gửi, chờ ACK | `run_conn_send` (thêm), `on_ack` (bỏ/cắt) | `wait_for_ack`/`retransmit_oldest`, `close_connection` | có |
| `rtt` | `RttEstimator`: `est`, `dev`, `rto` | `on_ack` (mẫu), `wait_for_ack` (nhân đôi `rto`) | `on_ack`, `wait_for_ack`, `close_connection` | có |
| `timer_deadline` | Hạn của timer RTO (monotonic), `None` = tắt | `run_conn_send`, `on_ack`, `retransmit_oldest`, đóng/lỗi | `run_conn_send`, `wait_for_ack` | có |
| `dup_ack_count` | Số duplicate ACK liên tiếp | `on_ack`, `wait_for_ack` (reset) | `on_ack` | có |
| `retry_count` | Số lần gửi lại liên tiếp không có tiến triển | `on_ack` (reset), `wait_for_ack` | `wait_for_ack` | có |
| `fast_retransmit_pending` | Cờ "hãy gửi lại segment cũ nhất ngay" | `on_ack` (đặt), `wait_for_ack` (xóa), đóng/lỗi | `wait_for_ack` | có |
| `last_ack_window` | `window` của ACK trước, để nhận biết duplicate ACK (cùng window) | `accept`, `on_ack`, `_recv_worker` | `on_ack` | có |
| `peer_rwnd` | rwnd peer quảng bá gần nhất (slide 3-94/3-95) | `accept`, `on_ack` | `send_budget`, `wait_for_ack` | có |
| `congestion` | `CubicCongestionControl` (chỉ sender đọc `cwnd` qua `send_budget`) | chỉ `__init__`; trạng thái bên trong do `on_ack`, `wait_for_ack` cập nhật | `send_budget`, `on_ack`, `wait_for_ack`, `log_congestion` | có (mọi lời gọi đều trong `cv`) |
| `cv` | Khóa + điều kiện dùng chung | chỉ `__init__` | mọi hàm | là chính cái khóa |
| `recv_buffer` | `bytearray` byte đã nhận đủ thứ tự, app chưa đọc | `commit_in_order_payload`, `deliver_buffered_segments`, `accept` (payload trong ACK cuối), `run_conn_recv` (xóa khi app đọc) | `get_rwnd`, `run_conn_recv` | có |
| `out_of_order` | `dict seq -> payload`: segment đến sớm | `buffer_out_of_order`, `deliver_buffered_segments`, `finally` của `_recv_worker` | cùng các hàm đó | có (các hàm này được gọi khi đang giữ `cv`) |
| `rcv_buffer_size` | RcvBuffer, mặc định `DEFAULT_RCV_BUFFER` (slide 3-94) | chỉ `__init__` (test có đặt lại) | `get_rwnd` | không cần |
| `peer_eof` | Đã nhận FIN của peer | FIN trong `_recv_worker` | `_recv_worker`, `run_conn_recv`, `close_connection` | có |
| `error` | Ngoại lệ làm connection hỏng (RST, hết số lần gửi lại, timeout, ...) | `_recv_worker`, `wait_for_ack`, `run_conn_send`, `close_connection`, `clean_expired_connections`, `close_all_connections` | gần như mọi hàm | có |
| `worker_thread` | Thread nhận; chuỗi `"INIT"` = yêu cầu `run_conn_recv` khởi động worker | `accept`, `run_conn_recv`, `close_connection` | `run_conn_recv`, `close_connection` | `accept` ghi trước khi worker chạy |
| `last_activity` | Thời điểm hoạt động gần nhất | nhiều hàm | chỉ `clean_expired_connections` | ghi dưới `cv` |

Phương thức: chỉ còn `get_rwnd()`. Các thuộc tính `send_lock` và phương thức `_replace` đã bị bỏ vì không có nơi đọc/gọi nào.

## 3. Reliability (slide 3-80 đến 3-88, 3-146)

Đơn vị là **byte**, không phải segment (slide 3-79).

- **Sequence và ACK**: segment mang `seq` = số của byte đầu tiên trong payload; ACK mang số của byte kế tiếp mong đợi (cumulative ACK). Mọi phép so sánh seq dùng `seq_diff` (R) hoặc `seq_before` (CC), tức số học modulo 2^32 có dấu, nên chạy đúng khi qua mốc wraparound.
- **Gửi** (R:`run_conn_send`): chia payload thành segment ≤ MSS theo budget ngay trong vòng lặp (helper `split_into_segments` theo slide 3-77 vẫn có trong R để dùng cho test/tài liệu nhưng `run_conn_send` không gọi), thêm `OutstandingSegment(seq, payload, first_sent_at, last_sent_at)` vào `unacked`, `server_seq += len`, bật `timer_deadline` nếu chưa chạy (slide 3-84, 3-146).
- **Nhận ACK mới** (R:`on_ack`): ACK vượt `server_seq` thì bỏ (`invalid`), nhỏ hơn `send_base` thì bỏ (`old`), bằng `send_base` là duplicate. ACK mới: bỏ record `unacked` đã được ACK hết; nếu ACK rơi giữa một record (**partial ACK**) thì cắt phần đầu (`record.seq = ack`, `record.payload = payload[ack_bytes:]`); `send_base = ack`; khởi động lại timer nếu còn `unacked`, tắt nếu hết (slide 3-146).
- **RTO** (R:`RttEstimator.update`): `EstimatedRTT = (1-α)·EstimatedRTT + α·SampleRTT` với `RTT_ALPHA = 0.125` (slide 3-82); `DevRTT = (1-β)·DevRTT + β·|SampleRTT - EstimatedRTT|` với `RTT_BETA = 0.25`; `RTO = EstimatedRTT + 4·DevRTT` (slide 3-83), kẹp trong [`MIN_RTO`, `MAX_RTO`] = [0.2 s, 10 s]. Mẫu đầu tiên đặt `est = sample`, `dev = sample/2`.
- **Karn** (slide 3-81): record đã gửi lại (`retransmitted = True`) không cho mẫu RTT; ACK phủ cả dữ liệu từng gửi lại cũng bị bỏ mẫu.
- **Backoff** (R:`wait_for_ack`): mỗi lần RTO hết hạn thì `rto = min(2·rto, MAX_RTO)`, gửi lại segment CŨ NHẤT (`retransmit_oldest`) và đặt lại timer. Sau `MAX_RETRIES = 5` lần liên tiếp không có ACK mới, `conn.error = TimeoutError` và `wait_for_ack` trả về thất bại.
- **Fast retransmit** (slide 3-88): `on_ack` đếm duplicate ACK khi đồng thời (1) còn `unacked`, (2) là ACK thuần (không payload, không SYN/RST/FIN), (3) cùng `window` với ACK trước, (4) `window > 0`. Tới ACK thứ 3, `CubicCongestionControl.on_duplicate_ack` trả `True` thì `fast_retransmit_pending = True` và `wait_for_ack` gửi lại segment cũ nhất không đợi timer.
- **Partial ACK trong recovery** (NewReno, RFC 6582): khi `on_new_ack` báo partial ACK thì `fast_retransmit_pending = True` (nếu còn `unacked`), nên lỗ kế tiếp được sửa ngay thay vì chờ RTO.

## 4. Flow control (slide 3-90 đến 3-95)

- **rwnd phía nhận** (R:`conn_struct.get_rwnd`): `rwnd = max(0, min(rcv_buffer_size - len(recv_buffer), 0xFFFF))`. Tức dung lượng buffer trừ số byte đã nhận nhưng ứng dụng chưa đọc (`run_conn_recv` đọc xong thì xóa `recv_buffer`), kẹp trong 16 bit của trường `window` (slide 3-78). Mọi ACK và segment gửi đi mang rwnd hiện tại (`send_pure_ack`, `retransmit_oldest`, `run_conn_send`).
- **Phía gửi**: `peer_rwnd = segment.window` ở mỗi ACK hợp lệ (R:`on_ack`; ACK cũ và ACK tương lai không được ghi đè), và sender giữ `in_flight ≤ peer_rwnd` (xem mục 6).
- **Zero-window probe** (ngoài slide, R:`run_conn_send`): khi `in_flight == 0` mà budget bằng 0 (window = 0) thì gửi 1 byte thăm dò. Receiver từ chối byte đó nếu `rwnd = 0` (`commit_in_order_payload` trả `no_room`) và gửi ACK cũ cùng window hiện tại. `on_ack` không coi ACK có `window == 0` là duplicate ACK, và `wait_for_ack` không giảm cwnd khi RTO với `peer_rwnd == 0`, vì đó không phải nghẽn mạng.
- **Vì sao rwnd KHÔNG tính phần đệm out-of-order**: duplicate ACK được nhận ra qua "cùng window" (`same_window`). Nếu mỗi segment đến sớm làm rwnd co lại thì `window` của các ACK liên tiếp khác nhau, bộ đếm duplicate ACK bị reset và không bao giờ đạt 3. Thay vào đó, bất biến `recv_buffer + out_of_order ≤ RcvBuffer` được giữ bằng điều kiện đệm ở mục 7. Test: `test_OOO_not_counted_in_advertised_window`.

## 5. Congestion control, CUBIC tối giản (slide 3-120 đến 3-127; CC)

Chỉ đọc `cwnd` ở R:`send_budget`. Tham số: `C = 0.4`, `BETA = 0.7` (CUBIC giảm còn 70%, thay cho 50% của Reno, slide 3-121), `INITIAL_SSTHRESH = 65536` (64 KB, slide 3-125); `cwnd` khởi đầu 1 MSS (slide 3-123).

```mermaid
stateDiagram-v2
    [*] --> SLOW_START
    SLOW_START --> CONGESTION_AVOIDANCE: cwnd >= ssthresh
    SLOW_START --> RECOVERY: 3 dup ACK hoặc RTO
    CONGESTION_AVOIDANCE --> RECOVERY: 3 dup ACK hoặc RTO
    RECOVERY --> RECOVERY: partial ACK (gửi lại lỗ kế tiếp)
    RECOVERY --> SLOW_START: full ACK, cwnd < ssthresh (sau RTO)
    RECOVERY --> CONGESTION_AVOIDANCE: full ACK, cwnd >= ssthresh (sau 3 dup ACK)
```

`phase` (CC:`phase`) chỉ để log; trạng thái thật là `recover` (khác `None` = đang recovery), `cwnd` so với `ssthresh`.

Hàm CUBIC (slide 3-126, 3-127, RFC 9438 đã đơn giản hóa): `W_cubic(t) = C·(t − K)³ + W_max`, trong đó `K = ((W_max − W)/C)^(1/3)`, `t` là thời gian từ đầu epoch congestion avoidance, `W = cwnd / MSS`, `W_max` là cửa sổ (đơn vị segment) lúc mất gói gần nhất.

| Sự kiện | Cập nhật (hàm CC) |
|---|---|
| ACK mới, `cwnd < ssthresh`, không recovery | `cwnd += min(acked_bytes, MSS)` (`on_new_ack`, slide 3-123) |
| ACK mới, `cwnd ≥ ssthresh`, không recovery | Đầu epoch: `W_max = max(W_max, W)`, `K = ((W_max − W)/C)^(1/3)`. Sau đó `growth = max(W_cubic(t) − W, 1.0)` và `cwnd += MSS · growth / W`. Chia cho `W` vì có khoảng `W` ACK mỗi RTT; cận dưới 1 nghĩa là không chậm hơn AIMD +1 MSS/RTT (slide 3-120) |
| Duplicate ACK thứ 3, không recovery | `_reduce_on_loss`: `W_max = cwnd/MSS`, `ssthresh = max(2·MSS, 0.7·flight)`, `recover = NextSeqNum`. Rồi `cwnd = ssthresh` (không cộng thêm 3 MSS như slide 3-125). `on_duplicate_ack` trả `True` |
| Duplicate ACK khác (thứ 1, 2, 4, ... hoặc đang recovery) | Không đổi |
| RTO và `peer_rwnd > 0` | `_reduce_on_loss` như trên rồi `cwnd = 1 MSS` (`on_timeout`, slide 3-125) |
| ACK mới trong recovery, `ack < recover` (partial ACK) | `cwnd` không đổi; trả `True` để gửi lại lỗ kế tiếp (NewReno). Recovery không gửi dữ liệu mới nhờ "bơm" cwnd như slide 3-125 |
| ACK mới trong recovery, `ack ≥ recover` (full ACK) | `cwnd = min(cwnd, ssthresh)`, `recover = None` |
| ACK hết dữ liệu (`unacked` rỗng) | `on_idle`: xóa `epoch_start` để thời gian rảnh không tính vào `t` |

Sau RTO, `cwnd` giữ ở 1 MSS trong suốt recovery (tới khi ACK ≥ `recover`), rồi mới tăng theo slow start.

`flight` = `seq_diff(server_seq, send_base)` lúc xảy ra mất gói. Trong các lần chạy mô phỏng, tỉ lệ `ssthresh / flight` đo được đúng 0.700 ở mọi lần fast retransmit (`review_tmp/e2e_debug.txt`).

## 6. Số byte được phép gửi (R:`send_budget`, `run_conn_send`)

```
in_flight = seq_diff(server_seq, send_base)
window    = min(peer_rwnd, int(cwnd))
budget    = max(0, window - in_flight)
```

`run_conn_send` lấy `want = min(MSS, byte còn lại)`, rồi:
- `budget ≥ want`: gửi `want` byte;
- ngược lại, nếu `in_flight == 0`: gửi `max(budget, 1)` byte (phần vừa chỗ, hoặc 1 byte thăm dò khi window = 0);
- ngược lại: chờ ACK trong `wait_for_ack(..., need=want)`, trả về khi `send_budget ≥ want`.

Ví dụ: `peer_rwnd = 65535`, `cwnd = 14600` (10 MSS), `in_flight = 8760` thì `budget = 14600 − 8760 = 5840`, gửi được 4 segment (4·1460 = 5840). Ví dụ khác: `peer_rwnd = 3000`, `cwnd = 14600`, `in_flight = 1460` thì `budget = 1540 ≥ 1460`, gửi 1 segment; lúc đó `in_flight = 2920`, `budget = 80 < 1460` và `in_flight > 0` nên chờ ACK.

Test: `test_C2_*` (bất biến `in_flight ≤ window` trừ ca probe), `test_C3_*` (cwnd ≥ 1 MSS, không treo khi cwnd = 1 MSS).

## 7. Receiver (R:`_recv_worker`, `classify_segment`)

Thứ tự xử lý một gói: kiểm tra checksum (`verify_tcp_checksum`) → lọc theo port/IP → RST → `on_ack` (nếu có cờ ACK) → dữ liệu → FIN. Với dữ liệu:
1. Session đã `CLOSED` hoặc có `error`: bỏ payload, **không ACK**.
2. `peer_eof` hoặc state ngoài {`ESTABLISHED`, `FIN_WAIT_1`, `FIN_WAIT_2`}: chỉ gửi duplicate ACK (trừ khi gói mang FIN).
3. Còn lại: `classify_segment(client_seq, seq, len)` rồi hành động theo bảng.

| Ca | Điều kiện | Hành động | ACK gửi |
|---|---|---|---|
| `in_order` | `seq == client_seq` | `commit_in_order_payload`: ghi `recv_buffer`, `client_seq += len`, rồi `deliver_buffered_segments` | `client_seq` mới (có thể nhảy xa nếu lấp được gap) |
| `partial_overlap` | `seq < client_seq < seq + len` | Cắt `client_seq − seq` byte đầu rồi xử lý như `in_order` | như trên |
| `duplicate` | `seq + len ≤ client_seq` | Không đổi `client_seq`, `recv_buffer` | duplicate ACK, ack = `client_seq` |
| `gap` | `seq > client_seq` | `buffer_out_of_order` | duplicate ACK, ack = `client_seq` |

Ca `in_order` còn có thể trả `no_room` (payload lớn hơn `get_rwnd()`): không nhận, gửi ACK cũ kèm window hiện tại (slide 3-94).

**Quy tắc đệm out-of-order** (R:`buffer_out_of_order`): nhận khi đồng thời (a) toàn bộ payload nằm trong cửa sổ đã quảng bá: `seq_diff(seq, client_seq) + len ≤ rwnd`; (b) `seq` chưa có trong `out_of_order`; (c) tổng byte đang đệm cộng `len ≤ rwnd`. Ngược lại bỏ im lặng và peer sẽ gửi lại. Điều kiện (c) ngăn các segment chồng lấn làm container phình vượt rwnd.

**Ghép khi lấp gap** (R:`deliver_buffered_segments`, gọi khi đang giữ `cv`): lặp tới khi không còn tiến triển; với segment có `already_received = seq_diff(client_seq, seq) ≥ 0`, lấy ra, nếu `already_received < len` thì nối phần đuôi `payload[already_received:]` và đặt `client_seq = seq + len`; segment đã nằm trọn trước `client_seq` thì bỏ; segment còn cách `client_seq` (gap) giữ nguyên.

**FIN vượt qua gap**: ACK bằng `client_seq`, không lưu FIN; peer phải gửi lại FIN (test `test_B8_fin_gap_requires_fin_retransmission`).

## 8. Handshake, ISN, đóng kết nối

**Handshake** (R:`accept`, slide 3-101):
1. Dispatcher đưa SYN của client mới vào SYN queue. `accept` kiểm checksum, lập `client_key = (ip, port)`.
2. SYN đầu tiên của client: đặt `handshake_in_progress[client_key]` (SYN trùng khi đang bắt tay thì bị bỏ), **sinh ISN mới** `server_seq = generate_initial_sequence()` (`secrets.randbits(32)`) và tạo `conn_struct(state="SYN_RCVD", server_seq=ISN, client_seq=pkt_seq+1, expected_final_ack=ISN+1)`. SYN-ACK mang `seq = ISN`, `ack = client_seq`.
3. Chờ ACK cuối trên queue riêng của connection. Hết `syn_rto` (bắt đầu từ `INITIAL_RTO`, nhân đôi, tối đa `MAX_RETRIES`) thì gửi lại **đúng gói SYN-ACK cũ** (cùng ISN); SYN lặp (`pkt_seq == client_seq − 1`) cũng được trả lời bằng gói đó.
4. ACK hợp lệ khi `pkt_ack == expected_final_ack` và `pkt_seq == client_seq`: `state = ESTABLISHED`, `server_seq = send_base = pkt_ack` (= ISN + 1), `client_seq = pkt_seq + len(payload)` (payload đi kèm ACK cuối, nếu có, vào `recv_buffer`), `peer_rwnd` lấy từ `window` của ACK đó. Sau đó `run_conn_recv` khởi động `_recv_worker`.

**ISN ngẫu nhiên**: chỉ phía server (mỗi connection một số, trước đây cố định 2000). Phía client không random: `client_seq` luôn lấy từ SYN của peer, bằng `pkt_seq + 1`. Test: `HandshakeReview` (hai connection nhận hai ISN khác nhau; ISN = 2^32 − 1001 và client ISN = 2^32 − 3 chạy đủ handshake rồi gửi/nhận qua điểm wraparound; SYN lặp nhận lại SYN-ACK cũ).

**Đóng** (R:`close_connection`, slide 3-103, 3-104): từ `ESTABLISHED` gửi FIN thì `FIN_WAIT_1` → (ACK) `FIN_WAIT_2` → (FIN của peer, gửi ACK) `TIMED_WAIT` → `CLOSED`; từ `CLOSE_WAIT` gửi FIN thì `LAST_ACK` → (ACK) `CLOSED`; hai bên gửi FIN cùng lúc đi qua `CLOSING`. FIN chưa được ACK thì gửi lại với backoff, tối đa `MAX_RETRIES`. Ở `FIN_WAIT_2` (FIN đã được ACK, chờ FIN của peer) `close_connection` chờ tối đa `MAX_RETRIES + 1` khoảng bằng `rtt.rto` rồi đóng dù peer chưa gửi FIN. `TIMED_WAIT` ở đây chờ `rtt.rto` (không phải 2×MSL của slide 3-104). Trong vòng lặp có một nhánh `session.state == "TIME_WAIT"` (sai chính tả so với `TIMED_WAIT`) nên không bao giờ đúng; nhánh `fin_acked and peer_eof` ngay bên cạnh mới là nhánh có hiệu lực. RST từ peer đặt `error = ConnectionResetError`, `state = CLOSED` và gỡ connection.

## 9. Hằng số

| Hằng | Giá trị | Ý nghĩa | Nơi |
|---|---|---|---|
| `MTU` | 1500 | IP datagram tối đa trên Ethernet | R |
| `IP_HEADER_LEN` | 20 | IPv4 header không option, IHL = 5 | R |
| `TCP_HEADER_LEN` | 20 | TCP header không option, data offset = 5 | R |
| `MSS` | 1460 (= MTU − 20 − 20) | Payload tối đa mỗi segment; `send_tcp_data_segment` ném `ValueError` nếu vượt | R |
| `DEFAULT_RCV_BUFFER` | 65535 | RcvBuffer, cũng là giá trị tối đa của trường window 16 bit | R |
| `INITIAL_RTO` | 1.0 s | RTO khi chưa có mẫu RTT, và RTO ban đầu của SYN-ACK | R |
| `MIN_RTO` / `MAX_RTO` | 0.2 s / 10 s | Cận dưới / trên của RTO | R |
| `MAX_RETRIES` | 5 | Số lần gửi lại liên tiếp tối đa trước khi bỏ cuộc | R |
| `RTT_ALPHA` / `RTT_BETA` | 0.125 / 0.25 | Trọng số EWMA của `EstimatedRTT` / `DevRTT` | R |
| `C` | 0.4 | Độ dốc hàm cubic (segment / s³) | CC |
| `BETA` | 0.7 | Hệ số giảm cửa sổ khi mất gói | CC |
| `INITIAL_SSTHRESH` | 65536 | ssthresh ban đầu (64 KB) | CC |
| timeout `clean_expired_connections` | 60 s | Tham số mặc định; hàm này hiện không được khởi động ở đâu | R |

## 10. Kiểm thử và giới hạn đã biết

**Kiểm thử** (xem README):
- 60 unit test `review_tmp/test_receiver_ooo.py`: receiver, sender, congestion control, quyết định gửi, handshake, hằng số, giới hạn CUBIC.
- Linux thật (raw socket): `review_tmp/linux_e2e/` chạy `start_backend.py` trong cặp veth, client dùng TCP của kernel trong netns khác, so SHA-256. Ubuntu 24.04 trong WSL2 (kernel 6.18.33.2-microsoft-standard-WSL2, Python 3.12.3): 36/36 lần chạy code hiện tại cho hash khớp ở các kịch bản không loss, loss 1%/3%/10%, loss hai chiều, delay 20 ms, loss 1% + delay 20 ms (cộng 9 lần đối chứng baseline `7bc5a84`, cũng khớp hash) (kết quả ở `review_tmp/linux_e2e/results/*.jsonl`).
- Mô phỏng end-to-end `review_tmp/simulate_congestion.py`: sender và receiver thật qua nút cổ chai 1 MB/s. Lần chạy gần nhất sau khi đơn giản hóa: 30 KB, 500 KB, 3×2 MB và 2 MB qua wraparound đều `ok=True`, 0 hoặc 1 lần RTO ở các lần 2 MB.
- Báo cáo `review_tmp/AUDIT.md`: rà soát từng điều kiện.

**Giới hạn đã biết:**
- Chưa kiểm chứng trên Linux thuần (bare-metal/VM không phải WSL2), NIC thật, đường có giới hạn băng thông và hàng đợi thật qua `tc` (netem chỉ thêm loss/delay), RTT lớn hơn 20 ms, và nhiều client đồng thời. Mô phỏng trong process chạy trên Windows chậm hơn Linux vì `Condition.wait(timeout)` bị làm tròn theo tick 15.6 ms của Windows (đã đo, xem README/báo cáo).
- RTO lặp lại cho cùng một segment đặt `w_max` về 1 segment (`_reduce_on_loss` đọc `cwnd` hiện tại đã bằng 1 MSS); `ssthresh` thì không sụp theo vì tính từ `flight`. Test đặc tả: `test_repeated_rto_collapses_w_max_to_one_segment`. Đo tác động (`review_tmp/analyze_wmax.py`): với RTT ≤ 20 ms quỹ đạo `cwnd` giống hệt khi giữ `w_max` (sàn +1 MSS/RTT áp đảo phần cubic); chỉ ở RTT ≥ 200 ms mới khác, và hành vi hiện tại tăng nhanh hơn chứ không chậm hơn. Chưa sửa; đề xuất tối thiểu nếu muốn: trong `_reduce_on_loss` chỉ gán `w_max = cwnd / mss` khi `recover is None`. Chấp nhận được vì mỗi connection chỉ gửi một HTTP response.
- Đệm out-of-order tính theo tổng byte nên có thể bỏ phần segment chồng lấn mà lẽ ra vẫn nhận được; peer sẽ gửi lại.
- **Lược bỏ có chủ ý: không có trần tăng 1.5× của RFC 9438.** Biến `cwnd` trong CC không bị chặn (đo: 40000 ACK không mất gói đưa `cwnd` lên khoảng 3.9 MB, 60× rwnd tối đa; `review_tmp/analyze_wmax_output.txt`) nhưng lượng gửi luôn bị `send_budget = min(peer_rwnd, cwnd) − in_flight` chặn ở `peer_rwnd ≤ 65535`, nên không ảnh hưởng đường truyền. Test: `test_no_1_5x_cap_cwnd_may_exceed_rwnd_but_send_budget_is_clamped`. Hệ quả phụ: `w_max` có thể lớn bất thường sau một giai đoạn dài không mất gói, nhưng `ssthresh` vẫn tính từ `flight ≤ rwnd`.
- Receiver không chủ động gửi window update khi ứng dụng đọc `recv_buffer` (test `test_B9_full_buffer_probe_then_app_read` xác nhận số gói không đổi); sender biết window mở lại nhờ ACK của lần probe hoặc gửi lại kế tiếp.
- Zero-window kéo dài hơn khoảng 12 s (tổng thời gian của 5 lần RTO nhân đôi từ 0.2 s) làm `wait_for_ack` đặt `error = TimeoutError`: kết thúc có lỗi, không treo.
- Không có persist timer riêng cho zero-window probe.
- Tham số `ack_seq` của `send_pure_ack` chưa có nơi gọi nào truyền vào.
- `daemon/proxy.py` còn đoạn `TODO` ở vòng `accept` (chưa gọi `handle_client`); ngoài phạm vi tài liệu này.
- Thư viện `netifaces` là phụ thuộc bắt buộc khi chạy server thật.
