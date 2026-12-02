"""
TCP CUBIC congestion control, bản tối giản theo slide 3-120..3-127 chapter 3.

Sender chỉ cần đọc một giá trị: `cwnd` (bytes).
- Slow start: cwnd += 1 MSS mỗi ACK (slide 3-123)
- Congestion avoidance: cwnd tiến về W_cubic(t) = C*(t - K)^3 + W_max (slide 3-126, 3-127),
  không chậm hơn AIMD +1 MSS mỗi RTT (slide 3-120)
- Mất gói: ssthresh = BETA * flight; 3 dup ACK -> cwnd = ssthresh, RTO -> cwnd = 1 MSS (slide 3-121, 3-125)
- Partial ACK trong recovery: gửi lại lỗ kế tiếp thay vì chờ RTO (NewReno, RFC 6582).
  Không "thổi phồng" cwnd bằng dup ACK như slide 3-125: recovery chỉ gửi lại, không gửi dữ liệu mới.
"""

SEQ_SPACE = 1 << 32


def seq_before(seq, other):
    """seq đứng trước other trong không gian sequence 32 bit (có xử lý wraparound)."""
    return 0 < (other - seq) % SEQ_SPACE < SEQ_SPACE // 2


class CubicCongestionControl:
    C = 0.4                   # độ dốc hàm cubic (segment / s^3)
    BETA = 0.7                # CUBIC giảm còn 70% thay vì 50% như Reno (slide 3-121)
    INITIAL_SSTHRESH = 65536  # slide 3-125: ssthresh ban đầu = 64 KB

    def __init__(self, mss):
        self.mss = mss
        self.cwnd = float(mss)                       # slide 3-123: cwnd ban đầu = 1 MSS
        self.ssthresh = float(self.INITIAL_SSTHRESH)
        self.recover = None      # NextSeqNum lúc phát hiện mất gói, None = không ở recovery
        self.w_max = 0.0         # cửa sổ (segment) lúc mất gói gần nhất (slide 3-126)
        self.k = 0.0             # thời gian (s) để W_cubic quay lại W_max (slide 3-127)
        self.epoch_start = None  # lúc bắt đầu congestion avoidance hiện tại

    @property
    def phase(self):
        """Trạng thái FSM ở slide 3-125, chỉ dùng để log."""
        if self.recover is not None:
            return "RECOVERY"
        return "SLOW_START" if self.cwnd < self.ssthresh else "CONGESTION_AVOIDANCE"

    def on_new_ack(self, acked_bytes, ack_seq, now):
        """Trả về True nếu là partial ACK: cần gửi lại lỗ kế tiếp."""
        if self.recover is not None:
            if seq_before(ack_seq, self.recover):
                return True
            self.cwnd = min(self.cwnd, self.ssthresh)    # slide 3-125: thoát recovery, cwnd = ssthresh
            self.recover = None
            return False

        if self.cwnd < self.ssthresh:
            self.cwnd += min(acked_bytes, self.mss)      # slide 3-123: slow start
            return False

        window = self.cwnd / self.mss
        if self.epoch_start is None:
            self.epoch_start = now
            self.w_max = max(self.w_max, window)
            self.k = ((self.w_max - window) / self.C) ** (1 / 3)
        elapsed = now - self.epoch_start
        target = self.C * (elapsed - self.k) ** 3 + self.w_max
        growth = max(target - window, 1.0)               # không chậm hơn AIMD: +1 MSS mỗi RTT (slide 3-120)
        self.cwnd += self.mss * growth / window          # chia đều phần tăng cho các ACK trong một RTT
        return False

    def on_duplicate_ack(self, dup_ack_count, flight_size, next_seq):
        """Trả về True nếu cần fast retransmit ngay (slide 3-88, 3-121)."""
        if self.recover is not None or dup_ack_count != 3:
            return False
        self._reduce_on_loss(flight_size, next_seq)
        self.cwnd = self.ssthresh                        # slide 3-121: TCP Reno giảm cửa sổ theo hệ số nhân
        return True

    def on_timeout(self, flight_size, next_seq):
        """RTO hết hạn (slide 3-125): cwnd = 1 MSS, các lỗ còn lại sửa qua partial ACK."""
        self._reduce_on_loss(flight_size, next_seq)
        self.cwnd = float(self.mss)

    def on_idle(self):
        """Đã ACK hết dữ liệu: epoch kế tiếp bắt đầu lại, không tính thời gian rảnh vào t."""
        self.epoch_start = None

    def _reduce_on_loss(self, flight_size, next_seq):
        self.w_max = self.cwnd / self.mss
        self.ssthresh = max(2.0 * self.mss, flight_size * self.BETA)
        self.recover = next_seq
        self.epoch_start = None
"""
TCP CUBIC congestion control, bản tối giản theo slide 3-120..3-127 chapter 3.

Sender chỉ cần đọc một giá trị: `cwnd` (bytes).
- Slow start: cwnd += 1 MSS mỗi ACK (slide 3-123)
- Congestion avoidance: cwnd tiến về W_cubic(t) = C*(t - K)^3 + W_max (slide 3-126, 3-127),
  không chậm hơn AIMD +1 MSS mỗi RTT (slide 3-120)
- Mất gói: ssthresh = BETA * flight; 3 dup ACK -> cwnd = ssthresh, RTO -> cwnd = 1 MSS (slide 3-121, 3-125)
- Partial ACK trong recovery: gửi lại lỗ kế tiếp thay vì chờ RTO (NewReno, RFC 6582).
  Không "thổi phồng" cwnd bằng dup ACK như slide 3-125: recovery chỉ gửi lại, không gửi dữ liệu mới.
"""

SEQ_SPACE = 1 << 32


def seq_before(seq, other):
    """seq đứng trước other trong không gian sequence 32 bit (có xử lý wraparound)."""
    return 0 < (other - seq) % SEQ_SPACE < SEQ_SPACE // 2


class CubicCongestionControl:
    C = 0.4                   # độ dốc hàm cubic (segment / s^3)
    BETA = 0.7                # CUBIC giảm còn 70% thay vì 50% như Reno (slide 3-121)
    INITIAL_SSTHRESH = 65536  # slide 3-125: ssthresh ban đầu = 64 KB

    def __init__(self, mss):
        self.mss = mss
        self.cwnd = float(mss)                       # slide 3-123: cwnd ban đầu = 1 MSS
        self.ssthresh = float(self.INITIAL_SSTHRESH)
        self.recover = None      # NextSeqNum lúc phát hiện mất gói, None = không ở recovery
        self.w_max = 0.0         # cửa sổ (segment) lúc mất gói gần nhất (slide 3-126)
        self.k = 0.0             # thời gian (s) để W_cubic quay lại W_max (slide 3-127)
        self.epoch_start = None  # lúc bắt đầu congestion avoidance hiện tại

    @property
    def phase(self):
        """Trạng thái FSM ở slide 3-125, chỉ dùng để log."""
        if self.recover is not None:
            return "RECOVERY"
        return "SLOW_START" if self.cwnd < self.ssthresh else "CONGESTION_AVOIDANCE"

    def on_new_ack(self, acked_bytes, ack_seq, now):
        """Trả về True nếu là partial ACK: cần gửi lại lỗ kế tiếp."""
        if self.recover is not None:
            if seq_before(ack_seq, self.recover):
                return True
            self.cwnd = min(self.cwnd, self.ssthresh)    # slide 3-125: thoát recovery, cwnd = ssthresh
            self.recover = None
            return False

        if self.cwnd < self.ssthresh:
            self.cwnd += min(acked_bytes, self.mss)      # slide 3-123: slow start
            return False

        window = self.cwnd / self.mss
        if self.epoch_start is None:
            self.epoch_start = now
            self.w_max = max(self.w_max, window)
            self.k = ((self.w_max - window) / self.C) ** (1 / 3)
        elapsed = now - self.epoch_start
        target = self.C * (elapsed - self.k) ** 3 + self.w_max
        growth = max(target - window, 1.0)               # không chậm hơn AIMD: +1 MSS mỗi RTT (slide 3-120)
        self.cwnd += self.mss * growth / window          # chia đều phần tăng cho các ACK trong một RTT
        return False

    def on_duplicate_ack(self, dup_ack_count, flight_size, next_seq):
        """Trả về True nếu cần fast retransmit ngay (slide 3-88, 3-121)."""
        if self.recover is not None or dup_ack_count != 3:
            return False
        self._reduce_on_loss(flight_size, next_seq)
        self.cwnd = self.ssthresh                        # slide 3-121: TCP Reno giảm cửa sổ theo hệ số nhân
        return True

    def on_timeout(self, flight_size, next_seq):
        """RTO hết hạn (slide 3-125): cwnd = 1 MSS, các lỗ còn lại sửa qua partial ACK."""
        self._reduce_on_loss(flight_size, next_seq)
        self.cwnd = float(self.mss)

    def on_idle(self):
        """Đã ACK hết dữ liệu: epoch kế tiếp bắt đầu lại, không tính thời gian rảnh vào t."""
        self.epoch_start = None

    def _reduce_on_loss(self, flight_size, next_seq):
        self.w_max = self.cwnd / self.mss
        self.ssthresh = max(2.0 * self.mss, flight_size * self.BETA)
        self.recover = next_seq
        self.epoch_start = None
"""
TCP CUBIC congestion control, bản tối giản theo slide 3-120..3-127 chapter 3.

Sender chỉ cần đọc một giá trị: `cwnd` (bytes).
- Slow start: cwnd += 1 MSS mỗi ACK (slide 3-123)
- Congestion avoidance: cwnd tiến về W_cubic(t) = C*(t - K)^3 + W_max (slide 3-126, 3-127),
  không chậm hơn AIMD +1 MSS mỗi RTT (slide 3-120)
- Mất gói: ssthresh = BETA * flight; 3 dup ACK -> cwnd = ssthresh, RTO -> cwnd = 1 MSS (slide 3-121, 3-125)
- Partial ACK trong recovery: gửi lại lỗ kế tiếp thay vì chờ RTO (NewReno, RFC 6582).
  Không "thổi phồng" cwnd bằng dup ACK như slide 3-125: recovery chỉ gửi lại, không gửi dữ liệu mới.
"""

SEQ_SPACE = 1 << 32


def seq_before(seq, other):
    """seq đứng trước other trong không gian sequence 32 bit (có xử lý wraparound)."""
    return 0 < (other - seq) % SEQ_SPACE < SEQ_SPACE // 2


class CubicCongestionControl:
    C = 0.4                   # độ dốc hàm cubic (segment / s^3)
    BETA = 0.7                # CUBIC giảm còn 70% thay vì 50% như Reno (slide 3-121)
    INITIAL_SSTHRESH = 65536  # slide 3-125: ssthresh ban đầu = 64 KB

    def __init__(self, mss):
        self.mss = mss
        self.cwnd = float(mss)                       # slide 3-123: cwnd ban đầu = 1 MSS
        self.ssthresh = float(self.INITIAL_SSTHRESH)
        self.recover = None      # NextSeqNum lúc phát hiện mất gói, None = không ở recovery
        self.w_max = 0.0         # cửa sổ (segment) lúc mất gói gần nhất (slide 3-126)
        self.k = 0.0             # thời gian (s) để W_cubic quay lại W_max (slide 3-127)
        self.epoch_start = None  # lúc bắt đầu congestion avoidance hiện tại

    @property
    def phase(self):
        """Trạng thái FSM ở slide 3-125, chỉ dùng để log."""
        if self.recover is not None:
            return "RECOVERY"
        return "SLOW_START" if self.cwnd < self.ssthresh else "CONGESTION_AVOIDANCE"

    def on_new_ack(self, acked_bytes, ack_seq, now):
        """Trả về True nếu là partial ACK: cần gửi lại lỗ kế tiếp."""
        if self.recover is not None:
            if seq_before(ack_seq, self.recover):
                return True
            self.cwnd = min(self.cwnd, self.ssthresh)    # slide 3-125: thoát recovery, cwnd = ssthresh
            self.recover = None
            return False

        if self.cwnd < self.ssthresh:
            self.cwnd += min(acked_bytes, self.mss)      # slide 3-123: slow start
            return False

        window = self.cwnd / self.mss
        if self.epoch_start is None:
            self.epoch_start = now
            self.w_max = max(self.w_max, window)
            self.k = ((self.w_max - window) / self.C) ** (1 / 3)
        elapsed = now - self.epoch_start
        target = self.C * (elapsed - self.k) ** 3 + self.w_max
        growth = max(target - window, 1.0)               # không chậm hơn AIMD: +1 MSS mỗi RTT (slide 3-120)
        self.cwnd += self.mss * growth / window          # chia đều phần tăng cho các ACK trong một RTT
        return False

    def on_duplicate_ack(self, dup_ack_count, flight_size, next_seq):
        """Trả về True nếu cần fast retransmit ngay (slide 3-88, 3-121)."""
        if self.recover is not None or dup_ack_count != 3:
            return False
        self._reduce_on_loss(flight_size, next_seq)
        self.cwnd = self.ssthresh                        # slide 3-121: TCP Reno giảm cửa sổ theo hệ số nhân
        return True

    def on_timeout(self, flight_size, next_seq):
        """RTO hết hạn (slide 3-125): cwnd = 1 MSS, các lỗ còn lại sửa qua partial ACK."""
        self._reduce_on_loss(flight_size, next_seq)
        self.cwnd = float(self.mss)

    def on_idle(self):
        """Đã ACK hết dữ liệu: epoch kế tiếp bắt đầu lại, không tính thời gian rảnh vào t."""
        self.epoch_start = None

    def _reduce_on_loss(self, flight_size, next_seq):
        self.w_max = self.cwnd / self.mss
        self.ssthresh = max(2.0 * self.mss, flight_size * self.BETA)
        self.recover = next_seq
        self.epoch_start = None
