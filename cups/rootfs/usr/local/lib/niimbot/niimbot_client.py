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
        "label_type": 1,
        "queue": "NIIMBOT_B1",
        "printer_type": "niimbot_b1",
    },
    "d110": {
        "name": "NIIMBOT D110",
        "max_width": 96,
        "density": 3,
        "label_type": 1,
        "queue": "NIIMBOT_D110",
        "printer_type": "niimbot_d110",
    },
}

# Standard NIIMBOT command opcodes
CMD_START_PRINT = 0x01
CMD_START_PAGE_PRINT = 0x03
CMD_SET_DIMENSION = 0x13
CMD_SET_QUANTITY = 0x15
CMD_SET_LABEL_DENSITY = 0x21
CMD_SET_LABEL_TYPE = 0x23
CMD_PRINT_BITMAP_ROW = 0x85
CMD_GET_PRINT_STATUS = 0xA3
CMD_END_PAGE_PRINT = 0xE3
CMD_END_PRINT = 0xF3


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
            # Bad framing or checksum: advance past header and resync
            data = data[2:]

    def __repr__(self) -> str:
        return f"NiimbotPacket(type=0x{self.pkt_type:02X}, data={self.data.hex()})"


def prepare_monochrome_image(img, model: str):
    """Convert any PIL Image to a 1-bit monochrome bitmap sized to model width."""
    from PIL import Image, ImageOps

    spec = MODEL_SPECS[model.lower()]
    max_width = int(spec["max_width"])

    # Convert transparency onto a white background before grayscale
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        gray = bg.convert("L")
    else:
        gray = img.convert("L")

    # Rotate landscape images (e.g. D110 40x12mm) so the narrow edge feeds the head
    if gray.width > max_width and gray.height <= max_width:
        gray = gray.rotate(90, expand=True)

    # Scale down proportionally if still wider than the printhead
    if gray.width > max_width:
        scale = max_width / float(gray.width)
        new_h = max(1, int(round(gray.height * scale)))
        resampling = getattr(Image, "Resampling", Image).LANCZOS
        gray = gray.resize((max_width, new_h), resampling)

    # Center horizontally on an exact max_width white canvas (multiple of 8)
    canvas = Image.new("L", (max_width, gray.height), 255)
    offset_x = (max_width - gray.width) // 2
    canvas.paste(gray, (offset_x, 0))

    # Light autocontrast avoids faded text; threshold cleanly to 1-bit
    mono = canvas.point(lambda p: 0 if p < 160 else 255, mode="1")
    return mono


def encode_image_packets(img) -> list[NiimbotPacket]:
    """Encode a 1-bit PIL Image (width multiple of 8) into 0x85 row packets."""
    if img.mode != "1":
        img = img.convert("1")
    width, height = img.size
    if width % 8 != 0:
        raise ValueError(f"Image width must be a multiple of 8, got {width}")

    pixels = img.load()
    row_byte_len = width // 8
    packets: list[NiimbotPacket] = []

    for y in range(height):
        row = bytearray(row_byte_len)
        for x in range(width):
            # PIL "1" mode: 0 = black (burn thermal dot), 255 = white
            if pixels[x, y] == 0:
                row[x >> 3] |= 1 << (7 - (x & 7))
        header = struct.pack(">H3BB", y, 0, 0, 0, 1)
        packets.append(NiimbotPacket(CMD_PRINT_BITMAP_ROW, header + bytes(row)))

    return packets


class NiimbotRFCOMMClient:
    """Minimal synchronous NIIMBOT B1/D110 client over a connected RFCOMM socket."""

    def __init__(self, sock: socket.socket, model: str = "b1") -> None:
        model_key = model.lower()
        if model_key not in MODEL_SPECS:
            raise ValueError(f"Unsupported NIIMBOT model: {model}")
        self.sock = sock
        self.model = model_key
        self.spec = MODEL_SPECS[model_key]
        self._recv_buf = b""
        self.bytes_sent = 0

    def _send_raw(self, data: bytes) -> None:
        view = memoryview(data)
        offset = 0
        while offset < len(data):
            written = self.sock.send(view[offset:])
            if written == 0:
                raise ConnectionResetError("Bluetooth RFCOMM socket closed by printer")
            offset += written
            self.bytes_sent += written

    def transceive(
        self, pkt: NiimbotPacket, response_offset: int = 1, timeout: float = 3.0
    ) -> NiimbotPacket | None:
        expected_type = (pkt.pkt_type + response_offset) & 0xFF
        self._send_raw(pkt.to_bytes())

        deadline = time.monotonic() + timeout
        prev_timeout = self.sock.gettimeout()
        try:
            while time.monotonic() < deadline:
                parsed, self._recv_buf = NiimbotPacket.parse_from_buffer(self._recv_buf)
                if parsed is not None:
                    if parsed.pkt_type == expected_type or parsed.pkt_type == 0xDB:
                        return parsed
                    continue
                remaining = max(0.05, deadline - time.monotonic())
                self.sock.settimeout(remaining)
                try:
                    chunk = self.sock.recv(1024)
                except (TimeoutError, socket.timeout):
                    return None
                if not chunk:
                    return None
                self._recv_buf += chunk
        finally:
            try:
                self.sock.settimeout(prev_timeout)
            except OSError:
                pass
        return None

    def set_label_type(self, label_type: int) -> NiimbotPacket | None:
        return self.transceive(NiimbotPacket(CMD_SET_LABEL_TYPE, bytes((label_type & 0xFF,))))

    def set_label_density(self, density: int) -> NiimbotPacket | None:
        return self.transceive(NiimbotPacket(CMD_SET_LABEL_DENSITY, bytes((density & 0xFF,))))

    def start_print(self) -> NiimbotPacket | None:
        return self.transceive(NiimbotPacket(CMD_START_PRINT, b"\x01"))

    def start_page_print(self) -> NiimbotPacket | None:
        return self.transceive(NiimbotPacket(CMD_START_PAGE_PRINT, b"\x01"))

    def set_dimension(self, height: int, width: int) -> NiimbotPacket | None:
        payload = struct.pack(">HH", height, width)
        return self.transceive(NiimbotPacket(CMD_SET_DIMENSION, payload))

    def set_quantity(self, quantity: int = 1) -> NiimbotPacket | None:
        payload = struct.pack(">H", max(1, quantity))
        return self.transceive(NiimbotPacket(CMD_SET_QUANTITY, payload))

    def end_page_print(self) -> NiimbotPacket | None:
        return self.transceive(NiimbotPacket(CMD_END_PAGE_PRINT, b"\x01"))

    def get_print_status(self) -> NiimbotPacket | None:
        return self.transceive(NiimbotPacket(CMD_GET_PRINT_STATUS, b"\x01"), response_offset=0x10, timeout=1.5)

    def end_print(self) -> NiimbotPacket | None:
        return self.transceive(NiimbotPacket(CMD_END_PRINT, b"\x01"), timeout=2.0)

    def print_image(self, img, density: int | None = None, quantity: int = 1) -> int:
        mono = prepare_monochrome_image(img, self.model)
        label_type = int(self.spec["label_type"])
        use_density = int(density if density is not None else self.spec["density"])
        packets = encode_image_packets(mono)

        self.set_label_type(label_type)
        self.set_label_density(use_density)
        self.start_print()
        self.start_page_print()
        self.set_dimension(mono.height, mono.width)
        self.set_quantity(quantity)

        for pkt in packets:
            self._send_raw(pkt.to_bytes())

        self.end_page_print()
        # Poll print status briefly while label feeds (non-fatal if printer skips reply)
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            resp = self.get_print_status()
            if resp is None:
                break
            # In_PrintStatus (0xB3): [page_hi, page_lo, progress_pct, ...]
            if len(resp.data) >= 3 and resp.data[2] >= 100:
                break
            time.sleep(0.25)
        self.end_print()
        return self.bytes_sent
