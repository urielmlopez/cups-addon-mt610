#!/usr/bin/env python3
"""Background Bluetooth RFCOMM spooler worker for the iDPRT MT610.

Watches /data/spool/*.bin (oldest-first / FIFO). When no files are queued it
sleeps without making any Bluetooth calls. When a file is queued it connects
over AF_BLUETOOTH / BTPROTO_RFCOMM channel 1, streams the file once, and
deletes the .bin file as soon as bytes_sent > 0 so a job can never print twice.
"""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time

OPTIONS_PATH = "/data/options.json"
SPOOL_DIR = "/data/spool"
STATUS_PATH = "/run/mt610-spooler-status.json"
RECENT_JOBS_PATH = "/run/mt610-recent-jobs.json"
RECENT_WINDOW_S = 120

DEFAULT_CHANNEL = 1
CONNECT_TIMEOUT_S = 12
SEND_TIMEOUT_S = 60
SDP_TIMEOUT_S = 8
IDLE_POLL_S = 2
OFFLINE_RETRY_S = 15
OFFLINE_LOG_INTERVAL_S = 300
BETWEEN_JOBS_S = 2
POST_SEND_FLUSH_S = 0.5
CHUNK_SIZE = 4096

MAC_HEX_RE = re.compile(r"^[0-9A-Fa-f]{12}$")
CHANNEL_RE = re.compile(r"Channel:\s*(\d+)", re.IGNORECASE)

_stop_event = threading.Event()


def _handle_signal(signum, _frame):
    log(f"Received signal {signum}; shutting down spooler.")
    _stop_event.set()


def log(msg: str) -> None:
    print(f"[mt610-spooler] {msg}", flush=True)


def normalize_mac(raw: str) -> str | None:
    compact = raw.strip().replace(":", "").replace("-", "").upper()
    if MAC_HEX_RE.match(compact):
        return ":".join(compact[i:i + 2] for i in range(0, 12, 2))
    return None


def load_configured_mac() -> str | None:
    try:
        with open(OPTIONS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        raw = str(data.get("bluetooth_mac") or "").strip()
        if raw:
            mac = normalize_mac(raw)
            if mac:
                return mac
            log(f"Warning: invalid bluetooth_mac '{raw}' in {OPTIONS_PATH}")
    except FileNotFoundError:
        return None
    except Exception as exc:
        log(f"Warning: could not read {OPTIONS_PATH}: {exc}")
    return None


def list_pending_jobs() -> list[str]:
    try:
        entries = [
            os.path.join(SPOOL_DIR, name)
            for name in os.listdir(SPOOL_DIR)
            if name.endswith(".bin")
        ]
    except FileNotFoundError:
        return []
    except OSError as exc:
        log(f"Warning: unable to list {SPOOL_DIR}: {exc}")
        return []
    entries = [p for p in entries if os.path.isfile(p)]
    entries.sort()
    return entries


def utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sidecar_path_for(bin_path: str) -> str:
    base, _ = os.path.splitext(bin_path)
    return f"{base}.json"


def read_job_metadata(bin_path: str) -> dict:
    filename = os.path.basename(bin_path)
    meta_path = sidecar_path_for(bin_path)
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data.setdefault("filename", filename)
            return data
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        pass
    try:
        size_bytes = os.path.getsize(bin_path)
    except OSError:
        size_bytes = 0
    return {
        "filename": filename,
        "title": filename,
        "size_bytes": size_bytes,
    }


def write_status(
    state: str,
    queued_count: int,
    current_job: dict | None = None,
    last_printed_at: str | None = None,
    last_error: str | None = None,
) -> None:
    payload = {
        "state": state,
        "queued_count": queued_count,
        "current_job": current_job,
        "last_printed_at": last_printed_at,
        "last_error": last_error,
        "updated_at": utc_now_iso(),
    }
    tmp_path = f"{STATUS_PATH}.tmp"
    try:
        os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp_path, STATUS_PATH)
    except OSError as exc:
        log(f"Warning: could not write spooler status to {STATUS_PATH}: {exc}")


def record_recent_job(digest: str | None) -> None:
    if not digest:
        return
    now_ts = time.time()
    entries: list[dict] = []
    try:
        with open(RECENT_JOBS_PATH, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, list):
            entries = [
                e for e in loaded
                if isinstance(e, dict) and (now_ts - float(e.get("printed_at_ts") or 0)) <= RECENT_WINDOW_S
            ]
    except (FileNotFoundError, OSError, json.JSONDecodeError, ValueError):
        entries = []

    entries.append({"sha256": digest, "printed_at_ts": now_ts})
    tmp_path = f"{RECENT_JOBS_PATH}.tmp"
    try:
        os.makedirs(os.path.dirname(RECENT_JOBS_PATH), exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(entries[-50:], fh)
        os.replace(tmp_path, RECENT_JOBS_PATH)
    except OSError as exc:
        log(f"Warning: could not update {RECENT_JOBS_PATH}: {exc}")


def remove_spool_file(path: str) -> None:
    for target in (path, sidecar_path_for(path)):
        try:
            os.unlink(target)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log(f"Warning: failed to remove spool file {os.path.basename(target)}: {exc}")


def stream_file(sock: socket.socket, path: str) -> tuple[int, Exception | None]:
    bytes_sent = 0
    try:
        with open(path, "rb") as fh:
            while True:
                if _stop_event.is_set():
                    break
                chunk = fh.read(CHUNK_SIZE)
                if not chunk:
                    break
                view = memoryview(chunk)
                offset = 0
                while offset < len(chunk):
                    written = sock.send(view[offset:])
                    if written == 0:
                        raise ConnectionResetError("Bluetooth RFCOMM socket closed by printer")
                    offset += written
                    bytes_sent += written
    except (OSError, TimeoutError) as exc:
        return bytes_sent, exc
    return bytes_sent, None


def lookup_rfcomm_channel(mac: str) -> int:
    """Query BlueZ SDP for the Serial Port Profile (SPP / 0x1101) RFCOMM channel.

    Matches the exact 1.5.2 mt610bt SDP sequence: queries sdptool with an 8s
    timeout (which also pages the Classic BT link) and falls back to channel 1.
    """
    try:
        result = subprocess.run(
            ["sdptool", "search", "--bdaddr", mac, "SP"],
            capture_output=True,
            text=True,
            timeout=SDP_TIMEOUT_S,
            check=False,
        )
        output = result.stdout or ""
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return DEFAULT_CHANNEL

    blocks = re.split(r"(?=Service Name:)", output)
    fallback_channel: int | None = None
    for block in blocks:
        match = CHANNEL_RE.search(block)
        if not match:
            continue
        ch = int(match.group(1))
        if not (1 <= ch <= 30):
            continue
        if fallback_channel is None:
            fallback_channel = ch
        if re.search(r"(Serial Port|SPP|0x1101)", block, re.IGNORECASE):
            return ch

    if fallback_channel is not None:
        return fallback_channel

    return DEFAULT_CHANNEL


def process_job(
    mac: str,
    path: str,
    pending_count: int,
    last_printed_at: str | None = None,
    last_offline_count: int | None = None,
    last_offline_log_ts: float = 0.0,
) -> tuple[str, str | None, str | None, int | None, float]:
    """Attempt to deliver one spooled .bin file.

    Returns (result, last_printed_at, last_error, last_offline_count, last_offline_log_ts)
    where result is one of: "printed", "empty", "offline", "retry".
    """
    filename = os.path.basename(path)
    job_meta = read_job_metadata(path)
    try:
        file_size = os.path.getsize(path)
    except OSError:
        return "empty", last_printed_at, None, None, 0.0

    if file_size == 0:
        remove_spool_file(path)
        log(f"Removed empty spool file {filename}.")
        return "empty", last_printed_at, None, None, 0.0

    write_status(
        state="printing",
        queued_count=pending_count,
        current_job=job_meta,
        last_printed_at=last_printed_at,
        last_error=None,
    )

    channel = lookup_rfcomm_channel(mac)

    sock = None
    try:
        sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        sock.settimeout(CONNECT_TIMEOUT_S)
        sock.connect((mac, channel))
    except (OSError, TimeoutError) as exc:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        reason = getattr(exc, "strerror", None) or str(exc) or exc.__class__.__name__
        now = time.monotonic()
        should_log = (
            last_offline_count is None
            or pending_count != last_offline_count
            or (now - last_offline_log_ts) >= OFFLINE_LOG_INTERVAL_S
        )
        if should_log:
            log(f"Printer offline ({reason}; ch {channel}); {pending_count} job(s) waiting in spool...")
            last_offline_log_ts = now
        write_status(
            state="waiting_for_printer",
            queued_count=pending_count,
            current_job=job_meta,
            last_printed_at=last_printed_at,
            last_error=reason,
        )
        return "offline", last_printed_at, reason, pending_count, last_offline_log_ts

    bytes_sent = 0
    send_exc: Exception | None = None
    try:
        sock.settimeout(SEND_TIMEOUT_S)
        bytes_sent, send_exc = stream_file(sock, path)

        if send_exc is None and bytes_sent > 0:
            try:
                sock.shutdown(socket.SHUT_WR)
            except (OSError, TimeoutError) as exc:
                log(
                    f"Warning: post-send RFCOMM shutdown warning for {filename} "
                    f"({bytes_sent} bytes sent): {exc}"
                )
            time.sleep(POST_SEND_FLUSH_S)
        elif send_exc is not None and bytes_sent > 0:
            log(
                f"Warning: RFCOMM link closed after {bytes_sent} bytes for {filename}: "
                f"{send_exc}; removing job to prevent duplicate printing."
            )
    finally:
        try:
            sock.close()
        except (OSError, TimeoutError) as exc:
            log(f"Warning: post-send RFCOMM close warning for {filename}: {exc}")
        if bytes_sent > 0:
            record_recent_job(job_meta.get("sha256"))
            remove_spool_file(path)

    if bytes_sent > 0:
        printed_at = utc_now_iso()
        log(f"Printed {filename} ({bytes_sent} bytes) cleanly via RFCOMM channel {channel}.")
        remaining = len(list_pending_jobs())
        write_status(
            state="idle" if remaining == 0 else "printing",
            queued_count=remaining,
            current_job=None,
            last_printed_at=printed_at,
            last_error=None,
        )
        return "printed", printed_at, None, None, 0.0

    err_reason = getattr(send_exc, "strerror", None) or str(send_exc) or "send failed"
    now = time.monotonic()
    should_log = (
        last_offline_count is None
        or pending_count != last_offline_count
        or (now - last_offline_log_ts) >= OFFLINE_LOG_INTERVAL_S
    )
    if should_log:
        log(f"Warning: failed before sending any bytes for {filename}: {send_exc}; will retry.")
        last_offline_log_ts = now
    write_status(
        state="waiting_for_printer",
        queued_count=pending_count,
        current_job=job_meta,
        last_printed_at=last_printed_at,
        last_error=err_reason,
    )
    return "retry", last_printed_at, err_reason, pending_count, last_offline_log_ts


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    mac = load_configured_mac()
    if not mac:
        log("No valid bluetooth_mac configured; spooler exiting.")
        return 0

    os.makedirs(SPOOL_DIR, exist_ok=True)
    log(
        f"Started Bluetooth spooler for {mac} "
        f"(SDP+RFCOMM fallback ch {DEFAULT_CHANNEL}, timeout={CONNECT_TIMEOUT_S}s, spool={SPOOL_DIR})."
    )

    last_printed_at: str | None = None
    last_error: str | None = None
    last_offline_count: int | None = None
    last_offline_log_ts = 0.0
    write_status(
        state="idle",
        queued_count=len(list_pending_jobs()),
        current_job=None,
        last_printed_at=None,
        last_error=None,
    )

    while not _stop_event.is_set():
        pending = list_pending_jobs()
        if not pending:
            last_error = None
            last_offline_count = None
            last_offline_log_ts = 0.0
            write_status(
                state="idle",
                queued_count=0,
                current_job=None,
                last_printed_at=last_printed_at,
                last_error=None,
            )
            _stop_event.wait(IDLE_POLL_S)
            continue

        result, last_printed_at, last_error, last_offline_count, last_offline_log_ts = process_job(
            mac,
            pending[0],
            len(pending),
            last_printed_at=last_printed_at,
            last_offline_count=last_offline_count,
            last_offline_log_ts=last_offline_log_ts,
        )
        if result in ("offline", "retry"):
            _stop_event.wait(OFFLINE_RETRY_S)
        elif result in ("printed", "empty") and len(pending) > 1:
            _stop_event.wait(BETWEEN_JOBS_S)

    return 0


if __name__ == "__main__":
    sys.exit(main())
