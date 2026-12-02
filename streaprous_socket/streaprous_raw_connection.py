#
# Copyright (C) 2026 pdnguyen of HCMC University of Technology VNU-HCM.
# All rights reserved.
# This file is part of the CO3093/CO3094 course,
# and is released under the LICENSE. Please see the LICENSE
# file that should have been included as part of this package.
#
# StreapRous release
#
# The authors hereby grant to Licensee personal permission to use
# and modify the Licensed Source Code for the sole purpose of studying
# while attending the course
#

"""
StreapRous Raw Connection Library
A library for handling TCP connections with raw sockets.
Based on raw_connection_server.py implementation.
Provides connection management, send/receive functionality using raw sockets.
"""

import secrets
import socket
import struct
import sys
import threading
import time
import queue
from collections import deque
from dataclasses import dataclass
import netifaces

# Import streaprout packet dispatcher functions
from .streaprous_packet_dispatcher import (
    start_packet_dispatcher,
    get_packet_queue,
    remove_packet_queue,
    _SYN_KEY,
)
from .streaprous_congestion_control import CubicCongestionControl

# Global table to manage multiple connection
# The mapping include {key: value} as { (client_ip, client_port): conn_struct }
connections = {}
connections_lock = threading.Lock()

# Management structure to serialize the 3-way handshake
# Each hand shake is manage by a unique ID client_key
# including client_ip client_port
handshake_lock = threading.Lock()
handshake_in_progress = {}


# Default raw port listener
DEFAULT_LISTEN_IP = "0.0.0.0"
DEFAULT_LISTEN_PORT = 22239
DEFAULT_INTERFACE_NAME = "lo0"

# ---------------------------------------------------------------------------
# Reliability helpers
# ---------------------------------------------------------------------------
MTU = 1500                                   # kích thước tối đa của một IP datagram trên Ethernet
IP_HEADER_LEN = 20                           # IPv4 header không có option, IHL = 5 (slide 4-43)
TCP_HEADER_LEN = 20                          # TCP header không có option, data offset = 5 (slide 3-78)
MSS = MTU - IP_HEADER_LEN - TCP_HEADER_LEN   # payload TCP tối đa mỗi segment = 1460 (slide 3-77)
DEFAULT_RCV_BUFFER = 65535   # dung lượng buffer nhận, cũng là max của trường window 16 bit (slide 3-78)
M32 = 0xFFFFFFFF

def seq_diff(seq, other):
    """seq - other trong số học modulo 2^32, trả về số có dấu (xử lý sequence number wraparound)."""
    difference = (seq - other) & M32
    return difference - (M32 + 1) if difference >= 0x80000000 else difference

def split_into_segments(payload, mss=MSS):
    """Chia payload thành các segment, mỗi segment mang tối đa 1 MSS byte dữ liệu (slide 3-77).
    Helper theo slide 3-77, dùng cho test/tài liệu: run_conn_send hiện chia inline theo send_budget
    (min(peer_rwnd, cwnd) - in_flight) nên không gọi hàm này."""
    return [payload[offset:offset + mss] for offset in range(0, len(payload), mss)] # slide 3-77

def generate_initial_sequence():
    """ISN của server: số ngẫu nhiên 32 bit cho từng connection (slide 3-101: mỗi bên tự chọn init seq num).
    Ngẫu nhiên để không đoán được và để connection mới không trùng sequence với connection cũ cùng 4-tuple.
    Phía client không random: client_seq lấy từ SYN của peer (pkt_seq + 1)."""
    return secrets.randbits(32)

# --- RTT / RTO estimation and retransmission (slide 82, 83 chapter 3) ---
RTT_ALPHA = 0.125   # weight of the new sample in EstimatedRTT
RTT_BETA = 0.25     # weight of the new sample in DevRTT
INITIAL_RTO = 1.0   # seconds, used when no RTT samples are available
MIN_RTO = 0.2       # seconds, lower bound (RTT in LAN networks is very small)
MAX_RTO = 10.0      # seconds, upper bound
MAX_RETRIES = 5     # maximum number of consecutive retransmissions before giving up

class RttEstimator:
    """ Calculate EstimatedRTT, DevRTT and RTO from RTT samples """
    def __init__(self):
        self.est = None
        self.dev = None
        self.rto = INITIAL_RTO

    def update(self, sample):
        if sample <= 0:
            return
        if self.est is None:
            self.est = sample
            self.dev = sample / 2
        else:
            self.dev = (1 - RTT_BETA) * self.dev + RTT_BETA * abs(sample - self.est)    # slide 83 chapter 3: DevRTT = (1-beta)*DevRTT + beta*abs(SampleRTT - EstimatedRTT).
            self.est = (1 - RTT_ALPHA) * self.est + RTT_ALPHA * sample  # slide 82 chapter 3: # EstimatedRTT = (1-alpha)*EstimatedRTT + alpha*SampleRTT.
        calculated_rto = self.est + 4 * self.dev    # Chapter 3, slide 3-83: TimeOutInterval = EstimatedRTT + 4*DevRTT.
        self.rto = min(max(calculated_rto, MIN_RTO), MAX_RTO)


@dataclass
class OutstandingSegment:
    # slides 79 và 146 chapter 3: lưu dữ liệu đã gửi, chờ cumulative ACK
    seq: int
    payload: bytes
    first_sent_at: float
    last_sent_at: float
    retransmitted: bool = False

# hàm mới cùng các biến đã thống nhất với sender
def on_ack(conn, segment, received_at):
    """xử lý dữ liệu ACK sau khi đã thiết lập handshake"""
    ack_flag = bool(segment.flags & 0x10)
    syn_or_rst = bool(segment.flags & 0x06)
    if not ack_flag or syn_or_rst:
        return "invalid"

    ack = segment.ack
    with conn.cv:
        if conn.state not in ("ESTABLISHED", "CLOSE_WAIT", "FIN_WAIT_1", "FIN_WAIT_2", "CLOSING", "LAST_ACK", "TIMED_WAIT"): # slide 96, 103, 104 chapter 3: ACK được xử lý theo vòng đời connection
            return "invalid"
        if conn.error is not None or seq_diff(ack, conn.server_seq) > 0: # ACK phải nằm trong giới hạn dữ liệu đã gửi
            return "invalid"
        progress = seq_diff(ack, conn.send_base)
        if progress < 0:
            return "old"
        conn.peer_rwnd = segment.window   # flow control (slide 3-94/3-95): ghi nhớ window peer quảng bá; ACK cũ đã return ở trên
        if progress == 0:
            conn.last_activity = time.time()
            pure_ack = (not segment.payload and not (segment.flags & 0x07)) # ko có SYN/RST/FIN
            same_window = segment.window == conn.last_ack_window
            probe_reply = segment.window == 0   # ACK trả lời probe khi zero window không phải dấu hiệu mất gói
            if conn.unacked and pure_ack and same_window and not probe_reply:
                conn.dup_ack_count += 1
                flight_size = seq_diff(conn.server_seq, conn.send_base)
                if conn.congestion.on_duplicate_ack(conn.dup_ack_count, flight_size, conn.server_seq):
                    conn.fast_retransmit_pending = True # slide 88 chapter 3: 3 duplicate ACK cần fast retransmit
                    log_congestion(conn, "FAST_RETRANSMIT")
            else:
                conn.dup_ack_count = 0
            conn.last_ack_window = segment.window
            conn.cv.notify_all()
            return "duplicate"

        # slide 79, 146 chapter 3: ACK mới xác nhận liên tục các byte trước ACK number
        rtt_sample = None
        ack_retransmission = False
        while conn.unacked:
            record = conn.unacked[0]
            ack_bytes = seq_diff(ack, record.seq)
            if ack_bytes <= 0:
                break
            if record.retransmitted: # đánh dấu để loại mẫu RTT
                ack_retransmission = True
            if ack_bytes >= len(record.payload):
                conn.unacked.popleft() # record đã đủ nên cần giải phóng bớt dữ liệu đã ACK kể cả khi record từng được gửi lại
                if not record.retransmitted:
                    rtt_sample = received_at - record.first_sent_at
            else:
                record.payload = record.payload[ack_bytes:] # bỏ prefix đã ACK
                record.seq = ack
                break

        conn.send_base = ack # slide 146 chapter 3: send_base = y
        conn.last_activity = time.time()
        # slide 81 chapter 3: bỏ qua mẫu từ retransmission, chọn cách thận trọng: bỏ mẫu nếu ACK này cũng xác nhận dữ liệu đã từng được gửi lại
        if rtt_sample is not None and not ack_retransmission:
            conn.rtt.update(rtt_sample)
        conn.dup_ack_count = 0
        conn.retry_count = 0
        partial_ack = conn.congestion.on_new_ack(progress, ack, received_at)    # slide 3-123, 3-125: ACK mới điều chỉnh cwnd
        conn.fast_retransmit_pending = partial_ack and bool(conn.unacked)       # partial ACK: gửi lại lỗ kế tiếp (NewReno)
        if not conn.unacked:
            conn.congestion.on_idle()
        log_congestion(conn, "ACK")
        conn.last_ack_window = segment.window
        # slide 146 chapter 3: còn dữ liệu chưa ACK -> khởi động lại timer, ACK hết dữ liệu -> dừng timer
        if conn.unacked:
            conn.timer_deadline = received_at + conn.rtt.rto
        else:
            conn.timer_deadline = None

        conn.cv.notify_all()
        return "new"

class TcpSegment:
    """ Cấu trúc segment đã qua kiểm tra header/checksum để truyền vào on_ack """
    def __init__(self, seq, ack, flags, payload=b"", window=0):
        self.seq = seq
        self.ack = ack
        self.flags = flags
        self.payload = payload
        self.window = window

class conn_struct:
    """ Đối tượng trạng thái kết nối giữa sender và receiver
        3-20, 3-21
        3-84, 3-146
        3-68, 3-90, 3-96, 3-145
        3-101, 3-104, 3-147 """
    def __init__(
        self,
        client_ip,
        client_port,
        server_ip,
        server_port,
        state,
        server_seq,
        client_seq,
        expected_final_ack=0,
        last_activity=None,
        send_base=None,
    ):
        # Địa chỉ 4-tuple và trạng thái kết nối hiện có
        self.client_ip = client_ip
        self.client_port = client_port
        self.server_ip = server_ip
        self.server_port = server_port
        self.state = state
        self.expected_final_ack = expected_final_ack
        self.last_activity = time.time() if last_activity is None else last_activity
    
        # Các trường Sequence / ACK
        self.server_seq = server_seq
        self.send_base = server_seq if send_base is None else send_base
        self.client_seq = client_seq

        # Các trường phía Sender
        self.unacked = deque()
        self.rtt = RttEstimator()
        self.timer_deadline = None
        self.dup_ack_count = 0
        self.retry_count = 0
        self.fast_retransmit_pending = False
        self.last_ack_window = None
        self.peer_rwnd = 65535   # rwnd của peer = window nó quảng bá gần nhất, tối đa 65535 (slide 3-78, 3-94/3-95)
        self.congestion = CubicCongestionControl(MSS)   # slide 3-120..3-127: sender chỉ đọc conn.congestion.cwnd

        # Khóa đồng bộ dùng chung
        self.cv = threading.Condition()

        # Các trường phía receiver
        self.recv_buffer = bytearray()
        self.out_of_order = {}   # seq -> payload, segment đến sớm chờ lấp gap (slide 3-79, 3-85)
        self.rcv_buffer_size = DEFAULT_RCV_BUFFER   # RcvBuffer: dung lượng tối đa của buffer nhận (slide 3-94)
        self.peer_eof = False
        self.error = None
        self.worker_thread = None

    def get_rwnd(self):
        """rwnd = RcvBuffer - số byte còn nằm trong buffer chưa được app đọc (slide 3-94, 3-95), kẹp trong 16 bit."""
        with self.cv:
            return max(0, min(self.rcv_buffer_size - len(self.recv_buffer), 0xFFFF))

def classify_segment(rcv_next, seq, length):
    """ Phân loại segment nhạn được so với byte mong đợi tiếp theo rcv_next """
    """ Slide 3-68, 3-78, 3-79, 3-85 """
    d = seq_diff(seq, rcv_next)
    if d == 0:
        return "in_order"
    if d < 0:
        if d + length <= 0:
            return "duplicate" # toàn bộ các byte trong gói đã nhận trước đó (3-52, 3-61)
        return "partial_overlap" # phần đầu (-d bytes) trùng, phần đuôi là byte mới từ rcv_next (3-78, 3-79)
    return "gap" # d>0: gói đến sớm hơn rcv_next, có gap (3-68, 3-85)

def send_budget(conn):
    """Số byte MỚI sender còn được phép gửi ngay lúc này (flow control + congestion control).
    in_flight = NextSeqNum - SendBase (slide 3-146)
    window = min(peer_rwnd, cwnd): flow control (slide 3-94, 3-95) và congestion control (slide 3-122)
    budget = window - in_flight, tức LastByteSent - LastByteAcked <= window."""
    in_flight = seq_diff(conn.server_seq, conn.send_base)
    window = min(conn.peer_rwnd, int(conn.congestion.cwnd))
    return max(0, window - in_flight)

def log_congestion(conn, event):
    """In một dòng trạng thái congestion control của connection."""
    congestion = conn.congestion
    print(f"[CUBIC] event={event} conn={conn.client_ip}:{conn.client_port} "
          f"cwnd={int(congestion.cwnd)} ssthresh={int(congestion.ssthresh)} phase={congestion.phase}")

def buffer_out_of_order(session, seq, payload):
    """Đệm segment đến sớm (có gap phía trước) để không phải chờ peer gửi lại (slide 3-79, 3-85).
    Trả về "buffered", "dropped" (peer sẽ gửi lại) hoặc "closed" (session đã đóng, không ACK).
    Chỉ nhận khi toàn bộ payload nằm trong cửa sổ đã quảng bá (slide 3-94) và tổng byte đang đệm
    không vượt rwnd, nhờ đó recv_buffer + out_of_order không bao giờ vượt RcvBuffer."""
    with session.cv:
        if session.state == "CLOSED" or session.error is not None:
            return "closed"
        advertised_window = session.get_rwnd()
        buffered_bytes = sum(len(held) for held in session.out_of_order.values())
        inside_window = seq_diff(seq, session.client_seq) + len(payload) <= advertised_window
        within_budget = buffered_bytes + len(payload) <= advertised_window
        if seq in session.out_of_order or not inside_window or not within_budget:
            return "dropped"
        session.out_of_order[seq] = payload
        return "buffered"

def deliver_buffered_segments(session):
    """Ghép các segment đã đệm vào byte stream khi gap được lấp. Gọi khi đang giữ session.cv.
    Dừng ở gap kế tiếp; segment chồng lấn chỉ lấy phần đuôi chưa nhận (slide 3-79)."""
    while True:
        reachable = [seq for seq in session.out_of_order if seq_diff(session.client_seq, seq) >= 0]
        if not reachable:
            return
        for seq in reachable:
            payload = session.out_of_order.pop(seq)
            already_received = seq_diff(session.client_seq, seq)   # số byte đầu đã nhận trước đó
            if already_received < len(payload):
                session.recv_buffer.extend(payload[already_received:])
                session.client_seq = (seq + len(payload)) & M32

def commit_in_order_payload(session, payload):
    """Ghi payload bắt đầu đúng tại client_seq vào recv_buffer, rồi ghép các segment đã đệm.
    Kiểm tra lại state/error trong cùng khối giữ session.cv để không nhận và ACK dữ liệu sau CLOSED.
    Trả về "accepted", "no_room" (hết chỗ trong RcvBuffer, slide 3-94) hoặc "closed"."""
    with session.cv:
        if session.state == "CLOSED" or session.error is not None:
            return "closed"
        if len(payload) > session.get_rwnd():
            return "no_room"
        session.client_seq = (session.client_seq + len(payload)) & M32
        session.recv_buffer.extend(payload)
        deliver_buffered_segments(session)
        session.last_activity = time.time()
        session.cv.notify_all()
        return "accepted"

def register_keep_port_alive(listen_ip="0.0.0.0", listen_port=22239, retry_interval=10):
    """
    Periodically register and maintain TCP port.
    Retry registration whenever binding/listening fails.
    Never accept incoming connections.
    
    Args:
        listen_ip: IP address to bind to (default: "0.0.0.0")
        listen_port: Port to bind to (default: 22239)
        retry_interval: Seconds to wait before retrying after failure (default: 10)
    
    Returns:
        threading.Thread: The background thread running the port keep-alive
    """
    def _keep_alive():
        print(f"[Streap_raw]  Start port keep-alive thread for {listen_ip}:{listen_port}")
        attempt = 0
        while True:
            attempt += 1
            standard_sock = None

            try:
                print(f"[Streap_raw] register_keep_port_alive: Attempt #{attempt} - Create socket...")
                standard_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                standard_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

                print(f"[Streap_raw] register_keep_port_alive: Bind to {listen_ip}:{listen_port}...")
                standard_sock.bind((listen_ip, listen_port))
                
                print(f"[Streap_raw] register_keep_port_alive: Listen on port {listen_port}...")
                standard_sock.listen(0)  # No backlog, we won't accept connections
                print(f"[Streap_raw] register_keep_port_alive: Done port {listen_port} registration.")

                # Keep socket alive until an error occurs.
                while True:
                    time.sleep(3600)
            except Exception as e:
                print(f"[Streap_raw] register_keep_port_alive: Fail port registration with error {e}")
            finally:
                if standard_sock:
                    print("[Streap_raw] register_keep_port_alive: Close socket...")
                    standard_sock.close()

            print(f"[Streap_raw] register_keep_port_alive: Retry port registration in {retry_interval}s... (attempt #{attempt + 1})")
            time.sleep(retry_interval)
    
    print(f"[Streap_raw] register_keep_port_alive: Starting background thread for port {listen_port}")
    thread = threading.Thread(target=_keep_alive, daemon=True, name=f"port-keep-alive-{listen_port}")
    thread.start()
    print(f"[Streap_raw] register_keep_port_alive: Thread started (name={thread.name})")
    return thread


def checksum(msg):
    """Calculates a checksum and returns computed values.

    Args:
         msg message data
    """
    if len(msg) % 2 == 1:
        msg += b'\x00'
    s = 0
    for i in range(0, len(msg), 2):
        w = struct.unpack('!H', msg[i:i+2])[0]
        s += w
    s = (s >> 16) + (s & 0xffff)
    s += (s >> 16)
    return ~s & 0xffff

def verify_tcp_checksum(packet):
    """Return True if the TCP checksum of a received IPv4 packet is valid.
    Grounded in Chapter 4 (Slide 4-43: IP datagram format) and
    Chapter 3 (Slide 3-31..3-34, 3-78: Internet checksum & TCP segment structure).
    """
    if not isinstance(packet, (bytes, bytearray)) or len(packet) < IP_HEADER_LEN + TCP_HEADER_LEN: # gói IPv4 + TCP tối thiểu 40 bytes (Slide 4-43, 3-78)
        return False

    version = (packet[0] >> 4) & 0x0F
    ihl = (packet[0] & 0x0F) * 4 # kiểm tra đúng IPv4 và độ dài IP header >= 20 bytes (Slide 4-43)
    if version != 4 or ihl < IP_HEADER_LEN or len(packet) < ihl + TCP_HEADER_LEN:
        return False

    total = struct.unpack('!H', packet[2:4])[0]
    if total < ihl + TCP_HEADER_LEN or len(packet) < total: # đảm bảo total length hợp lệ và gói không bị cắt cụt (Slide 4-43)
        return False

    if packet[9] != socket.IPPROTO_TCP: # giao thức tầng trên phải là TCP = 6 (Slide 4-43)
        return False

    tcp = packet[ihl:total]
    tcp_header_len = ((tcp[12] >> 4) & 0x0F) * 4 # kiểm tra head len của TCP >= 20 và <= len(tcp) (Slide 3-78)
    if tcp_header_len < TCP_HEADER_LEN or len(tcp) < tcp_header_len:
        return False

    pseudo = packet[12:16] + packet[16:20] + struct.pack('!BBH', 0, socket.IPPROTO_TCP, len(tcp))
    return checksum(pseudo + tcp) == 0 # kiểm tra tổng kiểm 16-bit bù 1 (Slide 3-31..3-34, 3-44)

def build_tcp_packet(src_ip, dest_ip, src_port, dst_port, seq, ack_seq, syn=0, ack=0, fin=0, window=None):
    """Stitches a structurally flawless 20-byte TCP header.

    Args:
         src_ip    Source IP address
         dest_ip   Destination IP address
         src_port  Source port
         dst_port  Destination port
         seq       Sequence number
         ack_seq   ACK for sequence
         syn=0     SYN flag
         ack=0     ACK flag
         fin=0     FIN flag
    """
    flags = (ack << 4) + (syn << 1) + fin
    offset_res = (TCP_HEADER_LEN // 4) << 4  # data offset = 5 từ (20 bytes), slide 3-78
    if window is None:
        window = DEFAULT_RCV_BUFFER            # không truyền window (vd SYN-ACK): báo buffer mặc định
    window = max(0, min(window, 0xFFFF))       # trường window của TCP dài 16 bit (slide 3-78)
    urg_ptr = 0
    draft_checksum = 0

    # Build a draft (20 byte) header with no checksum
    tcp_header_temp = struct.pack('!HHLLBBHHH',
        src_port, dst_port, seq, ack_seq,
        offset_res, flags, window, draft_checksum, urg_ptr
    )
    
    # Build addressing-header
    address_header = struct.pack('!4s4sBBH',
        socket.inet_aton(src_ip), socket.inet_aton(dest_ip),
        0, socket.IPPROTO_TCP, len(tcp_header_temp)
    )
    
    # Calculate mathematical checksum integer
    tcp_checksum = checksum(address_header+ tcp_header_temp)
    
    # Build the final TCP packet
    tcp_header = struct.pack('!HHLLBBHHH',
        src_port, dst_port, seq, ack_seq,
        offset_res, flags, window, tcp_checksum, urg_ptr
    )
    
    return tcp_header


def build_ip_header(src_ip, dest_ip, protocol, payload_len):
    """Builds a structurally flawless 20-byte IP header.

    Args:
         src_ip       Source IP address
         dest_ip      Destination IP address
         protocol     Protocol number
         payload_len  Payload length
    """
    version_ihl = (4 << 4) | (IP_HEADER_LEN // 4)  # Version 4, IHL = 5 từ (20 bytes), slide 4-43
    tos = 0
    total_len = IP_HEADER_LEN + payload_len  # IP header + payload

    # TODO: We draft with no-fragment package
    #       Full implementation must include fragment
    #       handling function
    identification = 0x1234
    flags_offset = 0 
    ttl = 64
    draft_checksum = 0
    
    # Build draft header with no checksum
    ip_header_temp = struct.pack('!BBHHHBBH4s4s',
        version_ihl, tos, total_len, identification,
        flags_offset, ttl, protocol, draft_checksum,
        socket.inet_aton(src_ip), socket.inet_aton(dest_ip)
    )
    
    # Calculate the checksum
    ip_checksum = checksum(ip_header_temp)
    
    # Build the final IP header
    ip_header = struct.pack('!BBHHHBBH4s4s',
        version_ihl, tos, total_len, identification,
        flags_offset, ttl, protocol, ip_checksum,
        socket.inet_aton(src_ip), socket.inet_aton(dest_ip)
    )
    
    return ip_header


def send_tcp_data_segment(s, src_ip, dest_ip, src_port, dst_port, seq, ack_seq, payload, window=None):
    """Assembles and transmits a single TCP segment containing data payload.

    Args:
         src_ip       Source IP address
         dest_ip      Destination IP address
         src_port     Source port
         dst_port     Destination port
         seq          Sequence number
         ack_seq      ACK for sequence
         syn          SYN flag
         ack          ACK flag
         payload      Payload

    Raises:
         ValueError   payload dài hơn MSS (slide 3-77: mỗi segment mang tối đa 1 MSS byte dữ liệu)
    """
    if len(payload) > MSS:
        raise ValueError(f"payload {len(payload)} byte vượt MSS {MSS}")

    # TODO: Hardcode for fast data pushing
    #       The setting PSH + ACK
    #       need to modify in full schema
    flags = 0x18
    offset_res = (TCP_HEADER_LEN // 4) << 4  # data offset = 5 từ (20 bytes), slide 3-78
    if window is None:
        window = DEFAULT_RCV_BUFFER            # không truyền window (vd SYN-ACK): báo buffer mặc định
    window = max(0, min(window, 0xFFFF))       # trường window của TCP dài 16 bit (slide 3-78)
    urg_ptr = 0
    draft_checksum = 0
    
    # Build draft header with no checksum
    tcp_header_temp = struct.pack('!HHLLBBHHH',
        src_port, dst_port, seq, ack_seq,
        offset_res, flags, window, draft_checksum, urg_ptr
    )
    
    tcp_len = len(tcp_header_temp) + len(payload)
    pseudo = struct.pack('!4s4sBBH',
        socket.inet_aton(src_ip), socket.inet_aton(dest_ip),
        0, socket.IPPROTO_TCP, tcp_len
    )

    # Calculate the checksum    
    tcp_checksum = checksum(pseudo + tcp_header_temp + payload)

    # Build the full TCP packet header    
    tcp_header = struct.pack('!HHLLBBHHH',
        src_port, dst_port, seq, ack_seq,
        offset_res, flags, window, tcp_checksum, urg_ptr
    )

    # Build the full IP packet header     
    ip_header = build_ip_header(src_ip, dest_ip, socket.IPPROTO_TCP, len(tcp_header) + len(payload))

    # Build the full packet header     
    full_packet = ip_header + tcp_header + payload

    # Send packet
    print(f"[Streap_raw] send_tcp_data_segment: seq={seq}, ack_seq={ack_seq}, payload_len={len(payload)}, flags=0x{flags:02x}")
    print(f"[Streap_raw] send_tcp_data_segment: TCP header seq={seq}, ack_seq={ack_seq}, flags=0x{flags:02x}")
    s.sendto(full_packet, (dest_ip, 0))
    
    return len(payload)


def send_pure_ack(s, session, ack_seq=None):
    """Gửi ACK thuần (không có data) mang window nhận hiện tại (slide 3-77/3-78: trường window; 3-94/3-95: rwnd)."""
    with session.cv:
        ack_value = session.client_seq if ack_seq is None else ack_seq
        window = session.get_rwnd()
        seq = session.server_seq
    pkt = build_tcp_packet(session.server_ip, session.client_ip, session.server_port, session.client_port, seq=seq, ack_seq=ack_value, ack=1, window=window)
    ip_header = build_ip_header(session.server_ip, session.client_ip, socket.IPPROTO_TCP, len(pkt))
    s.sendto(ip_header + pkt, (session.client_ip, 0))
    return window


def clean_expired_connections(timeout=60):
    """Background thread to clean up stale or timed-out connections.

    Args:
         timeout Time expiration for clean-up working
    """
    while True:
        time.sleep(10)
        now = time.time()
        with connections_lock:
            expired = [(k, session) for k, session in connections.items() if now - session.last_activity > timeout]
            for k, _ in expired:
                del connections[k]
        for k, session in expired:
            print(f"[Streap_raw] clean_expired_connections: Session [{k[0]}:{k[1]}] Connection timed out ({timeout}s inactivity). Remove connection.")
            with session.cv:
                if session.error is None:
                    session.error = TimeoutError(f"Connection timed out ({timeout}s inactivity)")
                session.state = "CLOSED"
                session.timer_deadline = None
                session.fast_retransmit_pending = False
                session.cv.notify_all()
            remove_packet_queue(k)


def create_raw_socket() -> socket.socket:
    """
    Create a raw socket for TCP protocol. The raw socket requires root privileges.
    It is raw with listen all packet for incoming port.
    
    Returns:
        Raw socket object
    """
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_TCP)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_HDRINCL, 1)

        # TODO: port listener need to be post-procesed later
        #       raw_socket ignore the transport protocol deatails

        print("[Streap_raw] Create raw socket binding for 0.0.0.0 listening")
        return sock
    except PermissionError:
        print("Error: Root privileges required (sudo).")
        sys.exit(1)
    except OSError as e:
        print(f"Error creating raw socket: {e}")
        sys.exit(1)


def get_interface_ip(interface_name: str = None) -> str:
    """
    Get the IPv4 address of a network interface.
    
    Args:
        interface_name: Network interface name (e.g., 'enp0s8', 'eth0', 'en0')
                        If None, tries to find the default route interface.
    
    Returns:
        IPv4 address string
    """
    try:
        if interface_name:
            addrs = netifaces.ifaddresses(interface_name)
            if netifaces.AF_INET in addrs:
                return addrs[netifaces.AF_INET][0]['addr']
        else:
            # Try to get default route interface
            gateways = netifaces.gateways()
            default_gateway = gateways.get('default', {}).get(netifaces.AF_INET)
            if default_gateway:
                iface = default_gateway[1]
                addrs = netifaces.ifaddresses(iface)
                if netifaces.AF_INET in addrs:
                    return addrs[netifaces.AF_INET][0]['addr']
    except Exception:
        pass
    
    # Fallback: try to get any non-loopback IP
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def accept(s: socket.socket, listen_ip: str, listen_port: int, interface_name: str = None) -> conn_struct:
    """
    Accept a new connection by performing the 3-way handshake using raw sockets.
    Returns a conn_struct tuple for the established connection.
    Handshakes are serialized to ensure only one 3-way handshake is processed at a time.
    
    Args:
        s: Raw socket
        listen_ip: Server IP to listen on (e.g., '0.0.0.0')
        listen_port: Server port to listen on
        interface_name: Network interface name for sending packets (optional)
    
    Returns:
        conn_struct: Established connection information
    """
    # Start packet dispatcher for this port
    start_packet_dispatcher(s, listen_port)
    
    # Get actual source IP for sending packets
    if listen_ip == "0.0.0.0":
        send_ip = get_interface_ip(interface_name)
        print(f"[Streap_raw] accept: listen_ip=0.0.0.0, using send_ip={send_ip} for outgoing packets")
    else:
        send_ip = listen_ip
    
    print(f"[Streap_raw] accept: Waiting for incoming connections on {listen_ip}:{listen_port} (send_ip={send_ip})...")
    try:
        while True:
            # Get packet from dispatcher queue (for SYN packets)
            syn_q = get_packet_queue(_SYN_KEY)
            try:
                packet, addr = syn_q.get(timeout=1.0)
                print("[Streap_raw] accept: Got packet from SYN queue")
            except queue.Empty:
                continue

            if not verify_tcp_checksum(packet):
                continue
            ihl = (packet[0] & 0x0F) * 4
            total = struct.unpack('!H', packet[2:4])[0]
            tcp_packet = packet[ihl:total]

            # Unpack the received TCP header
            tcph = struct.unpack('!HHLLBBHHH', tcp_packet[:TCP_HEADER_LEN])
            src_port, dest_port, pkt_seq, pkt_ack, flags = (
                tcph[0],
                tcph[1],
                tcph[2],
                tcph[3],
                tcph[5],
            )

            # Bypass non-listen port
            if dest_port != listen_port:
                continue

            syn_flag = (flags & 0x02) >> 1
            ack_flag = (flags & 0x10) >> 4
            fin_flag = (flags & 0x01)
            rst_flag = (flags & 0x04) >> 2
            if rst_flag or fin_flag:
                continue

            # Build client_key from client IP and client port
            client_ip = socket.inet_ntoa(packet[12:16])
            client_port = src_port
            client_key = (client_ip, client_port)
            print(f"\n[Streap_raw] accept: Receiv packet from Client ({client_ip}:{client_port}) (Seq={pkt_seq}, SYN={syn_flag}, ACK={ack_flag})")

            # Create queue for each connection associated 
            # with tupple client_key=(client_ip, client_port)
            q = get_packet_queue(client_key)
            print(f"[Streap_raw] accept: Createet per-connection queue for {client_key}")
            with connections_lock:
                session = connections.get(client_key)   # None nếu chưa có handshake nào cho client này

                        
            # Perform 3 handshake step
            # STEP 1: Obtain client SYN 
            if syn_flag == 1 and ack_flag == 0:
                print(f"\nHandshake1: Received SYN from Client ({client_ip}:{client_port}) (Seq={pkt_seq})")

                # Quick duplicate handshake check (fast, no heavy operations)
                with handshake_lock:
                    if handshake_in_progress.get(client_key, False):
                        print(f"[Streap_raw] accept: Handshake already in progress for {client_ip}:{client_port}, dropping SYN")
                        continue
                    handshake_in_progress[client_key] = True

                # STEP 2: Reply SYN-ACK immediately
                # ISN của server: sinh mới cho từng connection (slide 3-101), dùng lại đúng giá trị này cho SYN-ACK gửi lại.
                # client_seq không random: lấy từ SYN của peer, ACK của SYN = pkt_seq + 1.
                server_seq = generate_initial_sequence()
                next_ack = (pkt_seq + 1) & M32
                syn_ack_packet = build_tcp_packet(send_ip, client_ip, listen_port, client_port,
                                                  seq=server_seq, ack_seq=next_ack, syn=1, ack=1)
                ip_header = build_ip_header(send_ip, client_ip, socket.IPPROTO_TCP, len(syn_ack_packet))
                full_packet = ip_header + syn_ack_packet

                # Send SYN-ACK packet
                print(f"[Streap_raw] accept: Sending SYN-ACK to {client_ip}:{client_port} from {send_ip}:{listen_port}")
                print(f"[Streap_raw] accept: SYN-ACK packet size: {len(full_packet)} bytes (IP={len(ip_header)}, TCP={len(syn_ack_packet)})")
                bytes_sent = s.sendto(full_packet, (client_ip, 0))
                print(f"Handshake2: Sent SYN-ACK to Client (Seq={server_seq}, Ack={next_ack}, bytes_sent={bytes_sent})")

                # Register connection to the associated queue for each connection associated 
                # with tupple client_key=(client_ip, client_port)
                with connections_lock:
                    connections[client_key] = conn_struct(
                        client_ip=client_ip,
                        client_port=client_port,
                        server_ip=send_ip,  # Use actual sending IP
                        server_port=listen_port,
                        state="SYN_RCVD",
                        server_seq=server_seq,
                        client_seq=next_ack,
                        expected_final_ack=(server_seq + 1) & M32,
                        last_activity=time.time()
                    )
                    session = connections[client_key]

                # STEP 3: Wait for client FIN-ACK
                # The final ACK will arrive on the per-connection queue, not the SYN queue
                syn_rto = INITIAL_RTO
                syn_retries = 0
                syn_deadline = time.monotonic() + syn_rto
                while syn_retries <= MAX_RETRIES:
                    left = syn_deadline - time.monotonic()
                    if left <= 0:
                        if syn_retries >= MAX_RETRIES:
                            break
                        syn_retries += 1
                        s.sendto(full_packet, (client_ip, 0))
                        print(f"[Streap_raw] accept: Retransmitted SYN-ACK to {client_ip}:{client_port} (attempt {syn_retries})")
                        syn_rto = min(syn_rto * 2, MAX_RTO)
                        syn_deadline = time.monotonic() + syn_rto
                        continue
                    try:
                        packet, addr = q.get(timeout=min(left, 0.5))
                        print(f"[Streap_raw] accept: Got packet from per-connection queue for {client_ip}:{client_port}")
                    except queue.Empty:
                        continue
                    
                    if not verify_tcp_checksum(packet):
                        continue
                    ihl = (packet[0] & 0x0F) * 4
                    total = struct.unpack('!H', packet[2:4])[0]
                    tcp_packet = packet[ihl:total]

                    tcph = struct.unpack('!HHLLBBHHH', tcp_packet[:TCP_HEADER_LEN])
                    src_port, dest_port, pkt_seq, pkt_ack, flags = (
                        tcph[0],
                        tcph[1],
                        tcph[2],
                        tcph[3],
                        tcph[5],
                    )
                    if dest_port != listen_port or src_port != client_port or socket.inet_ntoa(packet[12:16]) != client_ip:
                        continue
                    
                    syn_flag = (flags & 0x02) >> 1
                    ack_flag = (flags & 0x10) >> 4
                    fin_flag = (flags & 0x01)
                    rst_flag = (flags & 0x04) >> 2
                    print(f"[Streap_raw] accept: Received packet in handshake wait - SYN={syn_flag}, ACK={ack_flag}, Seq={pkt_seq}, Ack={pkt_ack}")

                    if rst_flag:
                        break
                    if fin_flag:
                        continue
                    if syn_flag == 1 and ack_flag == 0 and pkt_seq == ((session.client_seq - 1) & M32):
                        s.sendto(full_packet, (client_ip, 0))
                        continue
                    
                    if syn_flag == 0 and ack_flag == 1 and pkt_ack == session.expected_final_ack and pkt_seq == session.client_seq:
                        print(f"[Streap_raw] accept: handshake3 Received FIN-ACK from Client (Seq={pkt_seq}, Ack={pkt_ack})")
                        tcp_header_len = ((tcp_packet[12] >> 4) & 0x0F) * 4
                        app_payload = tcp_packet[tcp_header_len:]
                        with connections_lock:
                            if session.state != "SYN_RCVD":
                                print(f"[Streap_raw] accept: Non handshake state for {client_ip}:{client_port}")
                                break
                            with session.cv:
                                session.state = "ESTABLISHED"
                                session.server_seq = pkt_ack
                                session.send_base = pkt_ack
                                session.last_ack_window = tcph[6] # slide 78, 88 chapter 3: trường window trong TCP header đã đc kiểm tra, hỗ trợ khởi tạo state để nhận diện duplicate ACK
                                session.peer_rwnd = tcph[6]   # flow control (slide 3-95): window ban đầu từ ACK cuối bắt tay
                                session.client_seq = (pkt_seq + len(app_payload)) & M32
                                if len(app_payload) > 0:
                                    session.recv_buffer.extend(app_payload)
                                session.last_activity = time.time()
                        
                        if len(app_payload) > 0:
                            ack_packet = build_tcp_packet(send_ip, client_ip, listen_port, client_port, seq=session.server_seq, ack_seq=session.client_seq, ack=1, window=session.get_rwnd())
                            ip_header = build_ip_header(send_ip, client_ip, socket.IPPROTO_TCP, len(ack_packet))
                            s.sendto(ip_header + ack_packet, (client_ip, 0))
                        with handshake_lock:
                            handshake_in_progress[client_key] = False
                        
                        print(f"[Streap_raw] Etablished handshak with connection: ({client_ip}:{client_port}) ESTABLISHED")
                        session.worker_thread = "INIT"
                        run_conn_recv(s, session)
                        return session
                    
                print(f"[Streap_raw] Handshake timeout for {client_ip}:{client_port}")
                with handshake_lock:
                    handshake_in_progress[client_key] = False
                remove_packet_queue(client_key)
                with connections_lock:
                    connections.pop(client_key, None)
                continue
                
            if session is not None and session.state == "SYN_RCVD" and syn_flag == 0 and ack_flag == 1 and pkt_ack == session.expected_final_ack and pkt_seq == session.client_seq:
                print(f"[Streap_raw] accept: handshake3 received Final ACK from Client on SYN queue (Seq={pkt_seq}, Ack={pkt_ack})")
                print(f"[Streap_raw] accept: Fallback - got final ACK on SYN queue for {client_ip}:{client_port}")
                tcp_header_len = ((tcp_packet[12] >> 4) & 0x0F) * 4
                app_payload = tcp_packet[tcp_header_len:]

                with connections_lock:
                    if session.state != "SYN_RCVD":
                        print(f"[Streap_raw] accept: Non handshake state for {client_ip}:{client_port}")
                        continue
                    with session.cv:
                        session.state = "ESTABLISHED"
                        session.server_seq = pkt_ack
                        session.send_base = pkt_ack
                        session.last_ack_window = tcph[6]
                        session.peer_rwnd = tcph[6]   # flow control (slide 3-95): window ban đầu từ ACK cuối bắt tay
                        session.client_seq = (pkt_seq + len(app_payload)) & M32
                        if len(app_payload) > 0:
                            session.recv_buffer.extend(app_payload)
                        session.last_activity = time.time()
                    
                if len(app_payload) > 0:
                    ack_packet = build_tcp_packet(send_ip, client_ip, listen_port, client_port, seq=session.server_seq, ack_seq=session.client_seq, ack=1, window=session.get_rwnd())
                    ip_header = build_ip_header(send_ip, client_ip, socket.IPPROTO_TCP, len(ack_packet))
                    s.sendto(ip_header + ack_packet, (client_ip, 0))
                    
                with handshake_lock:
                    handshake_in_progress[client_key] = False
                print(f"[Streap_raw] Etablished handshak with connection: ({client_ip}:{client_port}) ESTABLISHED")
                session.worker_thread = "INIT"
                run_conn_recv(s, session)
                return session
                            
    except KeyboardInterrupt:
        print("\n[-] Server stopped.")
        # Clear handshake flags on interrupt
        with handshake_lock:
            handshake_in_progress.clear()
        raise


def run_conn_recv(s: socket.socket, session: conn_struct) -> bytes:
    """
    Receive data on an established connection using raw sockets.
    This function handles incoming packets for a specific connection by reading
    from the packet dispatcher's per-connection queue.
    
    Args:
        s: raw socket
        conn_info: conn_struct tuple for the connection
    
    Returns:
        bytes: The received data payload, or empty bytes if connection closed
    """
    """
    Gặp ACK: gọi on_ack cho sender (3-80, 3-84)
    Gặp data: kiểm tra thứ tự, lưu vào session.recv_buffer (3-90, 3-91)
    Gặp FIN/RST: cập nhật peer_eof/error (3-104)
    """
    client_ip = session.client_ip
    client_port = session.client_port
    listen_ip = session.server_ip
    listen_port = session.server_port
    client_key = (client_ip, client_port)
    
    # Get the packet queue for this connection from the dispatcher
    packet_queue = get_packet_queue(client_key)
    
    def _recv_worker():
        print(f"[Streap_raw] run_conn_recv: Starting receive loop for {client_ip}:{client_port} (waiting for data...)")
    
        try:
            while True:
                with session.cv:
                    if session.state == "CLOSED" or session.error is not None:
                        break
            
            # Get packet from the dispatcher queue instead of reading directly from socket
                try:
                    packet, addr = packet_queue.get(timeout=0.5)
                except queue.Empty:
                    continue

                if not verify_tcp_checksum(packet):
                    continue
                ihl = (packet[0] & 0x0F) * 4
                total = struct.unpack('!H', packet[2:4])[0]
                tcp_packet = packet[ihl:total]

                # Unpack the received TCP header
                tcph = struct.unpack('!HHLLBBHHH', tcp_packet[:TCP_HEADER_LEN])
                src_port, dest_port, pkt_seq, pkt_ack, flags, window = (
                    tcph[0],
                    tcph[1],
                    tcph[2],
                    tcph[3],
                    tcph[5],
                    tcph[6],
                )
                tcp_header_len = ((tcp_packet[12] >> 4) & 0x0F) * 4
                app_payload = tcp_packet[tcp_header_len:]
                has_data = len(app_payload) > 0

                # Bypass non-listen port
                if dest_port != listen_port:
                    continue

                # Check if this packet is for our connection
                if src_port != client_port:
                    continue
                
                if socket.inet_ntoa(packet[12:16]) != client_ip:
                    continue
                
                syn_flag = (flags & 0x02) >> 1
                ack_flag = (flags & 0x10) >> 4
                psh_flag = (flags & 0x08) >> 3
                fin_flag = (flags & 0x01)
                rst_flag = (flags & 0x04) >> 2

                print(f"[Streap_raw] run_conn_recv: Received packet from {client_ip}:{client_port} (SYN={syn_flag}, ACK={ack_flag}, PSH={psh_flag}, FIN={fin_flag}, RST={rst_flag}, Seq={pkt_seq}, Ack={pkt_ack})")
                # Handle RST (connection reset)
                if rst_flag:
                    print(f"[Streap_raw] Received RST from {client_ip}:{client_port}")
                    with session.cv:
                        session.error = ConnectionResetError("Connection reset by peer")
                        session.state = "CLOSED"
                        session.timer_deadline = None
                        session.fast_retransmit_pending = False
                        session.cv.notify_all()
                    with connections_lock:
                        connections.pop(client_key, None)
                    remove_packet_queue(client_key)
                    return 

                with session.cv:
                    if session.last_ack_window is None:
                        session.last_ack_window = window
                    session.last_activity = time.time()

                # Xử lý ACK cho mọi segment có cờ ACK hợp lệ (3-80)
                # quy ước: gọi on_ack() ở ngoài khóa session.cv để on_ack() tự lấy session.cv bên trong
                if ack_flag and not syn_flag:
                    segment = TcpSegment(
                        seq=pkt_seq,
                        ack=pkt_ack,
                        flags=flags,
                        payload=app_payload,
                        window=window,
                    )
                    on_ack(session, segment, time.monotonic())
                
                

                # Handle data payload (PSH + ACK) or (ACK with data) - Fast path ACK
                # Some clients may not set PSH flag for small requests
                
                
                if (psh_flag and ack_flag) or (ack_flag and has_data and not syn_flag and not rst_flag):
                    # Dynamically look up header length to bypass any incoming TCP Options
                    
                    app_payload = tcp_packet[tcp_header_len:]
                    
                    if len(app_payload) > 0:
                        with session.cv:
                            session_closed = session.state == "CLOSED" or session.error is not None
                            accepting_data = (not session.peer_eof) and session.state in ("ESTABLISHED", "FIN_WAIT_1", "FIN_WAIT_2")
                        if session_closed:
                            print(f"[Streap_raw] run_conn_recv: session closed, drop {len(app_payload)}B seq={pkt_seq}, no ACK")
                        elif not accepting_data:
                            if not fin_flag:
                                send_pure_ack(s, session)   # dup ACK mang window hiện tại
                        else:
                            print(f"[Streap_raw] Received {len(app_payload)} bytes of data from {client_ip}:{client_port}")
                            print(f"[Streap_raw] Received payload: {app_payload[:100]}...")

                            # Order check (slide 3-79, 3-85): in_order/partial_overlap -> ghi vào stream, gap -> đệm, duplicate -> dup ACK
                            kind = classify_segment(session.client_seq, pkt_seq, len(app_payload))
                            if kind == "partial_overlap":
                                overlap_bytes = -seq_diff(pkt_seq, session.client_seq) # số byte đầu bị trùng
                                app_payload = app_payload[overlap_bytes:]
                                print(f"[Streap_raw] run_conn_recv: partial_overlap seq={pkt_seq}, trimmed {overlap_bytes}B, kept {len(app_payload)}B")
                            if kind in ("in_order", "partial_overlap"):
                                # flow control (slide 3-94): từ chối byte không vừa buffer nhận (ACK với ack cũ, window hiện tại)
                                # trạng thái được kiểm tra lại trong lúc ghi; ACK gửi ngoài khóa
                                outcome = commit_in_order_payload(session, app_payload)
                                if outcome == "no_room":
                                    print(f"[Streap_raw] run_conn_recv: no room in receive buffer (rwnd={session.get_rwnd()}), not accepted")
                                    send_pure_ack(s, session)
                                elif outcome == "accepted":
                                    window = send_pure_ack(s, session)   # ACK sau khi lưu để window quảng bá đã tính các byte vừa nhận (slide 3-94/3-95)
                                    print(f"[Streap_raw] Sent ACK for data (Ack={session.client_seq}, window={window})")
                            elif kind == "gap":
                                outcome = buffer_out_of_order(session, pkt_seq, app_payload)
                                print(f"[Streap_raw] run_conn_recv: gap seq={pkt_seq}, expected={session.client_seq} -> {outcome}, dup ACK")
                                if outcome != "closed":
                                    send_pure_ack(s, session)   # dup ACK mang window hiện tại, ack vẫn là client_seq (slide 3-85)
                            else:
                                print(f"[Streap_raw] run_conn_recv: {kind} seq={pkt_seq}, expected={session.client_seq} -> dup ACK")
                                send_pure_ack(s, session)   # dup ACK mang window hiện tại
                # Handle FIN (connection close)
                if fin_flag:
                    fin_seq = (pkt_seq + len(tcp_packet[tcp_header_len:])) & M32
                    print(f"[Streap_raw] Received FIN from {client_ip}:{client_port} (fin_seq={fin_seq})")
                    with session.cv:
                        if session.peer_eof:
                            fin_ack = session.client_seq
                        elif seq_diff(fin_seq, session.client_seq) == 0:
                            fin_ack = (session.client_seq + 1) & M32
                            session.client_seq = fin_ack
                            session.peer_eof = True
                            if session.state == "ESTABLISHED":
                                session.state = "CLOSE_WAIT"
                            elif session.state == "FIN_WAIT_1":
                                if seq_diff(session.send_base, session.server_seq) >= 0:
                                    session.state = "TIMED_WAIT"
                                else:
                                    session.state = "CLOSING"
                            elif session.state == "FIN_WAIT_2":
                                session.state = "TIMED_WAIT"
                            session.last_activity = time.time()
                            session.cv.notify_all()
                        else:
                            fin_ack = session.client_seq
                        ack_seq_to_send = session.server_seq
                    ack_packet = build_tcp_packet(listen_ip, client_ip, listen_port, client_port, seq=ack_seq_to_send, ack_seq=fin_ack, ack=1, window=session.get_rwnd())
                    ip_header = build_ip_header(listen_ip, client_ip, socket.IPPROTO_TCP, len(ack_packet))
                    s.sendto(ip_header + ack_packet, (client_ip, 0))
        except Exception as e:
            print(f"[Streap_raw] Error in _recv_worker: {e}")
            with session.cv:
                if session.error is None:
                    session.error = e
                session.cv.notify_all()
        finally:
            with session.cv:
                session.out_of_order.clear()   # worker thoát khi CLOSED/RST/error: bỏ các segment đang đệm
    with session.cv:
        start_only = (session.worker_thread == "INIT")
        if start_only or session.worker_thread is None or not session.worker_thread.is_alive():
            session.worker_thread = threading.Thread(target=_recv_worker, daemon=True, name=f"recv-worker-{client_ip}:{client_port}")
            session.worker_thread.start()
        if start_only:
            return b""
    try:
        with session.cv:
            while len(session.recv_buffer) == 0 and not session.peer_eof and session.error is None and session.state != "CLOSED":
                session.cv.wait(timeout=0.5)
            if len(session.recv_buffer) > 0:
                data = bytes(session.recv_buffer)
                session.recv_buffer.clear()
                return data
            return b""

    except KeyboardInterrupt:
        print("\n[Streap_raw] Receive loop interrupted.")
        return b""
    except Exception as e:
        print(f"[Streap_raw] Error in run_conn_recv: {e}")
        return b""

def wait_for_ack(s, conn, target=None, need=None):
    """Chờ ACK của peer và gửi lại segment bị mất (slide 3-84, 3-88, 3-146).

    Trả về (last_byte_acked, all_acked).
    last_byte_acked = byte cuối cùng peer đã ACK = SendBase - 1 (slide 3-146).
    target: sequence ngay sau byte cuối của lần gửi, trả về all_acked = True khi SendBase tới target.
            None = chỉ kiểm tra timeout/fast retransmit một lượt rồi trả về.
    need: nếu có, trả về ngay khi send_budget(conn) >= need, tức window đã mở đủ chỗ cho `need` byte (slide 3-95).
    Gửi lại segment CŨ NHẤT chưa được ACK khi:
      - timer RTO hết hạn (RTO nhân đôi sau mỗi lần), hoặc
      - on_ack đánh dấu fast_retransmit_pending (3 duplicate ACK, hoặc partial ACK trong recovery).
    Bỏ cuộc sau MAX_RETRIES lần gửi lại liên tiếp mà không có tiến triển.
    """
    poll_only = target is None   # True: chỉ kiểm tra timeout/fast retransmit một lượt

    def retransmit_oldest(reason):
        record = conn.unacked[0]
        seg_seq = record.seq            # seq đầu của phần dữ liệu còn chờ ACK
        seg_chunk = record.payload
        
        sent_at = time.monotonic()

        send_tcp_data_segment(
            s, conn.server_ip, conn.client_ip,
            conn.server_port, conn.client_port,
            seq=seg_seq, ack_seq=conn.client_seq, payload=seg_chunk, window=conn.get_rwnd()
        )
        record.last_sent_at = sent_at   # slide 81 chapter 3: record retransmit sẽ bị loại khỏi phép lấy mẫu RTT
        record.retransmitted = True
        conn.last_activity = time.time()
        conn.timer_deadline = sent_at + conn.rtt.rto # slide 84, 146 chapter 3
        print(f"[Streap_raw] wait_for_ack: RETRANSMIT seq={seg_seq} ({len(seg_chunk)} bytes), "
              f"reason: {reason}, RTO={rto*1000:.0f} ms, attempt {retries}")

    with conn.cv:
        while True:
            last_byte_acked = (conn.send_base - 1) & M32
            if conn.error is not None:
                return last_byte_acked, False
            if not poll_only:
                if seq_diff(conn.send_base, target) >= 0:
                    return last_byte_acked, True
            if conn.state == "CLOSED":
                raise ConnectionError("Connection đã đóng trước khi hoàn tất gửi")
            if need is not None and send_budget(conn) >= need:
                return last_byte_acked, False      # flow control (slide 3-95): window đã mở, caller có thể gửi thêm `need` byte
            if not conn.unacked:
                if poll_only:
                    return last_byte_acked, True
                raise RuntimeError("Chưa đạt mốc ACK nhưng buffer gửi đã rỗng")
            if conn.timer_deadline is None:
                raise RuntimeError("Có dữ liệu ACK nhưng chưa có timer")

            rto = conn.rtt.rto
            retries = conn.retry_count
            deadline = conn.timer_deadline
            left = deadline - time.monotonic()

            # slide 84, 146 chapter 3
            if left <= 0:                            # RTO expired
                # phần xử lý timeout
                if retries >= MAX_RETRIES:
                    print(f"[Streap_raw] wait_for_ack: GIVE UP after {retries} retransmissions, last_byte_acked={last_byte_acked}")
                    conn.error = TimeoutError("Đã hết số lần gửi lại cho phép")
                    conn.timer_deadline = None
                    conn.fast_retransmit_pending = False
                    conn.cv.notify_all()
                    return last_byte_acked, False
                retries += 1
                conn.retry_count = retries
                conn.dup_ack_count = 0
                conn.fast_retransmit_pending = False
                if conn.peer_rwnd > 0:          # probe zero-window bị mất không phải dấu hiệu nghẽn mạng
                    flight_size = seq_diff(conn.server_seq, conn.send_base)
                    conn.congestion.on_timeout(flight_size, conn.server_seq)   # slide 3-125: timeout -> cwnd = 1 MSS
                    log_congestion(conn, "RTO")

                rto = min(rto * 2, MAX_RTO)          # next wait is twice as long (exponential backoff)
                conn.rtt.rto = rto
                retransmit_oldest("RTO expired")     # RTO trong log là khoảng chờ mới
                if poll_only:
                    return last_byte_acked, False
                continue
            # slide 88 chapter 3
            # trách nhiệm xử lý ACK đã được chuyển sang hàm on_ack()
            if conn.fast_retransmit_pending:
                conn.fast_retransmit_pending = False
                retransmit_oldest("fast retransmit (3 duplicate ACK hoặc partial ACK)")
                if poll_only:
                    return last_byte_acked, False
                continue
            if poll_only:
                return last_byte_acked, False
            conn.cv.wait(timeout=left)
            
def run_conn_send(s: socket.socket, conn_info: conn_struct, payload: bytes) -> int:
    """
    Send data on an established connection using raw sockets.
    
    Args:
        s: Raw socket
        conn_info: conn_struct tuple for the connection
        payload: Bytes payload to send
    
    Returns:
        int: Number of bytes sent, or -1 on error
    """
    client_ip = conn_info.client_ip
    client_port = conn_info.client_port
    client_key = (client_ip, client_port)
    listen_ip = conn_info.server_ip
    listen_port = conn_info.server_port
    
    with connections_lock:
        if client_key not in connections:
            print(f"[Streap_raw] run_conn_send Connection not found for {client_ip}:{client_port}")
            return -1
        session = connections[client_key]
    
    total = 0

    try:
        # slide 103, 104 chapter 3: CLOSE_WAIT vẫn cho phép gửi
        with session.cv:
            if session.error is not None:
                return -1
            if session.state not in ("ESTABLISHED", "CLOSE_WAIT"):
                raise ConnectionError("Trạng thái connection không cho phép gửi dữ liệu mới")

        # server_seq dùng để biểu diễn sequence dành cho byte dữ liệu mới tiếp theo (chapter 3 tương ứng với NextSeqNum)
        offset = 0
        while offset < len(payload):
            wait_for_ack(s, session) # kiểm tra timeout/fast retransmit giữa các segment (Reliability, giữ nguyên).
            with session.cv:
                if session.error is not None:
                    return -1
                if session.state not in ("ESTABLISHED", "CLOSE_WAIT"):
                    raise ConnectionError("Chiều gửi bắt đầu đóng")

                # flow control (slide 3-94, 3-95): không để quá peer_rwnd byte đang bay
                in_flight = seq_diff(session.server_seq, session.send_base)
                budget = send_budget(session)
                want = min(MSS, len(payload) - offset)      # slide 77 chapter 3: chia theo MSS
                if budget >= want:
                    n = want
                elif in_flight == 0:
                    n = max(budget, 1)   # không có gì đang bay: gửi phần vừa chỗ, hoặc 1 byte thăm dò khi window = 0 (ngoài slide)
                else:
                    n = 0                # window đầy: chờ ACK / window update

                if n > 0:
                    chunk = payload[offset:offset + n]
                    # slide 78, 79 chapter 3: seq đánh số byte đầu trong segment
                    segment_seq = session.server_seq
                    sent_at = time.monotonic()

                    send_tcp_data_segment(
                        s, listen_ip, client_ip, listen_port, client_port,
                        seq=segment_seq, ack_seq=session.client_seq, payload=chunk, window=session.get_rwnd()
                    )

                    session.unacked.append(OutstandingSegment(seq=segment_seq, payload=chunk, first_sent_at=sent_at, last_sent_at=sent_at)) # slide 79, 146 chapter 3: giữ dữ liệu chưa ACK để có thể gửi lại
                    session.server_seq = (segment_seq + len(chunk)) & M32    # slide 146 chapter 3: NextSeqNum = NextSeqNum + length(data)
                    session.last_activity = time.time()
                    if session.timer_deadline is None:
                        session.timer_deadline = sent_at + session.rtt.rto  # slide 84, 146 chapter 3: khởi động timer nếu chưa chạy

            if n == 0:
                # vẫn có RTO / fast retransmit khi chờ; trả về khi window đủ chỗ cho `want` byte
                wait_for_ack(s, session, target=session.server_seq, need=want)
                continue
            offset += n
            total += n

        with session.cv:
            target_seq = session.server_seq # ACK phải tiến đến mốc này để xác nhận hết lần gửi
        print(f"[Streap_raw] run_conn_send Sent {total} bytes in segments to {client_ip}:{client_port}")
        last_byte_acked, all_acked = wait_for_ack(s, session, target=target_seq)

        with session.cv:
            print(f"[Streap_raw] run_conn_send ACK {'COMPLETE' if all_acked else 'INCOMPLETE'}: LastByteAcked={last_byte_acked}, LastByteSent={(target_seq - 1) & M32}, {len(session.unacked)} unacked segments")
        if not all_acked:
            print("[Streap_raw] run_conn_send FAILED: client did not ACK all data")
            return -1            # không lùi server_seq khi chưa được ACK toàn bộ

        return total

    except Exception as e:
        with session.cv:
            if session.error is None:
                session.error = e
            session.timer_deadline = None
            session.fast_retransmit_pending = False
            session.cv.notify_all()

        print(f"[Streap_raw] run_conn_send Error in run_conn_send: {e}")
        return -1


def close_connection(s: socket.socket, conn_info: conn_struct):
    """ Đóng kết nối TCP theo đúng FSM trong slide 3-103, 3-104:
    - Nếu đang CLOSE_WAIT: gửi FIN -> sang LAST_ACK -> chờ ACK(fin_seq + 1) -> CLOSED
    - Nếu đang ESTABLISHED: gửi FIN -> sang FIN_WAIT_1 -> chờ ACK(fin_seq + 1) (FIN_WAIT2) và chờ FIN từ peer -> gửi ACK -> TIMED_WAIT -> CLOSED """
    client_ip = conn_info.client_ip
    client_port = conn_info.client_port
    client_key = (client_ip, client_port)
    listen_ip = conn_info.server_ip
    listen_port = conn_info.server_port

    with connections_lock:
        session = connections.get(client_key)
    if session is None:
        remove_packet_queue(client_key)
        return
    
    already_closed = False
    
    with session.cv:
        if session.state == "CLOSED" or session.error is not None:
            already_closed = True
        else:
            if session.unacked or session.send_base != session.server_seq:
                raise RuntimeError("Cần hoàn tất dữ liệu đang chờ ACK trước khi bắt đầu FIN")
            fin_seq = session.server_seq
            expected_fin_ack = (fin_seq + 1) & M32
            session.server_seq = expected_fin_ack
            if session.state == "CLOSE_WAIT":
                session.state = "LAST_ACK"
            else:
                session.state = "FIN_WAIT_1"
    if already_closed:
        with connections_lock:
            connections.pop(client_key, None)
        remove_packet_queue(client_key)
        return
            
    with session.cv:
        need_init_worker = (session.worker_thread is None or not session.worker_thread.is_alive())
        if need_init_worker:
            session.worker_thread = "INIT"
    if need_init_worker:
        run_conn_recv(s, session)
    
    rto = session.rtt.rto
    retries = 0
    tw_deadline = None

    def send_fin():
        with session.cv:
            cur_ack = session.client_seq
        fin_pkt = build_tcp_packet(listen_ip, client_ip, listen_port, client_port, seq=fin_seq, ack_seq=cur_ack, ack=1, fin=1, window=session.get_rwnd())
        ip_hdr = build_ip_header(listen_ip, client_ip, socket.IPPROTO_TCP, len(fin_pkt))
        s.sendto(ip_hdr + fin_pkt, (client_ip, 0))
        print(f"[Streap_raw] close_connection: Sent FIN (Seq={fin_seq}, Ack={cur_ack}, state={session.state})")
    
    try:
        send_fin()
        deadline = time.monotonic() + rto

        with session.cv:
            while True:
                if session.error is not None or session.state == "CLOSED":
                    break
                fin_acked = seq_diff(session.send_base, expected_fin_ack) >= 0
                if fin_acked:
                    if session.state == "LAST_ACK":
                        session.state = "CLOSED"
                        break
                    elif session.state == "FIN_WAIT_1":
                        session.state = "TIMED_WAIT" if session.peer_eof else "FIN_WAIT_2"
                    elif session.state == "CLOSING":
                        session.state = "TIMED_WAIT"
                if session.state == "TIME_WAIT" or (fin_acked and session.peer_eof):
                    session.state = "TIMED_WAIT"
                    if tw_deadline is None:
                        tw_deadline = time.monotonic() + session.rtt.rto
                    tw_left = tw_deadline - time.monotonic()
                    if tw_left <= 0:
                        session.state = "CLOSED"
                        break
                    session.cv.wait(timeout=min(tw_left, 0.5))
                    continue
                left = deadline - time.monotonic()
                if left <= 0:
                    if not fin_acked:
                        if retries >= MAX_RETRIES:
                            session.error = TimeoutError("Handshake đóng kết nối (FIN) vượt quá số lần thử lại")
                            break
                        retries += 1
                        rto = min(rto * 2, MAX_RTO)
                        session.rtt.rto = rto
                        deadline = time.monotonic() + rto
                        session.cv.release()
                        try:
                            send_fin()
                        finally:
                            session.cv.acquire()
                        continue
                    else:
                        if retries >= MAX_RETRIES:
                            break
                        retries += 1
                        deadline = time.monotonic() + rto
                        continue
                    
                session.cv.wait(timeout=min(left, 0.5))
    except Exception as e:
        print(f"[Streap_raw] Error in close_connection: {e}")
        with session.cv:
            if session.error is None:
                session.error = e
    finally:
        with session.cv:
            session.state = "CLOSED"
            session.timer_deadline = None
            session.fast_retransmit_pending = False
            session.cv.notify_all()
        with connections_lock:
            connections.pop(client_key, None)
        remove_packet_queue(client_key)

def close_all_connections():
    """Close all connections and clean up."""
    with connections_lock:
        items = list(connections.items())
        connections.clear()
    for k, session in items:
        with session.cv:
            if session.error is None:
                session.error = ConnectionError("Connection closed")
            session.state = "CLOSED"
            session.timer_deadline = None
            session.fast_retransmit_pending = False
            session.cv.notify_all()
        remove_packet_queue(k)