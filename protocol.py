"""
protocol.py - non-blocking UART reception and 16-byte frame synchronisation.

Frame layout from the STM32 (16 bytes, fixed length):

    offset  size  field
    0       2     AA AA      sync header
    2       4     CAN ID     uint32, LITTLE endian
    6       1     DLC        0..8
    7       1     TYPE       frame type byte from the STM32 (passed through)
    8       8     PAYLOAD    CAN data (multi-byte signals are big endian)

Synchronisation rules:
  * Scan for AA AA. Anything before it is noise and is discarded byte by byte.
  * A candidate frame is accepted ONLY if the two bytes right after it are also
    AA AA (the next frame's header). Otherwise skip one byte and rescan, which
    recovers from partial / misaligned frames.
  * A frame with DLC > 8 is discarded.

Buffering: one pre-allocated bytearray with head/tail indices. Parsing walks
indices; nothing is sliced per frame. The handler receives (buf, offset) so the
decoder reads the payload in place with ustruct.unpack_from. The small unparsed
remainder is moved to the front only occasionally (compaction).
"""

from machine import UART

from util import log, TAG_UART

# --- UART settings (spec: UART2, 115200 8N1) ---
UART_PORT = UART.UART2
UART_BAUD = 115200
UART_DATA_BITS = 8
UART_PARITY_NONE = 0
UART_STOP_BITS = 1
UART_FLOW_NONE = 0

# --- Frame format ---
SYNC_BYTE = 0xAA
SYNC_LEN = 2
FRAME_LEN = 16
OFF_CAN_ID = 2
OFF_DLC = 6
OFF_TYPE = 7
OFF_PAYLOAD = 8
MAX_DLC = 8
# Bytes needed before a frame can be judged: the frame + next frame's header.
CONFIRM_LEN = FRAME_LEN + SYNC_LEN

# --- Buffer sizing ---
# 115200 baud ~= 11.5 kB/s ~= 230 B per 20 ms tick, so these leave big margin.
RX_BUF_SIZE = 2048
MAX_READ_PER_POLL = 1024
MAX_FRAMES_PER_POLL = 64            # bounds the work done per loop tick
COMPACT_THRESHOLD = RX_BUF_SIZE // 2


class FrameReceiver:
    def __init__(self):
        self._uart = UART(UART_PORT, UART_BAUD, UART_DATA_BITS,
                          UART_PARITY_NONE, UART_STOP_BITS, UART_FLOW_NONE)
        self._buf = bytearray(RX_BUF_SIZE)
        self._mv = memoryview(self._buf)
        self._head = 0      # first unparsed byte
        self._tail = 0      # one past the last received byte
        # Counters (reported periodically, never per frame)
        self.frames_ok = 0
        self.frames_bad = 0
        self.bytes_discarded = 0
        self.resyncs = 0
        self.overflows = 0
        self.handler_errors = 0
        log(TAG_UART, "UART2 open %d 8N1" % UART_BAUD)

    # ------------------------------------------------------------------ input
    def _fill(self):
        """Move whatever the UART driver has buffered into our buffer. Never waits."""
        try:
            avail = self._uart.any()
        except Exception:
            return 0
        if avail <= 0:
            return 0

        space = RX_BUF_SIZE - self._tail
        if space < avail and self._head:
            self._compact(True)
            space = RX_BUF_SIZE - self._tail
        if space <= 0:
            # Buffer full of unparseable bytes: drop it all and start clean.
            self.overflows += 1
            self.bytes_discarded += self._tail - self._head
            self._head = self._tail = 0
            space = RX_BUF_SIZE

        want = min(avail, space, MAX_READ_PER_POLL)
        try:
            data = self._uart.read(want)
        except Exception as e:
            log(TAG_UART, "read error: %s" % e)
            return 0
        if not data:
            return 0
        n = len(data)
        self._buf[self._tail:self._tail + n] = data
        self._tail += n
        return n

    def _compact(self, force=False):
        """Move the (small) unparsed remainder to the start of the buffer."""
        h = self._head
        if h == 0:
            return
        rem = self._tail - h
        if rem == 0:
            self._head = self._tail = 0     # common case: free, no copy
        elif force or h >= COMPACT_THRESHOLD:
            self._buf[0:rem] = bytes(self._mv[h:self._tail])
            self._head = 0
            self._tail = rem

    # ---------------------------------------------------------------- parsing
    def poll(self, on_frame):
        """Read UART, resync on AA AA, and call
        on_frame(can_id, dlc, frame_type, buf, payload_offset) per valid frame.
        Returns the number of frames delivered this call."""
        self._fill()
        buf = self._buf
        h = self._head
        t = self._tail
        delivered = 0

        while t - h >= CONFIRM_LEN and delivered < MAX_FRAMES_PER_POLL:
            # 1. Look for the sync header.
            if buf[h] != SYNC_BYTE or buf[h + 1] != SYNC_BYTE:
                h += 1
                self.bytes_discarded += 1
                continue

            # 2. Confirm the NEXT frame also starts with AA AA.
            nxt = h + FRAME_LEN
            if buf[nxt] != SYNC_BYTE or buf[nxt + 1] != SYNC_BYTE:
                # False header (noise or a partial frame): slide by one byte.
                h += 1
                self.bytes_discarded += 1
                self.resyncs += 1
                continue

            # 3. Sanity-check the frame contents.
            dlc = buf[h + OFF_DLC]
            if dlc > MAX_DLC:
                h += FRAME_LEN          # aligned, so skip the whole frame
                self.frames_bad += 1
                continue

            can_id = (buf[h + OFF_CAN_ID]
                      | (buf[h + OFF_CAN_ID + 1] << 8)
                      | (buf[h + OFF_CAN_ID + 2] << 16)
                      | (buf[h + OFF_CAN_ID + 3] << 24))
            try:
                on_frame(can_id, dlc, buf[h + OFF_TYPE], buf, h + OFF_PAYLOAD)
            except Exception:
                self.handler_errors += 1    # a decode bug must not stop reception
            h += FRAME_LEN
            self.frames_ok += 1
            delivered += 1

        self._head = h
        self._compact()
        return delivered

    def stats(self):
        return "ok=%d bad=%d discarded=%dB resync=%d overflow=%d handler_err=%d" % (
            self.frames_ok, self.frames_bad, self.bytes_discarded,
            self.resyncs, self.overflows, self.handler_errors)
