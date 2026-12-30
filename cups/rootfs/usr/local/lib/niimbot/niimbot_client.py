"""Lightweight NIIMBOT B1 & D110 RFCOMM protocol client.

Framing format:
    [0x55, 0x55] [CMD] [LEN] [DATA...] [XOR_CHECKSUM] [0xAA, 0xAA]

Uses an already-connected AF_BLUETOOTH / BTPROTO_RFCOMM socket owned by the
caller so the spooler can manage timeouts, hci0 auto-healing, and teardown.
"""

from __future__ import annotations

import socket
import struct
import time

MODEL_SPECS: dict[str, dict] = {
    "b1": {
        "name": "NIIMBOT B1",
        "max_width": 384,
        "density": 3,
        "min_density": 1,
        "max_density": 5,
        "label_type": 1,
        "protocol": "b1",
        "queue": "NIIMBOT_B1",
        "printer_type": "niimbot_b1",
    },
    "d110": {
        "name": "NIIMBOT D110",
        "max_width": 96,
        "density": 2,
        "min_density": 1,
        "max_density": 3,
        "label_type": 1,
        "protocol": "d110",
        "queue": "NIIMBOT_D110",
        "printer_type": "niimbot_d110",
    },
}

# Standard NIIMBOT command opcodes
CMD_START_PRINT = 0x01
CMD_START_PAGE_PRINT = 0x03
CMD_SET_DIMENSION = 0x13
CMD_SET_QUANTITY = 0x15
CMD_ALLOW_PRINT_CLEAR = 0x20
CMD_SET_LABEL_DENSITY = 0x21
CMD_SET_LABEL_TYPE = 0x23
CMD_PRINT_EMPTY_ROW = 0x84
CMD_PRINT_BITMAP_ROW = 0x85
CMD_GET_PRINT_STATUS = 0xA3
CMD_END_PAGE_PRINT = 0xE3
CMD_END_PRINT = 0xF3

IO_TIMEOUT_S = 5.0


class NiimbotPacket:
    """Encodes and decodes 0x55 0x55 ... 0xAA 0xAA NIIMBOT packets."""

    def __init__(self, pkt_type: int, data: bytes = b"") -> None:
        self.pkt_type = pkt_type & 0xFF
        self.data = bytes(data)

    def checksum(self) -> int:
        cs = self.pkt_type ^ len(self.data)
        for b in self.data:
            cs ^= b
        return cs & 0xFF

    def to_bytes(self) -> bytes:
        return (
            b"\x55\x55"
            + bytes((self.pkt_type, len(self.data)))
            + self.data
            + bytes((self.checksum(),))
            + b"\xaa\xaa"
        )

    @classmethod
    def parse_from_buffer(cls, buf: bytes) -> tuple[NiimbotPacket | None, bytes]:
        """Parse the first valid frame from buf; return (packet, remaining_bytes)."""
        data = buf
        while True:
            start = data.find(b"\x55\x55")
            if start < 0:
                return None, b""
            if start > 0:
                data = data[start:]
            if len(data) < 7:
                return None, data
            pkt_type = data[2]
            length = data[3]
            total = 4 + length + 3
            if len(data) < total:
                return None, data
            payload = data[4:4 + length]
            recv_cs = data[4 + length]
            tail = data[5 + length:total]
            pkt = cls(pkt_type, payload)
            if tail == b"\xaa\xaa" and recv_cs == pkt.checksum():
                return pkt, data[total:]
            data = data[2:]

    def __repr__(self) -> str:
        return f"NiimbotPacket(type=0x{self.pkt_type:02X}, data={self.data.hex()})"


def prepare_monochrome_image(img, model: str, rotation: int = 0):
    """Convert any PIL Image to a 1-bit monochrome bitmap sized to model width.

    - Composites RGBA/LA/palette-with-transparency onto solid white (#FFFFFF).
    - Applies explicit clockwise rotation (90/180/270), or auto-rotates narrow
      landscape labels when rotation == 0.
    - Thresholds cleanly at L < 180 = black (0 in PIL '1' mode), else white (255).
    """
    from PIL import Image

    spec = MODEL_SPECS[model.lower()]
    max_width = int(spec["max_width"])

    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        gray = bg.convert("L")
    else:
        gray = img.convert("L")

    rot = int(rotation or 0) % 360
    if rot in (90, 180, 270):
        # PIL rotate() is counter-clockwise; negate for clockwise degrees.
        gray = gray.rotate(-rot, expand=True, fillcolor=255)
    elif gray.width > max_width and gray.height <= max_width:
        # Auto-rotate landscape labels for narrow printheads (e.g. D110 40x12mm).
        gray = gray.rotate(90, expand=True, fillcolor=255)

    if gray.width > max_width:
        scale = max_width / float(gray.width)
        new_h = max(1, int(round(gray.height * scale)))
        resampling = getattr(Image, "Resampling", Image).LANCZOS
        gray = gray.resize((max_width, new_h), resampling)

    canvas = Image.new("L", (max_width, gray.height), 255)
    offset_x = (max_width - gray.width) // 2
    canvas.paste(gray, (offset_x, 0))

    mono = canvas.point(lambda p: 0 if p < 180 else 255, mode="1")
    return mono


def compute_black_pixel_pct(mono_img) -> float:
    """Return percentage (0.0 - 100.0) of black pixels (value 0) in a 1-bit image."""
    img = mono_img if mono_img.mode == "1" else mono_img.convert("1")
    total = img.width * img.height
    if total <= 0:
        return 0.0
    hist = img.histogram()
    black = hist[0] if hist else 0
    return round((black * 100.0) / float(total), 2)


def _split_popcounts(row_bytes: bytes) -> tuple[int, int, int]:
    """Compute the 3-part black-pixel counts expected by NIIMBOT 0x85 packets."""
    length = len(row_bytes)
    part = max(1, length // 3)
    c1 = sum(b.bit_count() for b in row_bytes[:part])
    c2 = sum(b.bit_count() for b in row_bytes[part:2 * part])
    c3 = sum(b.bit_count() for b in row_bytes[2 * part:])
    return min(255, c1), min(255, c2), min(255, c3)


def encode_image_packets(img) -> list[NiimbotPacket]:
    """Encode a PIL Image (width multiple of 8) into 0x84/0x85 row packets.

    Inverts polarity via ImageOps.invert so black pixels become 1-bits (burn dot)
    and white pixels become 0-bits, packed MSB-first with real 3-part popcounts.
    """
    from PIL import ImageOps

    inverted = ImageOps.invert(img.convert("L")).convert("1")
    width, height = inverted.size
    if width % 8 != 0:
        raise ValueError(f"Image width must be a multiple of 8, got {width}")

    raw = inverted.tobytes()
    row_byte_len = width // 8
    packets: list[NiimbotPacket] = []

    for y in range(height):
        start = y * row_byte_len
        row_bytes = raw[start:start + row_byte_len]
        c1, c2, c3 = _split_popcounts(row_bytes)
        if c1 == 0 and c2 == 0 and c3 == 0:
            header = struct.pack(">HB", y, 1)
            packets.append(NiimbotPacket(CMD_PRINT_EMPTY_ROW, header))
        else:
            header = struct.pack(">H3BB", y, c1, c2, c3, 1)
            packets.append(NiimbotPacket(CMD_PRINT_BITMAP_ROW, header + row_bytes))

    return packets


class NiimbotRFCOMMClient:
    """Synchronous NIIMBOT B1/D110 client over a caller-owned RFCOMM socket."""

    def __init__(
        self,
        sock: socket.socket,
        model: str = "b1",
        log_fn=None,
        io_timeout: float = IO_TIMEOUT_S,
    ) -> None:
        model_key = model.lower()
        if model_key not in MODEL_SPECS:
            raise ValueError(f"Unsupported NIIMBOT model: {model}")
        self.sock = sock
        self.model = model_key
        self.spec = MODEL_SPECS[model_key]
        self.protocol = str(self.spec.get("protocol") or model_key)
        self._log_fn = log_fn
        self.io_timeout = float(io_timeout)
        self._recv_buf = b""
        self.bytes_sent = 0
        self.last_black_pixel_pct = 0.0
        self.last_step = "init"
        self.rows_sent = 0
        self.rows_total = 0
        # Enforce strict read/write timeout immediately so recv()/send() never hang.
        self._enforce_timeout()

    def _log(self, msg: str) -> None:
        if self._log_fn is not None:
            self._log_fn(msg)

    def _enforce_timeout(self, timeout: float | None = None) -> None:
        t = self.io_timeout if timeout is None else max(0.05, min(self.io_timeout, float(timeout)))
        try:
            self.sock.settimeout(t)
        except OSError:
            pass

    def _send_raw(self, data: bytes) -> None:
        self._enforce_timeout()
        view = memoryview(data)
        offset = 0
        while offset < len(data):
            written = self.sock.send(view[offset:])
            if written == 0:
                raise ConnectionResetError("Bluetooth RFCOMM socket closed by printer")
            offset += written
            self.bytes_sent += written

    def _drain_rx(self) -> None:
        """Drain any pending printer ACK/flow-control bytes without blocking."""
        try:
            self.sock.settimeout(0.0)
            for _ in range(8):
                try:
                    chunk = self.sock.recv(1024)
                except (BlockingIOError, TimeoutError, socket.timeout):
                    break
                if not chunk:
                    break
                # Keep buffer bounded
                self._recv_buf = (self._recv_buf + chunk)[-2048:]
        except OSError:
            pass
        finally:
            self._enforce_timeout()

    def transceive(
        self,
        pkt: NiimbotPacket,
        response_offset: int = 1,
        timeout: float = 3.0,
        step: str | None = None,
    ) -> NiimbotPacket | None:
        if step:
            self.last_step = step
        step_label = step or f"cmd_0x{pkt.pkt_type:02X}"
        expected_type = (pkt.pkt_type + response_offset) & 0xFF
        bounded_timeout = max(0.1, min(self.io_timeout, float(timeout)))
        self._send_raw(pkt.to_bytes())

        deadline = time.monotonic() + bounded_timeout
        try:
            while time.monotonic() < deadline:
                parsed, self._recv_buf = NiimbotPacket.parse_from_buffer(self._recv_buf)
                if parsed is not None:
                    if parsed.pkt_type == expected_type or parsed.pkt_type == 0xDB:
                        return parsed
                    continue
                remaining = max(0.05, deadline - time.monotonic())
                self._enforce_timeout(remaining)
                try:
                    chunk = self.sock.recv(1024)
                except (TimeoutError, socket.timeout):
                    if step_label != "get_print_status":
                        self._log(
                            f"NIIMBOT [{self.model}] ACK timeout at step={step_label} "
                            f"(cmd=0x{pkt.pkt_type:02X}, rows_sent={self.rows_sent}/{self.rows_total}, "
                            f"timeout={bounded_timeout:.1f}s); continuing."
                        )
                    return None
                if not chunk:
                    return None
                self._recv_buf += chunk
        finally:
            self._enforce_timeout()
        if step_label != "get_print_status":
            self._log(
                f"NIIMBOT [{self.model}] no ACK at step={step_label} "
                f"(cmd=0x{pkt.pkt_type:02X}, rows_sent={self.rows_sent}/{self.rows_total}); continuing."
            )
        return None

    def set_label_density(self, density: int) -> NiimbotPacket | None:
        lo = int(self.spec.get("min_density", 1))
        hi = int(self.spec.get("max_density", 5))
        clamped = max(lo, min(hi, int(density)))
        return self.transceive(
            NiimbotPacket(CMD_SET_LABEL_DENSITY, bytes((clamped,))),
            step="set_label_density",
        )

    def set_label_type(self, label_type: int) -> NiimbotPacket | None:
        return self.transceive(
            NiimbotPacket(CMD_SET_LABEL_TYPE, bytes((label_type & 0xFF,))),
            step="set_label_type",
        )

    def allow_print_clear(self) -> NiimbotPacket | None:
        return self.transceive(
            NiimbotPacket(CMD_ALLOW_PRINT_CLEAR, b"\x01"),
            step="allow_print_clear",
        )

    def start_print(self, total_pages: int = 1) -> NiimbotPacket | None:
        if self.protocol == "b1":
            # NIIMBOT B1 newer firmware expects 7-byte PrintStart:
            # [totalPages(2), 0x00, 0x00, 0x00, 0x00, pageColor(1)=0]
            payload = struct.pack(">H4BB", max(1, total_pages), 0, 0, 0, 0, 0)
            return self.transceive(NiimbotPacket(CMD_START_PRINT, payload), step="start_print")
        # NIIMBOT D110 expects 1-byte PrintStart: 0x01
        return self.transceive(NiimbotPacket(CMD_START_PRINT, b"\x01"), step="start_print")

    def start_page_print(self) -> NiimbotPacket | None:
        return self.transceive(
            NiimbotPacket(CMD_START_PAGE_PRINT, b"\x01"),
            step="start_page_print",
        )

    def set_dimension(self, height: int, width: int, copies: int = 1) -> NiimbotPacket | None:
        if self.protocol == "b1":
            # NIIMBOT B1 expects 6-byte SetPageSize: [height(2), width(2), copies(2)]
            payload = struct.pack(">HHH", height, width, max(1, copies))
            return self.transceive(NiimbotPacket(CMD_SET_DIMENSION, payload), step="set_dimension")
        # NIIMBOT D110 expects 4-byte SetPageSize: [height(2), width(2)]
        payload = struct.pack(">HH", height, width)
        return self.transceive(NiimbotPacket(CMD_SET_DIMENSION, payload), step="set_dimension")

    def set_quantity(self, quantity: int = 1) -> NiimbotPacket | None:
        payload = struct.pack(">H", max(1, quantity))
        return self.transceive(NiimbotPacket(CMD_SET_QUANTITY, payload), step="set_quantity")

    def end_page_print(self) -> NiimbotPacket | None:
        return self.transceive(
            NiimbotPacket(CMD_END_PAGE_PRINT, b"\x01"),
            step="end_page_print",
        )

    def get_print_status(self) -> NiimbotPacket | None:
        return self.transceive(
            NiimbotPacket(CMD_GET_PRINT_STATUS, b"\x01"),
            response_offset=0x10,
            timeout=1.5,
            step="get_print_status",
        )

    def end_print(self) -> NiimbotPacket | None:
        return self.transceive(
            NiimbotPacket(CMD_END_PRINT, b"\x01"),
            timeout=2.0,
            step="end_print",
        )

    def print_image(self, img, density: int | None = None, quantity: int = 1) -> int:
        # Ensure exact model width & 1-bit monochrome (preserving pre-rotated PNGs)
        mono = prepare_monochrome_image(img, self.model, rotation=0)
        self.last_black_pixel_pct = compute_black_pixel_pct(mono)

        label_type = int(self.spec["label_type"])
        use_density = int(density if density is not None else self.spec["density"])
        packets = encode_image_packets(mono)
        self.rows_sent = 0
        self.rows_total = len(packets)

        if self.protocol == "b1":
            # NIIMBOT B1 sequence (384px max, density 1-5, 7B start_print, 6B set_dimension)
            self.set_label_density(use_density)
            self.set_label_type(label_type)
            self.start_print(total_pages=1)
            self.start_page_print()
            self.set_dimension(mono.height, mono.width, copies=quantity)
        else:
            # NIIMBOT D110 sequence (96px max, density 1-3, 1B start_print, allow_print_clear,
            # 4B set_dimension, explicit set_quantity)
            self.set_label_type(label_type)
            self.set_label_density(use_density)
            self.start_print(total_pages=1)
            self.allow_print_clear()
            self.start_page_print()
            self.set_dimension(mono.height, mono.width, copies=quantity)
            self.set_quantity(quantity)

        self.last_step = "rows_sent"
        for idx, pkt in enumerate(packets):
            self._send_raw(pkt.to_bytes())
            self.rows_sent = idx + 1
            if (idx + 1) % 16 == 0:
                self._drain_rx()
                time.sleep(0.002)
        self._drain_rx()

        self.end_page_print()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            resp = self.get_print_status()
            if resp is None:
                break
            # In_PrintStatus (0xB3): [page_hi, page_lo, progress_pct, ...]
            if len(resp.data) >= 3 and resp.data[2] >= 100:
                break
            time.sleep(0.25)
        self.end_print()
        self.last_step = "complete"
        return self.bytes_sent
