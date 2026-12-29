#!/usr/bin/env python3
"""Background Bluetooth RFCOMM spooler worker for the iDPRT MT610.

Watches /data/spool/*.bin (oldest-first / FIFO). When no files are queued it
sleeps without making any Bluetooth calls. When a file is queued it resolves
the SPP RFCOMM channel (cached after SDP discovery, fallback channel 1),
connects over AF_BLUETOOTH / BTPROTO_RFCOMM, streams 4096-byte chunks at full
speed, auto-heals a wedged hci0 adapter (with cooldown), and deletes the
.bin + .json files as soon as bytes_sent > 0 so a job can never print twice.

Send SIGUSR1 to /run/mt610-spooler.pid to wake the worker immediately.
"""

import errno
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
PID_PATH = "/run/mt610-spooler.pid"
RECENT_JOBS_PATH = "/run/mt610-recent-jobs.json"
HOST_DBUS_SOCKET = "/run/dbus/system_bus_socket"
RECENT_WINDOW_S = 120

DEFAULT_CHANNEL = 1
CONNECT_TIMEOUT_S = 12
SEND_TIMEOUT_S = 60
SDP_TIMEOUT_S = 8
POST_SDP_SETTLE_S = 0.5
ECONNRESET_RETRY_DELAY_S = 1.0
IDLE_POLL_S = 2
OFFLINE_RETRY_S = 15
OFFLINE_LOG_INTERVAL_S = 300
BETWEEN_JOBS_S = 2
POST_SEND_FLUSH_S = 0.5
CHUNK_SIZE = 4096
BT_RESET_COOLDOWN_S = 120
BT_RESET_AFTER_FAILS = 4
BT_RESET_POWER_SLEEP_S = 2

MAC_HEX_RE = re.compile(r"^[0-9A-Fa-f]{12}$")
CHANNEL_RE = re.compile(r"Channel:\s*(\d+)", re.IGNORECASE)

_stop_event = threading.Event()
_wake_event = threading.Event()
_manual_retry_requested = False


def _handle_stop(signum, _frame):
    log(f"Received signal {signum}; shutting down spooler.")
    _stop_event.set()
    _wake_event.set()


def _handle_retry(_signum, _frame):
    global _manual_retry_requested
    _manual_retry_requested = True
    _wake_event.set()
    log("Manual retry requested via SIGUSR1; waking spooler immediately.")


def _wait_wakeable(timeout: float) -> None:
    _wake_event.wait(timeout)
    if not _stop_event.is_set():
        _wake_event.clear()


def log(msg: str) -> None:
    print(f"[mt610-spooler] {msg}", flush=True)


def utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def write_pidfile() -> None:
    try:
        os.makedirs(os.path.dirname(PID_PATH), exist_ok=True)
        with open(PID_PATH, "w", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()}\n")
    except OSError as exc:
        log(f"Warning: could not write PID file {PID_PATH}: {exc}")


def remove_pidfile() -> None:
    try:
        with open(PID_PATH, "r", encoding="utf-8") as fh:
            owner = fh.read().strip()
        if owner == str(os.getpid()):
            os.unlink(PID_PATH)
    except OSError:
        pass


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


def remove_spool_file(path: str) -> None:
    for target in (path, sidecar_path_for(path)):
        try:
            os.unlink(target)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log(f"Warning: failed to remove spool file {os.path.basename(target)}: {exc}")


def reset_bluetooth_adapter(reason: str) -> bool:
    """Power-cycle hci0 via bluetoothctl (fallback: hciconfig hci0 reset)."""
    log(f"Resetting Bluetooth adapter to clear wedged state (reason: {reason})")
    env = os.environ.copy()
    if os.path.exists(HOST_DBUS_SOCKET):
        env["DBUS_SYSTEM_BUS_ADDRESS"] = f"unix:path={HOST_DBUS_SOCKET}"

    try:
        r_off = subprocess.run(
            ["bluetoothctl", "power", "off"],
            capture_output=True,
            text=True,
            timeout=8,
            env=env,
            check=False,
        )
        time.sleep(BT_RESET_POWER_SLEEP_S)
        r_on = subprocess.run(
            ["bluetoothctl", "power", "on"],
            capture_output=True,
            text=True,
            timeout=8,
            env=env,
            check=False,
        )
        time.sleep(BT_RESET_POWER_SLEEP_S)
        if r_off.returncode == 0 and r_on.returncode == 0:
            log("Bluetooth adapter reset complete via bluetoothctl.")
            return True
        err = (r_on.stderr or r_off.stderr or r_on.stdout or r_off.stdout or "").strip()
        log(f"Warning: bluetoothctl power cycle returned non-zero ({err}); trying hciconfig hci0 reset.")
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        log(f"Warning: bluetoothctl reset failed ({exc}); trying hciconfig hci0 reset.")

    try:
        r_hci = subprocess.run(
            ["hciconfig", "hci0", "reset"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        time.sleep(BT_RESET_POWER_SLEEP_S)
        if r_hci.returncode == 0:
            log("Bluetooth adapter reset complete via hciconfig hci0 reset.")
            return True
        err = (r_hci.stderr or r_hci.stdout or "").strip()
        log(f"Warning: hciconfig hci0 reset failed (rc={r_hci.returncode}): {err}")
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        log(f"Warning: hciconfig hci0 reset failed ({exc}).")
    return False


def lookup_rfcomm_channel(mac: str) -> tuple[int, bool, bool]:
    """Query BlueZ SDP for the SPP (0x1101) RFCOMM channel.

    Returns (channel, discovered_via_sdp, hit_ealready). Falls back to DEFAULT_CHANNEL (1).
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
        combined = f"{output}\n{result.stderr or ''}"
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return DEFAULT_CHANNEL, False, False

    hit_ealready = bool(re.search(r"(Operation already in progress|EALREADY)", combined, re.IGNORECASE))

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
            return ch, True, hit_ealready

    if fallback_channel is not None:
        return fallback_channel, True, hit_ealready

    return DEFAULT_CHANNEL, False, hit_ealready


def check_bluez_pairing(mac: str) -> str | None:
    """Check host BlueZ pairing/trust state on ECONNRESET and auto-trust if known."""
    if not os.path.exists(HOST_DBUS_SOCKET):
        return None
    env = os.environ.copy()
    env["DBUS_SYSTEM_BUS_ADDRESS"] = f"unix:path={HOST_DBUS_SOCKET}"
    try:
        res = subprocess.run(
            ["bluetoothctl", "info", mac],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            check=False,
        )
        out = res.stdout or ""
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None

    if not out.strip() or "not available" in out.lower():
        return (
            f"BlueZ hint: {mac} is not known/paired on host BlueZ — run "
            f"'bluetoothctl pair {mac}' & 'bluetoothctl trust {mac}' once, or "
            "ensure no phone is actively connected to the MT610."
        )

    paired = bool(re.search(r"Paired:\s*yes", out, re.IGNORECASE))
    trusted = bool(re.search(r"Trusted:\s*yes", out, re.IGNORECASE))
    if not trusted:
        try:
            t_res = subprocess.run(
                ["bluetoothctl", "trust", mac],
                capture_output=True,
                text=True,
                timeout=5,
                env=env,
                check=False,
            )
            if t_res.returncode == 0:
                return f"Auto-trusted {mac} in host BlueZ."
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            pass

    if not paired:
        return (
            f"BlueZ hint: {mac} is not paired on host BlueZ — run "
            f"'bluetoothctl pair {mac}' & 'bluetoothctl trust {mac}' once, or "
            "ensure no phone is actively connected to the MT610."
        )

    return None


def _connect_once(mac: str, channel: int) -> tuple[socket.socket | None, Exception | None]:
    sock = None
    try:
        sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        sock.settimeout(CONNECT_TIMEOUT_S)
        sock.connect((mac, channel))
        return sock, None
    except (OSError, TimeoutError) as exc:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        return None, exc


def stream_file(sock: socket.socket, path: str) -> tuple[int, Exception | None]:
    """Stream raster data in 4096-byte chunks with no artificial pacing delay."""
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
                        raise ConnectionResetError(
                            errno.ECONNRESET, "Bluetooth RFCOMM socket closed by printer"
                        )
                    offset += written
                    bytes_sent += written
    except (OSError, TimeoutError) as exc:
        return bytes_sent, exc
    return bytes_sent, None


def process_job(
    mac: str,
    path: str,
    pending_count: int,
    last_printed_at: str | None = None,
    last_offline_count: int | None = None,
    last_offline_log_ts: float = 0.0,
    cached_channel: int | None = None,
    force_log: bool = False,
    consecutive_connect_fails: int = 0,
    last_bt_reset_ts: float | None = None,
) -> tuple[str, str | None, str | None, int | None, float, int | None, int, float | None]:
    """Attempt to deliver one spooled .bin file.

    Returns:
        (result, last_printed_at, last_error, last_offline_count,
         last_offline_log_ts, cached_channel, consecutive_connect_fails,
         last_bt_reset_ts)
    """
    filename = os.path.basename(path)
    job_meta = read_job_metadata(path)
    try:
        file_size = os.path.getsize(path)
    except OSError:
        return "empty", last_printed_at, None, None, 0.0, cached_channel, consecutive_connect_fails, last_bt_reset_ts

    if file_size == 0:
        remove_spool_file(path)
        log(f"Removed empty spool file {filename}.")
        return "empty", last_printed_at, None, None, 0.0, cached_channel, consecutive_connect_fails, last_bt_reset_ts

    # Never report "printing" before sock.connect() actually succeeds.
    write_status(
        state="connecting",
        queued_count=pending_count,
        current_job=job_meta,
        last_printed_at=last_printed_at,
        last_error=None,
    )

    def can_reset_bt() -> bool:
        return last_bt_reset_ts is None or (time.monotonic() - last_bt_reset_ts) >= BT_RESET_COOLDOWN_S

    ran_sdp = False
    sdp_ealready = False
    if cached_channel is not None:
        channel = cached_channel
    else:
        channel, discovered, sdp_ealready = lookup_rfcomm_channel(mac)
        ran_sdp = True
        if sdp_ealready and can_reset_bt() and not _stop_event.is_set():
            reset_bluetooth_adapter("sdptool EALREADY (Operation already in progress)")
            last_bt_reset_ts = time.monotonic()
            consecutive_connect_fails = 0
            channel, discovered, sdp_ealready = lookup_rfcomm_channel(mac)
        if discovered:
            cached_channel = channel
            log(f"SDP resolved SPP RFCOMM channel {channel} for {mac}.")
        if POST_SDP_SETTLE_S > 0:
            time.sleep(POST_SDP_SETTLE_S)

    sock, conn_exc = _connect_once(mac, channel)

    # If connect hits ECONNRESET right after sdptool teardown, retry once directly.
    if (
        sock is None
        and ran_sdp
        and getattr(conn_exc, "errno", None) == errno.ECONNRESET
        and not _stop_event.is_set()
    ):
        log(
            f"connect(ch={channel}) hit ECONNRESET right after SDP lookup; "
            f"retrying once in {ECONNRESET_RETRY_DELAY_S}s..."
        )
        time.sleep(ECONNRESET_RETRY_DELAY_S)
        sock, conn_exc = _connect_once(mac, channel)

    if sock is None:
        err_no = getattr(conn_exc, "errno", None)
        reason = getattr(conn_exc, "strerror", None) or str(conn_exc) or conn_exc.__class__.__name__
        is_ealready = err_no == errno.EALREADY or "already in progress" in str(conn_exc).lower()
        consecutive_connect_fails += 1

        if (
            can_reset_bt()
            and not _stop_event.is_set()
            and (is_ealready or consecutive_connect_fails >= BT_RESET_AFTER_FAILS)
        ):
            reset_reason = (
                f"connect EALREADY (errno {errno.EALREADY})"
                if is_ealready
                else f"{consecutive_connect_fails} consecutive failed attempts ({reason})"
            )
            reset_bluetooth_adapter(reset_reason)
            last_bt_reset_ts = time.monotonic()
            consecutive_connect_fails = 0
            sock, conn_exc = _connect_once(mac, channel)
            if sock is None:
                err_no = getattr(conn_exc, "errno", None)
                reason = getattr(conn_exc, "strerror", None) or str(conn_exc) or conn_exc.__class__.__name__

    if sock is None:
        phase_err = f"connect(ch={channel}): {reason}"
        now = time.monotonic()
        should_log = (
            force_log
            or last_offline_count is None
            or pending_count != last_offline_count
            or (now - last_offline_log_ts) >= OFFLINE_LOG_INTERVAL_S
        )
        if should_log:
            log(
                f"Printer offline during connect(ch={channel}, errno={err_no}): {reason}; "
                f"{pending_count} job(s) waiting in spool..."
            )
            if err_no == errno.ECONNRESET:
                hint = check_bluez_pairing(mac)
                if hint:
                    log(hint)
            last_offline_log_ts = now
        write_status(
            state="waiting_for_printer",
            queued_count=pending_count,
            current_job=job_meta,
            last_printed_at=last_printed_at,
            last_error=phase_err,
        )
        return (
            "offline",
            last_printed_at,
            phase_err,
            pending_count,
            last_offline_log_ts,
            cached_channel,
            consecutive_connect_fails,
            last_bt_reset_ts,
        )

    # Connected — NOW transition dashboard state to "printing" and clear fail counter.
    consecutive_connect_fails = 0
    write_status(
        state="printing",
        queued_count=pending_count,
        current_job=job_meta,
        last_printed_at=last_printed_at,
        last_error=None,
    )
    log(f"Connected to {mac} on RFCOMM channel {channel}; streaming {filename} ({file_size} bytes)...")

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
                    f"(ch={channel}, bytes_sent={bytes_sent}/{file_size}): {exc}"
                )
            time.sleep(POST_SEND_FLUSH_S)
        elif send_exc is not None and bytes_sent > 0:
            err_no = getattr(send_exc, "errno", None)
            reason = getattr(send_exc, "strerror", None) or str(send_exc)
            log(
                f"Warning: send(ch={channel}, bytes_sent={bytes_sent}/{file_size}, errno={err_no}): "
                f"{reason} for {filename}; removing job to prevent duplicate printing."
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
        log(f"Printed {filename} ({bytes_sent}/{file_size} bytes) cleanly via RFCOMM channel {channel}.")
        remaining = len(list_pending_jobs())
        write_status(
            state="idle" if remaining == 0 else "waiting_for_printer",
            queued_count=remaining,
            current_job=None,
            last_printed_at=printed_at,
            last_error=None,
        )
        return "printed", printed_at, None, None, 0.0, cached_channel, 0, last_bt_reset_ts

    err_no = getattr(send_exc, "errno", None)
    err_reason = getattr(send_exc, "strerror", None) or str(send_exc) or "send failed"
    phase_err = f"send(ch={channel}, bytes_sent=0/{file_size}): {err_reason}"
    now = time.monotonic()
    should_log = (
        force_log
        or last_offline_count is None
        or pending_count != last_offline_count
        or (now - last_offline_log_ts) >= OFFLINE_LOG_INTERVAL_S
    )
    if should_log:
        log(
            f"Warning: send(ch={channel}, bytes_sent=0/{file_size}, errno={err_no}): "
            f"{err_reason} for {filename}; will retry."
        )
        if err_no == errno.ECONNRESET:
            hint = check_bluez_pairing(mac)
            if hint:
                log(hint)
        last_offline_log_ts = now
    write_status(
        state="waiting_for_printer",
        queued_count=pending_count,
        current_job=job_meta,
        last_printed_at=last_printed_at,
        last_error=phase_err,
    )
    return (
        "retry",
        last_printed_at,
        phase_err,
        pending_count,
        last_offline_log_ts,
        cached_channel,
        consecutive_connect_fails,
        last_bt_reset_ts,
    )


def main() -> int:
    global _manual_retry_requested

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, _handle_retry)

    mac = load_configured_mac()
    if not mac:
        log("No valid bluetooth_mac configured; spooler exiting.")
        return 0

    os.makedirs(SPOOL_DIR, exist_ok=True)
    write_pidfile()
    log(
        f"Started Bluetooth spooler for {mac} "
        f"(SDP cached + fallback ch {DEFAULT_CHANNEL}, timeout={CONNECT_TIMEOUT_S}s, "
        f"chunk={CHUNK_SIZE}B, auto_reset_after={BT_RESET_AFTER_FAILS} fails, "
        f"cooldown={BT_RESET_COOLDOWN_S}s, spool={SPOOL_DIR})."
    )

    last_printed_at: str | None = None
    last_error: str | None = None
    last_offline_count: int | None = None
    last_offline_log_ts = 0.0
    cached_channel: int | None = None
    consecutive_connect_fails = 0
    last_bt_reset_ts: float | None = None

    try:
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
                consecutive_connect_fails = 0
                _manual_retry_requested = False
                write_status(
                    state="idle",
                    queued_count=0,
                    current_job=None,
                    last_printed_at=last_printed_at,
                    last_error=None,
                )
                _wait_wakeable(IDLE_POLL_S)
                continue

            force_log = _manual_retry_requested
            _manual_retry_requested = False

            (
                result,
                last_printed_at,
                last_error,
                last_offline_count,
                last_offline_log_ts,
                cached_channel,
                consecutive_connect_fails,
                last_bt_reset_ts,
            ) = process_job(
                mac,
                pending[0],
                len(pending),
                last_printed_at=last_printed_at,
                last_offline_count=last_offline_count,
                last_offline_log_ts=last_offline_log_ts,
                cached_channel=cached_channel,
                force_log=force_log,
                consecutive_connect_fails=consecutive_connect_fails,
                last_bt_reset_ts=last_bt_reset_ts,
            )
            if result in ("offline", "retry"):
                _wait_wakeable(OFFLINE_RETRY_S)
            elif result in ("printed", "empty") and len(pending) > 1:
                _wait_wakeable(BETWEEN_JOBS_S)
    finally:
        remove_pidfile()

    return 0


if __name__ == "__main__":
    sys.exit(main())
