"""Lightweight NIIMBOT B1 & D110 RFCOMM and BLE GATT protocol client.

Framing format:
    [0x55, 0x55] [CMD] [LEN] [DATA...] [XOR_CHECKSUM] [0xAA, 0xAA]

RFCOMM uses an already-connected AF_BLUETOOTH / BTPROTO_RFCOMM socket owned by
the caller so the spooler can manage timeouts, hci0 auto-healing, and teardown.
NiimbotBLEClient provides an automatic BLE GATT fallback (via bleak) for D110
units that do not respond over Classic RFCOMM.
"""

from __future__ import annotations

import asyncio
import os
import socket
import struct
import subprocess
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

# Exact 203 dpi printable canvas dimensions (width_px across head, height_px along feed)
PAPER_SIZE_PX: dict[str, tuple[int, int]] = {
    "Label50x30": (384, 240),
    "Label40x30": (320, 240),
    "Label50x50": (384, 400),
    "Label50x80": (384, 640),
    "Label40x20": (320, 160),
    "Label30x20": (240, 160),
    "Label12x40": (96, 296),
    "Label12x30": (96, 220),
    "Label15x30": (96, 220),
    "Label12x22": (96, 160),
    "Label40x12": (96, 296),
    "Label30x12": (96, 220),
}
_PAPER_SIZE_PX_LOWER: dict[str, tuple[int, int]] = {k.lower(): v for k, v in PAPER_SIZE_PX.items()}

DEFAULT_PAPER_SIZE: dict[str, str] = {
    "b1": "Label50x30",
    "d110": "Label12x40",
}

# Standard NIIMBOT command opcodes
CMD_START_PRINT = 0x01
CMD_START_PAGE_PRINT = 0x03
CMD_SET_DIMENSION = 0x13
CMD_SET_QUANTITY = 0x15
CMD_ALLOW_PRINT_CLEAR = 0x20
CMD_SET_LABEL_DENSITY = 0x21
CMD_SET_LABEL_TYPE = 0x23
CMD_GET_INFO = 0x40
CMD_PRINT_EMPTY_ROW = 0x84
CMD_PRINT_BITMAP_ROW = 0x85
CMD_GET_PRINT_STATUS = 0xA3
CMD_HEARTBEAT = 0xDC
CMD_END_PAGE_PRINT = 0xE3
CMD_END_PRINT = 0xF3

# NIIMBOT BLE GATT identifiers
NIIMBOT_BLE_SERVICE_UUID = "e7810a71-73ae-499d-8c15-faa9aef0c3f2"
NIIMBOT_BLE_CHAR_UUID = "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f"
HOST_DBUS_SOCKET = "/run/dbus/system_bus_socket"
HOST_DBUS_ADDRESS = f"unix:path={HOST_DBUS_SOCKET}"

VALID_DITHER_MODES = ("auto", "dither", "threshold")
IO_TIMEOUT_S = 5.0


def resolve_canvas_size(model: str, paper_size: str | None = None) -> tuple[int, int]:
    """Return exact (width_px, height_px) at 203 dpi for the given model and paper size."""
    model_key = model.lower()
    spec = MODEL_SPECS[model_key]
    max_width = int(spec["max_width"])

    dims: tuple[int, int] | None = None
    if paper_size:
        dims = _PAPER_SIZE_PX_LOWER.get(str(paper_size).strip().lower())
    if dims is None:
        default_key = DEFAULT_PAPER_SIZE.get(model_key, "Label50x30")
        dims = PAPER_SIZE_PX.get(default_key, (max_width, 240))

    width_px = min(int(dims[0]), max_width)
    # Round down to a multiple of 8 for byte-packed thermal rows.
    width_px = max(8, (width_px // 8) * 8)
    height_px = max(8, int(dims[1]))
    return width_px, height_px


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


def resolve_dither_mode(gray_img, dither_mode: str = "auto") -> str:
    """Resolve effective 1-bit conversion mode ('dither' or 'threshold').

    In 'auto' mode, detects photos/continuous-tone images when more than 5% of
    grayscale pixels fall in midtones (30 < L < 225).
    """
    mode = str(dither_mode or "auto").strip().lower()
    if mode not in VALID_DITHER_MODES:
        mode = "auto"
    if mode != "auto":
        return mode

    gray = gray_img if gray_img.mode == "L" else gray_img.convert("L")
    total_px = gray.width * gray.height
    if total_px <= 0:
        return "threshold"
    hist = gray.histogram()
    midtone_px = sum(hist[31:225])
    return "dither" if (midtone_px / float(total_px)) > 0.05 else "threshold"


def prepare_monochrome_image(
    img,
    model: str,
    rotation: int = 0,
    paper_size: str | None = None,
    dither_mode: str = "auto",
):
    """Convert any PIL Image to a 1-bit monochrome bitmap at exact label canvas size.

    - Composites RGBA/LA/palette-with-transparency onto solid white (#FFFFFF).
    - Applies explicit clockwise rotation (90/180/270), or auto-rotates landscape
      content 90° for narrow vertical tape (e.g. D110 96x320) when rotation == 0.
    - Scales with ImageOps.contain() and centers on a solid white (width_px, height_px)
      canvas matching the selected paper size at 203 dpi (e.g. 384x240 for Label50x30).
    - Converts using Floyd-Steinberg dithering (with subtle autocontrast) for photos
      or crisp hard threshold (L < 180) for text/barcodes/QR codes.
    """
    from PIL import Image, ImageOps

    target_w, target_h = resolve_canvas_size(model, paper_size)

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
    elif target_w < target_h and gray.width > gray.height:
        # Auto-rotate landscape labels for narrow printheads (e.g. D110 96x320).
        gray = gray.rotate(90, expand=True, fillcolor=255)

    resampling = getattr(Image, "Resampling", Image).LANCZOS
    fitted = ImageOps.contain(gray, (target_w, target_h), method=resampling)

    # Decide dither mode on fitted content before adding white canvas margins.
    effective_mode = resolve_dither_mode(fitted, dither_mode)
    if effective_mode == "dither":
        fitted = ImageOps.autocontrast(fitted, cutoff=2)

    canvas = Image.new("L", (target_w, target_h), 255)
    offset_x = (target_w - fitted.width) // 2
    offset_y = (target_h - fitted.height) // 2
    canvas.paste(fitted, (offset_x, offset_y))

    if effective_mode == "dither":
        floyd = getattr(getattr(Image, "Dither", Image), "FLOYDSTEINBERG", Image.FLOYDSTEINBERG)
        mono = canvas.convert("1", dither=floyd)
    else:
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
        self.active_framing = self.protocol
        self._log_fn = log_fn
        self.io_timeout = float(io_timeout)
        self._recv_buf = b""
        self.bytes_sent = 0
        self.acks_received = 0
        self.rx_hex_log: list[str] = []
        self.last_black_pixel_pct = 0.0
        self.last_step = "init"
        self.rows_sent = 0
        self.rows_total = 0
        # Enforce strict read/write timeout immediately so recv()/send() never hang.
        self._enforce_timeout()

    def _record_rx_hex(self, data: bytes) -> None:
        if data and len(self.rx_hex_log) < 12:
            self.rx_hex_log.append(data[:64].hex())

    def rx_hex_summary(self) -> str:
        return ",".join(self.rx_hex_log[:6]) if self.rx_hex_log else "none"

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
                self._record_rx_hex(chunk)
                # Keep buffer bounded
                self._recv_buf = (self._recv_buf + chunk)[-2048:]
        except OSError:
            pass
        finally:
            self._enforce_timeout()

    def probe_rfcomm(self, timeout: float = 2.0) -> tuple[bool, bytes]:
        """Send heartbeat (0xDC) and get_info (0x40) probes and log any raw hex received.

        Does NOT leave probe bytes counted in self.bytes_sent.
        """
        saved_bytes_sent = self.bytes_sent
        raw_received = b""
        try:
            for label, pkt in (
                ("heartbeat", NiimbotPacket(CMD_HEARTBEAT, b"\x01")),
                ("get_info", NiimbotPacket(CMD_GET_INFO, b"\x08")),
            ):
                self.last_step = f"probe_{label}"
                self._send_raw(pkt.to_bytes())
                deadline = time.monotonic() + max(0.2, min(self.io_timeout, float(timeout)))
                while time.monotonic() < deadline:
                    remaining = max(0.05, deadline - time.monotonic())
                    self._enforce_timeout(remaining)
                    try:
                        chunk = self.sock.recv(1024)
                    except (TimeoutError, socket.timeout):
                        break
                    if not chunk:
                        break
                    raw_received += chunk
                    self._record_rx_hex(chunk)
                    if len(raw_received) >= 7:
                        break
                if raw_received:
                    self._log(
                        f"NIIMBOT [{self.model}] RFCOMM probe ({label}, cmd=0x{pkt.pkt_type:02X}) "
                        f"received {len(raw_received)} byte(s): {raw_received[:64].hex()}"
                    )
                    self.acks_received += 1
                    break
                self._log(
                    f"NIIMBOT [{self.model}] RFCOMM probe ({label}, cmd=0x{pkt.pkt_type:02X}) "
                    f"received 0 bytes (timeout={timeout:.1f}s)."
                )
            self._drain_rx()
        finally:
            self.bytes_sent = saved_bytes_sent
            self._enforce_timeout()
        return bool(raw_received), raw_received

    def transceive(
        self,
        pkt: NiimbotPacket,
        response_offset: int = 1,
        timeout: float = 3.0,
        step: str | None = None,
        wait_ack: bool = True,
    ) -> NiimbotPacket | None:
        if step:
            self.last_step = step
        step_label = step or f"cmd_0x{pkt.pkt_type:02X}"
        expected_type = (pkt.pkt_type + response_offset) & 0xFF
        bounded_timeout = max(0.1, min(self.io_timeout, float(timeout)))
        self._send_raw(pkt.to_bytes())

        if not wait_ack:
            time.sleep(0.03)
            self._drain_rx()
            return None

        deadline = time.monotonic() + bounded_timeout
        try:
            while time.monotonic() < deadline:
                parsed, self._recv_buf = NiimbotPacket.parse_from_buffer(self._recv_buf)
                if parsed is not None:
                    self.acks_received += 1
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
                self._record_rx_hex(chunk)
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
            wait_ack=(self.protocol not in ("b1", "d110")),
        )

    def set_label_type(self, label_type: int) -> NiimbotPacket | None:
        return self.transceive(
            NiimbotPacket(CMD_SET_LABEL_TYPE, bytes((label_type & 0xFF,))),
            step="set_label_type",
            wait_ack=(self.protocol not in ("b1", "d110")),
        )

    def allow_print_clear(self) -> NiimbotPacket | None:
        return self.transceive(
            NiimbotPacket(CMD_ALLOW_PRINT_CLEAR, b"\x01"),
            step="allow_print_clear",
        )

    def start_print_classic(self, timeout: float = 1.5) -> NiimbotPacket | None:
        # Classic NIIMBOT D110 expects 1-byte PrintStart: 0x01 -> ACK 0x02.
        return self.transceive(
            NiimbotPacket(CMD_START_PRINT, b"\x01"),
            timeout=timeout,
            step="start_print",
        )

    def start_print_b1(self, total_pages: int = 1) -> NiimbotPacket | None:
        # NIIMBOT B1 / newer D110-M firmware expects 7-byte PrintStart:
        # [totalPages(2), 0x00, 0x00, 0x00, 0x00, pageColor(1)=0]
        payload = struct.pack(">H4BB", max(1, total_pages), 0, 0, 0, 0, 0)
        return self.transceive(NiimbotPacket(CMD_START_PRINT, payload), step="start_print")

    def start_print(self, total_pages: int = 1) -> NiimbotPacket | None:
        if self.protocol == "b1":
            return self.start_print_b1(total_pages=total_pages)
        return self.start_print_classic()

    def start_page_print(self) -> NiimbotPacket | None:
        return self.transceive(
            NiimbotPacket(CMD_START_PAGE_PRINT, b"\x01"),
            step="start_page_print",
        )

    def set_dimension_classic(self, height: int, width: int) -> NiimbotPacket | None:
        # Classic NIIMBOT D110 expects 4-byte SetPageSize: [height(2), width(2)]
        payload = struct.pack(">HH", height, width)
        return self.transceive(NiimbotPacket(CMD_SET_DIMENSION, payload), step="set_dimension")

    def set_dimension_b1(self, height: int, width: int, copies: int = 1) -> NiimbotPacket | None:
        # NIIMBOT B1 / D110-M expects 6-byte SetPageSize: [height(2), width(2), copies(2)]
        payload = struct.pack(">HHH", height, width, max(1, copies))
        return self.transceive(NiimbotPacket(CMD_SET_DIMENSION, payload), step="set_dimension")

    def set_dimension(self, height: int, width: int, copies: int = 1) -> NiimbotPacket | None:
        if self.protocol == "b1":
            return self.set_dimension_b1(height, width, copies=copies)
        return self.set_dimension_classic(height, width)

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
        # Reset print-job byte counter so a prior probe never marks a failed job as printed.
        self.bytes_sent = 0
        max_width = int(self.spec["max_width"])
        if self.model == "d110":
            # Always enforce exact 96 px width (12 bytes/row) for NIIMBOT D110.
            if img.mode == "1" and img.width == 96 and img.height > 0:
                mono = img
            else:
                mono = prepare_monochrome_image(img, "d110", rotation=0)
        elif img.mode == "1" and 0 < img.width <= max_width and img.width % 8 == 0 and img.height > 0:
            # Preserve already-sized 1-bit PNGs (e.g. 320x240 for Label40x30) without re-padding.
            mono = img
        else:
            mono = prepare_monochrome_image(img, self.model, rotation=0)
        self.last_black_pixel_pct = compute_black_pixel_pct(mono)

        lo = int(self.spec.get("min_density", 1))
        hi = int(self.spec.get("max_density", 5))
        label_type = int(self.spec["label_type"])
        use_density = max(lo, min(hi, int(density if density is not None else self.spec["density"])))
        packets = encode_image_packets(mono)
        self.rows_sent = 0
        self.rows_total = len(packets)

        if self.protocol == "b1":
            # NIIMBOT B1 sequence (384px max, density 1-5, 7B start_print, 6B set_dimension)
            self.active_framing = "b1"
            self.set_label_density(use_density)
            self.set_label_type(label_type)
            self.start_print_b1(total_pages=1)
            self.start_page_print()
            self.set_dimension_b1(mono.height, mono.width, copies=quantity)
        else:
            # NIIMBOT D110 (96px = 12B/row, density 1-3): auto-detect Classic D110 vs.
            # newer D110-M (B1-style) framing by probing 1-byte start_print (0x01).
            self.set_label_density(use_density)
            self.set_label_type(label_type)
            resp = self.start_print_classic(timeout=1.5)
            if resp is not None and resp.pkt_type == 0x02:
                self.active_framing = "d110_classic"
                self._log(
                    f"NIIMBOT [d110] 1-byte start_print ACK 0x02 ({resp.data.hex()}); "
                    "using Classic D110 framing."
                )
                self.allow_print_clear()
                self.start_page_print()
                self.set_dimension_classic(mono.height, mono.width)
            else:
                self.active_framing = "d110_m_b1"
                self._log(
                    "NIIMBOT [d110] No 0x02 ACK to 1-byte start_print within 1.5s; "
                    "switching to B1/D110-M framing."
                )
                self.start_print_b1(total_pages=1)
                self.start_page_print()
                self.set_dimension_b1(mono.height, mono.width, copies=quantity)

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


class NiimbotBLEClient:
    """BLE GATT client for NIIMBOT D110/B1 printers using bleak."""

    def __init__(
        self,
        mac: str,
        model: str = "d110",
        log_fn=None,
        io_timeout: float = IO_TIMEOUT_S,
    ) -> None:
        model_key = model.lower()
        if model_key not in MODEL_SPECS:
            raise ValueError(f"Unsupported NIIMBOT model: {model}")
        self.mac = mac.strip().upper()
        self.model = model_key
        self.spec = MODEL_SPECS[model_key]
        self.protocol = str(self.spec.get("protocol") or model_key)
        self.active_framing = self.protocol
        self._log_fn = log_fn
        self.io_timeout = float(io_timeout)
        self._recv_buf = b""
        self._rx_event: asyncio.Event | None = None
        self.bytes_sent = 0
        self.acks_received = 0
        self.rx_hex_samples: list[str] = []
        self._rx_log_count = 0
        self.rows_sent = 0
        self.rows_total = 0
        self.last_step = "init"
        self.connected_address: str | None = None
        self.last_black_pixel_pct = 0.0

    def _log(self, msg: str) -> None:
        if self._log_fn is not None:
            self._log_fn(msg)
        else:
            print(msg, flush=True)

    def rx_hex_summary(self) -> str:
        return ",".join(self.rx_hex_samples[:6]) if self.rx_hex_samples else "none"

    @staticmethod
    def _ensure_host_dbus() -> str:
        # bleak (dbus-fast) must talk to host BlueZ, NOT the private Avahi/CUPS D-Bus.
        os.environ["DBUS_SYSTEM_BUS_ADDRESS"] = HOST_DBUS_ADDRESS
        return HOST_DBUS_ADDRESS

    @staticmethod
    def _is_device_not_found_error(exc: Exception) -> bool:
        cls_name = exc.__class__.__name__.lower()
        msg = str(exc).lower()
        return (
            "devicenotfound" in cls_name
            or "was not found" in msg
            or "not found" in msg
        )

    async def _connect_ble_client(self):
        """Connect directly to self.mac first without running BleakScanner.discover().

        Only falls back to a single short BleakScanner.find_device_by_address(timeout=5.0)
        if direct BleakClient(mac, timeout=10.0) fails with 'device not found'.
        """
        from bleak import BleakClient, BleakScanner

        dbus_addr = self._ensure_host_dbus()
        self._log(
            f"NIIMBOT [{self.model}] BLE milestone=connect_direct "
            f"mac={self.mac} dbus={dbus_addr}"
        )

        client = BleakClient(self.mac, timeout=10.0)
        try:
            await client.connect()
            self.connected_address = self.mac
            return client
        except Exception as exc:
            try:
                await client.disconnect()
            except Exception:
                pass
            if not self._is_device_not_found_error(exc):
                self._log(
                    f"NIIMBOT [{self.model}] BLE direct connect failed "
                    f"({type(exc).__name__}: {exc})"
                )
                raise
            self._log(
                f"NIIMBOT [{self.model}] BLE direct connect did not find device "
                f"({type(exc).__name__}: {exc}); trying single "
                f"find_device_by_address({self.mac}, timeout=5.0)..."
            )

        try:
            device = await asyncio.wait_for(
                BleakScanner.find_device_by_address(self.mac, timeout=5.0),
                timeout=7.0,
            )
        except Exception as scan_exc:
            self._log(
                f"NIIMBOT [{self.model}] BLE find_device_by_address({self.mac}, timeout=5.0) "
                f"failed ({type(scan_exc).__name__}: {scan_exc})"
            )
            raise

        if device is None:
            raise ConnectionError(
                f"BLE device {self.mac} not found via direct connect or "
                "find_device_by_address(timeout=5.0)"
            )

        found_addr = str(getattr(device, "address", self.mac))
        self._log(
            f"NIIMBOT [{self.model}] BLE milestone=device_found "
            f"name={getattr(device, 'name', None)!r} addr={found_addr} via=find_by_address"
        )

        client = BleakClient(device, timeout=10.0)
        try:
            await client.connect()
            self.connected_address = found_addr
            return client
        except Exception as conn_exc:
            try:
                await client.disconnect()
            except Exception:
                pass
            self._log(
                f"NIIMBOT [{self.model}] BLE connect after find_device_by_address failed "
                f"({type(conn_exc).__name__}: {conn_exc})"
            )
            raise

    def _clear_bluez_cache(self) -> bool:
        """Clear any stale BR/EDR BlueZ cache entry before LE-only scanning."""
        env = os.environ.copy()
        if os.path.exists(HOST_DBUS_SOCKET):
            env["DBUS_SYSTEM_BUS_ADDRESS"] = f"unix:path={HOST_DBUS_SOCKET}"
        try:
            res = subprocess.run(
                ["bluetoothctl", "remove", self.mac],
                capture_output=True,
                text=True,
                timeout=3,
                env=env,
                check=False,
            )
            combined = f"{res.stdout or ''}\n{res.stderr or ''}".lower()
            if res.returncode == 0 and "not available" not in combined:
                self._log(f"NIIMBOT [{self.model}] Cleared BlueZ cache for {self.mac}")
                return True
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            pass
        return False

    def _match_candidates(self, candidates: list[tuple]) -> tuple | None:
        prefix = f"{self.model.upper()}-"
        model_token = self.model.upper()
        service_uuid_l = NIIMBOT_BLE_SERVICE_UUID.lower()

        # Priority: exact MAC -> name prefix -> name contains model -> service UUID.
        for dev, name, _uuids in candidates:
            if str(getattr(dev, "address", "")).upper() == self.mac:
                return dev, name, "exact_mac"
        for dev, name, _uuids in candidates:
            if name.upper().startswith(prefix):
                return dev, name, "name_prefix"
        for dev, name, _uuids in candidates:
            if model_token in name.upper():
                return dev, name, "model_name"
        for dev, name, uuids in candidates:
            if service_uuid_l in uuids:
                return dev, name, "service_uuid"
        return None

    def _parse_discovered(self, raw_result) -> list[tuple]:
        candidates: list[tuple] = []
        if isinstance(raw_result, dict):
            for dev, adv in raw_result.values():
                adv_uuids = [str(u).lower() for u in (getattr(adv, "service_uuids", None) or [])]
                adv_name = str(getattr(adv, "local_name", None) or getattr(dev, "name", None) or "")
                candidates.append((dev, adv_name, adv_uuids))
        elif raw_result:
            for dev in raw_result:
                candidates.append((dev, str(getattr(dev, "name", None) or ""), []))
        return candidates

    def _lookup_bluetoothctl_devices(self) -> tuple[str, str] | None:
        """Read already-discovered BlueZ objects without calling StartDiscovery."""
        env = os.environ.copy()
        if os.path.exists(HOST_DBUS_SOCKET):
            env["DBUS_SYSTEM_BUS_ADDRESS"] = f"unix:path={HOST_DBUS_SOCKET}"
        try:
            res = subprocess.run(
                ["bluetoothctl", "devices"],
                capture_output=True,
                text=True,
                timeout=3,
                env=env,
                check=False,
            )
            output = res.stdout or ""
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return None

        prefix = f"{self.model.upper()}-"
        model_token = self.model.upper()
        name_prefix_hit: tuple[str, str] | None = None
        model_hit: tuple[str, str] | None = None
        for line in output.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 2 or parts[0] != "Device":
                continue
            addr = parts[1].strip().upper()
            name = parts[2].strip() if len(parts) >= 3 else ""
            if addr == self.mac:
                return addr, name
            if name_prefix_hit is None and name.upper().startswith(prefix):
                name_prefix_hit = (addr, name)
            elif model_hit is None and model_token in name.upper():
                model_hit = (addr, name)
        return name_prefix_hit or model_hit

    def _on_notify(self, _sender, data: bytearray) -> None:
        raw = bytes(data)
        if not raw:
            return
        self._recv_buf = (self._recv_buf + raw)[-4096:]
        if len(self.rx_hex_samples) < 16:
            self.rx_hex_samples.append(raw[:64].hex())
        if self._rx_log_count < 24:
            self._rx_log_count += 1
            self._log(f"NIIMBOT [{self.model}] BLE RX ({len(raw)}B): {raw[:64].hex()}")
        if self._rx_event is not None:
            self._rx_event.set()

    async def _find_device(self, scan_timeout: float = 8.0):
        from bleak import BleakScanner

        dbus_addr = self._ensure_host_dbus()
        self._log(
            f"NIIMBOT [{self.model}] BLE milestone=scan_start mac={self.mac} dbus={dbus_addr}"
        )

        cleared = self._clear_bluez_cache()
        if cleared:
            await asyncio.sleep(0.5)

        prefix = f"{self.model.upper()}-"
        model_token = self.model.upper()
        le_bluez = {"filters": {"Transport": "le"}}
        last_candidates: list[tuple] = []

        # Tier 1: LE-filtered discovery wrapped in wait_for to guard against
        # BlueZ SetDiscoveryFilter deadlocks when HA OS is already scanning hci0.
        try:
            try:
                raw = await asyncio.wait_for(
                    BleakScanner.discover(
                        timeout=min(scan_timeout, 8.0), return_adv=True, bluez=le_bluez
                    ),
                    timeout=10.0,
                )
            except TypeError:
                raw = await asyncio.wait_for(
                    BleakScanner.discover(timeout=min(scan_timeout, 8.0), bluez=le_bluez),
                    timeout=10.0,
                )
            last_candidates = self._parse_discovered(raw)
            hit = self._match_candidates(last_candidates)
            if hit is not None:
                dev, name, reason = hit
                self._log(
                    f"NIIMBOT [{self.model}] BLE milestone=device_found "
                    f"name={name!r} addr={dev.address} via=le_filter ({reason})"
                )
                return dev
        except asyncio.TimeoutError:
            self._log(
                f"NIIMBOT [{self.model}] BLE LE-filter scan timed out at 10.0s "
                "(SetDiscoveryFilter stall?); falling back to unfiltered scan."
            )
        except Exception as exc:
            self._log(
                f"NIIMBOT [{self.model}] BLE LE-filter scan failed ({exc}); "
                "falling back to unfiltered scan."
            )

        # Tier 2: Unfiltered discover (avoids BlueZ SetDiscoveryFilter).
        try:
            try:
                raw = await asyncio.wait_for(
                    BleakScanner.discover(timeout=6.0, return_adv=True),
                    timeout=8.0,
                )
            except TypeError:
                raw = await asyncio.wait_for(BleakScanner.discover(timeout=6.0), timeout=8.0)
            candidates = self._parse_discovered(raw)
            if candidates:
                last_candidates = candidates
            hit = self._match_candidates(candidates)
            if hit is not None:
                dev, name, reason = hit
                self._log(
                    f"NIIMBOT [{self.model}] BLE milestone=device_found "
                    f"name={name!r} addr={dev.address} via=unfiltered_scan ({reason})"
                )
                return dev
        except asyncio.TimeoutError:
            self._log(
                f"NIIMBOT [{self.model}] BLE unfiltered scan timed out at 8.0s; "
                "falling back to direct BlueZ lookup."
            )
        except Exception as exc:
            self._log(
                f"NIIMBOT [{self.model}] BLE unfiltered scan failed ({exc}); "
                "falling back to direct BlueZ lookup."
            )

        # Tier 3: Direct BlueZ object lookups (address / filter / name / passive bluetoothctl).
        if hasattr(BleakScanner, "find_device_by_address"):
            try:
                dev = await asyncio.wait_for(
                    BleakScanner.find_device_by_address(self.mac, timeout=4.0),
                    timeout=6.0,
                )
                if dev is not None:
                    self._log(
                        f"NIIMBOT [{self.model}] BLE milestone=device_found "
                        f"name={getattr(dev, 'name', None)!r} addr={dev.address} via=find_by_address"
                    )
                    return dev
            except Exception as exc:
                self._log(f"NIIMBOT [{self.model}] BLE find_device_by_address failed ({exc}).")

        if hasattr(BleakScanner, "find_device_by_filter"):
            try:
                def _dev_filter(d, adv=None) -> bool:
                    addr = str(getattr(d, "address", "")).upper()
                    nm = str(getattr(adv, "local_name", None) or getattr(d, "name", None) or "").upper()
                    return addr == self.mac or nm.startswith(prefix) or model_token in nm

                dev = await asyncio.wait_for(
                    BleakScanner.find_device_by_filter(_dev_filter, timeout=4.0),
                    timeout=6.0,
                )
                if dev is not None:
                    self._log(
                        f"NIIMBOT [{self.model}] BLE milestone=device_found "
                        f"name={getattr(dev, 'name', None)!r} addr={dev.address} via=find_by_filter"
                    )
                    return dev
            except Exception as exc:
                self._log(f"NIIMBOT [{self.model}] BLE find_device_by_filter failed ({exc}).")

        if hasattr(BleakScanner, "find_device_by_name"):
            try:
                dev = await asyncio.wait_for(
                    BleakScanner.find_device_by_name(prefix, timeout=4.0),
                    timeout=6.0,
                )
                if dev is not None:
                    self._log(
                        f"NIIMBOT [{self.model}] BLE milestone=device_found "
                        f"name={getattr(dev, 'name', None)!r} addr={dev.address} via=find_by_name"
                    )
                    return dev
            except Exception as exc:
                self._log(f"NIIMBOT [{self.model}] BLE find_device_by_name failed ({exc}).")

        cached_hit = self._lookup_bluetoothctl_devices()
        if cached_hit is not None:
            addr, name = cached_hit
            self._log(
                f"NIIMBOT [{self.model}] BLE milestone=device_found "
                f"name={name!r} addr={addr} via=bluetoothctl_devices"
            )
            return addr

        preview = ", ".join(
            f"{(name or '<unnamed>')!r}@{getattr(dev, 'address', '?')}"
            for dev, name, _uuids in last_candidates[:8]
        )
        self._log(
            f"NIIMBOT [{self.model}] BLE scan found {len(last_candidates)} device(s)"
            + (f": {preview}" if preview else ".")
        )
        raise ConnectionError(
            f"BLE device not found for {self.model.upper()} (mac={self.mac}, prefix={prefix}, "
            f"service={NIIMBOT_BLE_SERVICE_UUID})"
        )

    async def _resolve_gatt_char(self, client) -> tuple[str, list[str]]:
        services = getattr(client, "services", None)
        if services is None and hasattr(client, "get_services"):
            services = await client.get_services()

        target_svc = NIIMBOT_BLE_SERVICE_UUID.lower()
        target_char = NIIMBOT_BLE_CHAR_UUID.lower()
        all_services = list(services) if services is not None else []

        # Always log discovered GATT service and characteristic UUIDs.
        self._log(
            f"NIIMBOT [{self.model}] BLE discovered {len(all_services)} GATT service(s):"
        )
        exact_match: tuple[str, list[str]] | None = None
        svc_write_notify: tuple[str, list[str]] | None = None
        svc_write_only: tuple[str, list[str]] | None = None
        found_elsewhere: tuple[str, list[str]] | None = None

        for svc in all_services:
            svc_uuid = str(getattr(svc, "uuid", ""))
            svc_uuid_l = svc_uuid.lower()
            chars = list(getattr(svc, "characteristics", None) or [])
            if not chars:
                self._log(f"  GATT service {svc_uuid} (no characteristics)")
                continue
            for ch in chars:
                ch_uuid = str(getattr(ch, "uuid", ""))
                ch_uuid_l = ch_uuid.lower()
                props = [str(p).lower() for p in (getattr(ch, "properties", None) or [])]
                self._log(f"  GATT service {svc_uuid} char {ch_uuid} props={props}")

                is_writable = ("write" in props) or ("write-without-response" in props)
                is_notifiable = ("notify" in props) or ("indicate" in props)
                if ch_uuid_l == target_char:
                    if svc_uuid_l == target_svc:
                        exact_match = (ch_uuid, props)
                    elif found_elsewhere is None:
                        found_elsewhere = (ch_uuid, props)
                elif svc_uuid_l == target_svc and is_writable:
                    if is_notifiable and svc_write_notify is None:
                        svc_write_notify = (ch_uuid, props)
                    elif svc_write_only is None:
                        svc_write_only = (ch_uuid, props)

        if exact_match is not None:
            return exact_match
        if svc_write_notify is not None:
            self._log(
                f"NIIMBOT [{self.model}] Using first writable+notifiable characteristic "
                f"{svc_write_notify[0]} under service {NIIMBOT_BLE_SERVICE_UUID}."
            )
            return svc_write_notify
        if svc_write_only is not None:
            self._log(
                f"NIIMBOT [{self.model}] Using first writable characteristic "
                f"{svc_write_only[0]} under service {NIIMBOT_BLE_SERVICE_UUID}."
            )
            return svc_write_only
        if found_elsewhere is not None:
            self._log(
                f"NIIMBOT [{self.model}] Using characteristic {found_elsewhere[0]} "
                "found under alternate service."
            )
            return found_elsewhere

        raise RuntimeError(
            f"No writable NIIMBOT BLE characteristic found under service {NIIMBOT_BLE_SERVICE_UUID}"
        )

    async def _write_bytes(
        self,
        client,
        char_uuid: str,
        data: bytes,
        chunk_size: int,
        prefer_no_response: bool = True,
    ) -> None:
        view = memoryview(data)
        offset = 0
        while offset < len(data):
            chunk = bytes(view[offset:offset + chunk_size])
            if prefer_no_response:
                try:
                    await client.write_gatt_char(char_uuid, chunk, response=False)
                except Exception:
                    await client.write_gatt_char(char_uuid, chunk, response=True)
            else:
                try:
                    await client.write_gatt_char(char_uuid, chunk, response=True)
                except Exception:
                    await client.write_gatt_char(char_uuid, chunk, response=False)
            offset += len(chunk)
            self.bytes_sent += len(chunk)

    async def _transceive(
        self,
        client,
        char_uuid: str,
        pkt: NiimbotPacket,
        chunk_size: int,
        prefer_no_response: bool = True,
        response_offset: int = 1,
        timeout: float = 2.0,
        step: str | None = None,
    ) -> NiimbotPacket | None:
        if step:
            self.last_step = step
        step_label = step or f"cmd_0x{pkt.pkt_type:02X}"
        expected_type = (pkt.pkt_type + response_offset) & 0xFF
        if self._rx_event is not None:
            self._rx_event.clear()
        await self._write_bytes(
            client, char_uuid, pkt.to_bytes(), chunk_size, prefer_no_response=prefer_no_response
        )

        deadline = time.monotonic() + max(0.1, min(self.io_timeout, float(timeout)))
        while time.monotonic() < deadline:
            parsed, self._recv_buf = NiimbotPacket.parse_from_buffer(self._recv_buf)
            if parsed is not None:
                self.acks_received += 1
                if parsed.pkt_type == expected_type or parsed.pkt_type == 0xDB:
                    return parsed
                continue
            remaining = max(0.05, deadline - time.monotonic())
            if self._rx_event is not None:
                self._rx_event.clear()
                try:
                    await asyncio.wait_for(self._rx_event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
            else:
                await asyncio.sleep(min(0.05, remaining))

        if step_label != "get_print_status":
            self._log(
                f"NIIMBOT [{self.model}] BLE no ACK at step={step_label} "
                f"(cmd=0x{pkt.pkt_type:02X}, rows_sent={self.rows_sent}/{self.rows_total}); continuing."
            )
        return None

    async def _print_image_async(
        self, img, density: int | None = None, quantity: int = 1, on_connected=None
    ) -> int:
        max_width = int(self.spec["max_width"])
        if img.mode == "1" and 0 < img.width <= max_width and img.width % 8 == 0 and img.height > 0:
            mono = img
        else:
            mono = prepare_monochrome_image(img, self.model, rotation=0)
        self.last_black_pixel_pct = compute_black_pixel_pct(mono)

        lo = int(self.spec.get("min_density", 1))
        hi = int(self.spec.get("max_density", 5))
        use_density = max(lo, min(hi, int(density if density is not None else self.spec["density"])))
        label_type = int(self.spec["label_type"])
        packets = encode_image_packets(mono)
        self.rows_sent = 0
        self.rows_total = len(packets)
        self._recv_buf = b""
        self.rx_hex_samples = []
        self._rx_log_count = 0
        self.acks_received = 0
        self._rx_event = asyncio.Event()

        client = await self._connect_ble_client()
        try:
            if on_connected is not None:
                on_connected()
            mtu = getattr(client, "mtu_size", None)
            if isinstance(mtu, int) and mtu >= 23:
                chunk_size = max(20, min(mtu - 3, 180))
            else:
                chunk_size = 20
            self._log(
                f"NIIMBOT [{self.model}] BLE milestone=connected "
                f"addr={self.connected_address} mtu={mtu} chunk={chunk_size}B"
            )

            target_char, char_props = await self._resolve_gatt_char(client)
            prefer_no_response = ("write-without-response" in char_props) or (not char_props)
            self._log(
                f"NIIMBOT [{self.model}] BLE milestone=services_discovered "
                f"char={target_char} props={char_props}"
            )

            notify_started = False
            try:
                await client.start_notify(target_char, self._on_notify)
                notify_started = True
            except Exception as exc:
                self._log(f"NIIMBOT [{self.model}] BLE start_notify warning: {exc}")

            try:
                # Quick heartbeat probe (excluded from print-job bytes_sent).
                self.bytes_sent = 0
                hb = await self._transceive(
                    client,
                    target_char,
                    NiimbotPacket(CMD_HEARTBEAT, b"\x01"),
                    chunk_size,
                    prefer_no_response=prefer_no_response,
                    timeout=1.5,
                    step="ble_heartbeat",
                )
                if hb is not None:
                    self._log(
                        f"NIIMBOT [{self.model}] BLE heartbeat reply: "
                        f"type=0x{hb.pkt_type:02X} data={hb.data.hex()}"
                    )
                elif self.rx_hex_samples:
                    self._log(
                        f"NIIMBOT [{self.model}] BLE heartbeat raw rx: {self.rx_hex_summary()}"
                    )

                self.bytes_sent = 0
                if self.protocol == "b1":
                    await self._write_bytes(
                        client,
                        target_char,
                        NiimbotPacket(CMD_SET_LABEL_DENSITY, bytes((use_density,))).to_bytes(),
                        chunk_size,
                        prefer_no_response=prefer_no_response,
                    )
                    await self._write_bytes(
                        client,
                        target_char,
                        NiimbotPacket(CMD_SET_LABEL_TYPE, bytes((label_type & 0xFF,))).to_bytes(),
                        chunk_size,
                        prefer_no_response=prefer_no_response,
                    )
                    start_payload = struct.pack(">H4BB", 1, 0, 0, 0, 0, 0)
                    await self._transceive(
                        client, target_char, NiimbotPacket(CMD_START_PRINT, start_payload),
                        chunk_size, prefer_no_response=prefer_no_response, step="start_print"
                    )
                    await self._transceive(
                        client, target_char, NiimbotPacket(CMD_START_PAGE_PRINT, b"\x01"),
                        chunk_size, prefer_no_response=prefer_no_response, step="start_page_print"
                    )
                    dim_payload = struct.pack(">HHH", mono.height, mono.width, max(1, quantity))
                    await self._transceive(
                        client, target_char, NiimbotPacket(CMD_SET_DIMENSION, dim_payload),
                        chunk_size, prefer_no_response=prefer_no_response, step="set_dimension"
                    )
                else:
                    await self._transceive(
                        client,
                        target_char,
                        NiimbotPacket(CMD_SET_LABEL_TYPE, bytes((label_type & 0xFF,))),
                        chunk_size,
                        prefer_no_response=prefer_no_response,
                        step="set_label_type",
                    )
                    await self._transceive(
                        client,
                        target_char,
                        NiimbotPacket(CMD_SET_LABEL_DENSITY, bytes((use_density,))),
                        chunk_size,
                        prefer_no_response=prefer_no_response,
                        step="set_label_density",
                    )
                    await self._transceive(
                        client, target_char, NiimbotPacket(CMD_START_PRINT, b"\x01"),
                        chunk_size, prefer_no_response=prefer_no_response, step="start_print"
                    )
                    await self._transceive(
                        client, target_char, NiimbotPacket(CMD_ALLOW_PRINT_CLEAR, b"\x01"),
                        chunk_size, prefer_no_response=prefer_no_response, step="allow_print_clear"
                    )
                    await self._transceive(
                        client, target_char, NiimbotPacket(CMD_START_PAGE_PRINT, b"\x01"),
                        chunk_size, prefer_no_response=prefer_no_response, step="start_page_print"
                    )
                    dim_payload = struct.pack(">HH", mono.height, mono.width)
                    await self._transceive(
                        client, target_char, NiimbotPacket(CMD_SET_DIMENSION, dim_payload),
                        chunk_size, prefer_no_response=prefer_no_response, step="set_dimension"
                    )
                    qty_payload = struct.pack(">H", max(1, quantity))
                    await self._transceive(
                        client, target_char, NiimbotPacket(CMD_SET_QUANTITY, qty_payload),
                        chunk_size, prefer_no_response=prefer_no_response, step="set_quantity"
                    )

                self.last_step = "rows_sent"
                for idx, pkt in enumerate(packets):
                    await self._write_bytes(
                        client, target_char, pkt.to_bytes(), chunk_size,
                        prefer_no_response=prefer_no_response,
                    )
                    self.rows_sent = idx + 1
                    if (idx + 1) % 8 == 0:
                        await asyncio.sleep(0.008)
                self._log(
                    f"NIIMBOT [{self.model}] BLE milestone=rows_sent "
                    f"rows={self.rows_sent}/{self.rows_total} bytes_sent={self.bytes_sent}"
                )

                await self._transceive(
                    client, target_char, NiimbotPacket(CMD_END_PAGE_PRINT, b"\x01"),
                    chunk_size, prefer_no_response=prefer_no_response, step="end_page_print"
                )
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    resp = await self._transceive(
                        client,
                        target_char,
                        NiimbotPacket(CMD_GET_PRINT_STATUS, b"\x01"),
                        chunk_size,
                        prefer_no_response=prefer_no_response,
                        response_offset=0x10,
                        timeout=1.5,
                        step="get_print_status",
                    )
                    if resp is None:
                        break
                    if len(resp.data) >= 3 and resp.data[2] >= 100:
                        break
                    await asyncio.sleep(0.25)
                await self._transceive(
                    client, target_char, NiimbotPacket(CMD_END_PRINT, b"\x01"),
                    chunk_size, prefer_no_response=prefer_no_response, timeout=2.0, step="end_print"
                )
                self.last_step = "complete"
                self._log(
                    f"NIIMBOT [{self.model}] BLE milestone=done "
                    f"bytes_sent={self.bytes_sent} acks={self.acks_received} rx={self.rx_hex_summary()}"
                )
                return self.bytes_sent
            finally:
                if notify_started:
                    try:
                        await client.stop_notify(target_char)
                    except Exception:
                        pass
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

    def print_image(self, img, density: int | None = None, quantity: int = 1, on_connected=None) -> int:
        self._ensure_host_dbus()
        return asyncio.run(
            self._print_image_async(img, density=density, quantity=quantity, on_connected=on_connected)
        )
