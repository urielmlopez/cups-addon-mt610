#!/usr/bin/env python3
"""Multi-printer background Bluetooth RFCOMM spooler worker.

Watches /data/spool/ for:
  - iDPRT MT610 raw raster jobs: /data/spool/*.bin
  - NIIMBOT B1/D110 label jobs:  /data/spool/<queue>/*.png

Preserves all 1.6.4 reliability guarantees:
  - Zero idle Bluetooth traffic when no jobs are waiting.
  - Per-MAC retry backoff so an offline printer never blocks an online one.
  - 4096-byte unthrottled streaming (0ms pacing delay) for MT610.
  - SDP SPP channel caching + 0.5s settle delay + ECONNRESET single retry.
  - Auto-healing hci0 power-cycle on EALREADY or 4 consecutive failures
    (shared 120s cooldown across all printers).
  - Immediate payload + .json sidecar deletion once bytes_sent > 0 so a job
    can never print twice.
  - SIGUSR1 on /run/mt610-spooler.pid wakes the worker immediately.
"""

from __future__ import annotations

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

_LIB_DIR = "/usr/local/lib/niimbot"
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

try:
    from niimbot_client import MODEL_SPECS, NiimbotBLEClient, NiimbotRFCOMMClient
except ImportError:
    MODEL_SPECS = {
        "b1": {"name": "NIIMBOT B1", "max_width": 384, "density": 3, "label_type": 1, "queue": "NIIMBOT_B1"},
        "d110": {"name": "NIIMBOT D110", "max_width": 96, "density": 2, "label_type": 1, "queue": "NIIMBOT_D110"},
    }
    NiimbotRFCOMMClient = None
    NiimbotBLEClient = None

OPTIONS_PATH = "/data/options.json"
SETTINGS_PATH = "/config/printer_settings.json"
SPOOL_DIR = "/data/spool"
STATUS_PATH = "/run/mt610-spooler-status.json"
PID_PATH = "/run/mt610-spooler.pid"
RECENT_JOBS_PATH = "/run/mt610-recent-jobs.json"
HOST_DBUS_SOCKET = "/run/dbus/system_bus_socket"
RECENT_WINDOW_S = 120

DEFAULT_CHANNEL = 1
CONNECT_TIMEOUT_S = 12
SEND_TIMEOUT_S = 60
NIIMBOT_IO_TIMEOUT_S = 5.0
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
    _wake_event.wait(max(0.0, timeout))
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


def load_configured_printers() -> dict[str, str]:
    """Return mapping of printer_type -> normalized MAC address."""
    mapping: dict[str, str] = {}
    try:
        with open(OPTIONS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return mapping
    except FileNotFoundError:
        return mapping
    except Exception as exc:
        log(f"Warning: could not read {OPTIONS_PATH}: {exc}")
        return mapping

    for opt_key, ptype in (
        ("bluetooth_mac", "mt610"),
        ("niimbot_b1_mac", "niimbot_b1"),
        ("niimbot_d110_mac", "niimbot_d110"),
    ):
        raw = str(data.get(opt_key) or "").strip()
        if not raw:
            continue
        mac = normalize_mac(raw)
        if mac:
            mapping[ptype] = mac
        else:
            log(f"Warning: invalid {opt_key} '{raw}' in {OPTIONS_PATH}")
    return mapping


def sidecar_path_for(payload_path: str) -> str:
    base, _ = os.path.splitext(payload_path)
    return f"{base}.json"


def read_job_metadata(payload_path: str) -> dict:
    filename = os.path.basename(payload_path)
    meta_path = sidecar_path_for(payload_path)
    data: dict = {}
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data = loaded
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        data = {}

    if "size_bytes" not in data:
        try:
            data["size_bytes"] = os.path.getsize(payload_path)
        except OSError:
            data["size_bytes"] = 0
    data.setdefault("filename", filename)
    data.setdefault("title", filename)

    if "printer_type" not in data:
        if payload_path.endswith(".png"):
            low = payload_path.lower()
            if "d110" in low:
                data["printer_type"] = "niimbot_d110"
                data.setdefault("model", "d110")
            else:
                data["printer_type"] = "niimbot_b1"
                data.setdefault("model", "b1")
        else:
            data["printer_type"] = "mt610"
    return data


def write_status(
    state: str,
    queued_count: int,
    current_job: dict | None = None,
    last_printed_at: str | None = None,
    last_error: str | None = None,
    printers_status: dict | None = None,
    active_printer: str | None = None,
    active_mac: str | None = None,
) -> None:
    if active_printer is None and isinstance(current_job, dict):
        active_printer = current_job.get("queue")
    if active_mac is None and isinstance(current_job, dict):
        active_mac = current_job.get("mac")

    payload = {
        "state": state,
        "queued_count": queued_count,
        "current_job": current_job,
        "active_printer": active_printer,
        "active_mac": active_mac,
        "last_printed_at": last_printed_at,
        "last_error": last_error,
        "updated_at": utc_now_iso(),
    }
    if printers_status is not None:
        payload["printers"] = printers_status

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
    """List pending MT610 (.bin) and NIIMBOT (<queue>/*.png) jobs sorted FIFO."""
    found: list[tuple[str, str]] = []
    try:
        top_entries = os.listdir(SPOOL_DIR)
    except FileNotFoundError:
        return []
    except OSError as exc:
        log(f"Warning: unable to list {SPOOL_DIR}: {exc}")
        return []

    for name in top_entries:
        full = os.path.join(SPOOL_DIR, name)
        if os.path.isfile(full) and name.endswith(".bin"):
            found.append((name, full))
        elif os.path.isdir(full):
            try:
                for sub_name in os.listdir(full):
                    sub_full = os.path.join(full, sub_name)
                    if os.path.isfile(sub_full) and sub_name.endswith(".png"):
                        found.append((sub_name, sub_full))
            except OSError:
                continue

    found.sort(key=lambda item: item[0])
    return [item[1] for item in found]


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
            "ensure no phone is actively connected to the printer."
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
            "ensure no phone is actively connected to the printer."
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
    """Stream raw MT610 raster data in 4096-byte chunks with 0ms pacing delay."""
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


def load_printer_settings(queue: str | None) -> dict:
    if not queue:
        return {}
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get(queue), dict):
            return data[queue]
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        pass
    return {}


def stream_niimbot_png(
    sock: socket.socket, path: str, model: str, queue: str | None = None
) -> tuple[int, Exception | None, bool, str]:
    """Stream a rendered monochrome PNG label to a NIIMBOT B1 or D110 over RFCOMM.

    Returns (bytes_sent, send_exc, probe_zero_ack, rx_hex_summary).
    For D110, probes RFCOMM with heartbeat (0xDC) / get_info (0x40) first so
    units that return 0 ACKs immediately fall back to BLE GATT without stalling.
    """
    if NiimbotRFCOMMClient is None:
        return 0, RuntimeError("niimbot_client module not available"), False, "none"
    from PIL import Image

    settings = load_printer_settings(queue)
    spec = MODEL_SPECS.get(model, {})
    raw_darkness = settings.get("darkness")
    try:
        density = int(raw_darkness) if raw_darkness is not None else int(spec.get("density", 3))
    except (TypeError, ValueError):
        density = int(spec.get("density", 3))

    client = NiimbotRFCOMMClient(sock, model=model, log_fn=log, io_timeout=NIIMBOT_IO_TIMEOUT_S)
    if model == "d110":
        try:
            got_reply, _raw = client.probe_rfcomm(timeout=2.0)
        except (OSError, TimeoutError, Exception) as exc:
            log(f"Warning: NIIMBOT D110 RFCOMM probe failed ({exc}); triggering BLE GATT fallback.")
            return 0, exc, True, client.rx_hex_summary()
        if not got_reply:
            return 0, None, True, client.rx_hex_summary()

    try:
        with Image.open(path) as img:
            log(
                f"Sending NIIMBOT {model.upper()} label via RFCOMM ({img.width}x{img.height}, "
                f"density={density}, protocol={client.protocol}, io_timeout={NIIMBOT_IO_TIMEOUT_S:.1f}s)..."
            )
            client.print_image(img, density=density)
    except (OSError, TimeoutError, Exception) as exc:
        log(
            f"Warning: NIIMBOT {model.upper()} error at step={client.last_step} "
            f"(rows_sent={client.rows_sent}/{client.rows_total}, bytes_sent={client.bytes_sent}): {exc}"
        )
        return client.bytes_sent, exc, False, client.rx_hex_summary()
    return client.bytes_sent, None, False, client.rx_hex_summary()


def stream_niimbot_ble(
    mac: str, path: str, model: str, queue: str | None = None, on_connected=None
) -> tuple[int, Exception | None, str]:
    """Stream a rendered monochrome PNG label to a NIIMBOT printer over BLE GATT (bleak).

    Returns (bytes_sent, send_exc, rx_hex_summary).
    """
    if NiimbotBLEClient is None:
        return 0, RuntimeError("NiimbotBLEClient (bleak) is not available"), "none"
    from PIL import Image

    settings = load_printer_settings(queue)
    spec = MODEL_SPECS.get(model, {})
    raw_darkness = settings.get("darkness")
    try:
        density = int(raw_darkness) if raw_darkness is not None else int(spec.get("density", 2))
    except (TypeError, ValueError):
        density = int(spec.get("density", 2))

    client = NiimbotBLEClient(mac, model=model, log_fn=log, io_timeout=NIIMBOT_IO_TIMEOUT_S)
    try:
        with Image.open(path) as img:
            log(
                f"Sending NIIMBOT {model.upper()} label via BLE GATT ({img.width}x{img.height}, "
                f"density={density}, protocol={client.protocol})..."
            )
            client.print_image(img, density=density, on_connected=on_connected)
    except Exception as exc:
        log(
            f"Warning: NIIMBOT {model.upper()} BLE error at step={client.last_step} "
            f"(rows_sent={client.rows_sent}/{client.rows_total}, bytes_sent={client.bytes_sent}): {exc}"
        )
        return client.bytes_sent, exc, client.rx_hex_summary()
    return client.bytes_sent, None, client.rx_hex_summary()


def _resolve_job_target(job_meta: dict, configured: dict[str, str]) -> tuple[str, str | None, str]:
    """Return (printer_type, mac, model_label)."""
    ptype = str(job_meta.get("printer_type") or "mt610")
    mac = normalize_mac(str(job_meta.get("mac") or "")) if job_meta.get("mac") else configured.get(ptype)
    if ptype == "niimbot_b1":
        return ptype, mac, "b1"
    if ptype == "niimbot_d110":
        return ptype, mac, "d110"
    return "mt610", mac, "mt610"


def process_job(
    path: str,
    pending_count: int,
    configured: dict[str, str],
    mac_state: dict[str, dict],
    last_printed_at: str | None = None,
    last_bt_reset_ts: float | None = None,
    force_log: bool = False,
) -> tuple[str, str | None, str | None, float | None]:
    """Attempt to deliver one spooled job (.bin for MT610 or .png for NIIMBOT).

    Returns (result, last_printed_at, last_error, last_bt_reset_ts).
    """
    filename = os.path.basename(path)
    job_meta = read_job_metadata(path)
    ptype, mac, model = _resolve_job_target(job_meta, configured)

    try:
        file_size = os.path.getsize(path)
    except OSError:
        return "empty", last_printed_at, None, last_bt_reset_ts

    if file_size == 0:
        remove_spool_file(path)
        log(f"Removed empty spool file {filename}.")
        return "empty", last_printed_at, None, last_bt_reset_ts

    if not mac:
        reason = f"no Bluetooth MAC configured for {ptype}"
        log(f"Warning: skipping {filename} ({reason}).")
        return "offline", last_printed_at, reason, last_bt_reset_ts

    printer_name = str(
        job_meta.get("queue")
        or (
            "NIIMBOT_B1"
            if ptype == "niimbot_b1"
            else "NIIMBOT_D110"
            if ptype == "niimbot_d110"
            else "iDPRT_MT610"
        )
    )
    job_meta["queue"] = printer_name
    job_meta["mac"] = mac

    ms = mac_state.setdefault(
        mac,
        {
            "cached_channel": None,
            "consecutive_fails": 0,
            "last_offline_count": None,
            "last_offline_log_ts": 0.0,
            "next_retry_at": 0.0,
        },
    )

    write_status(
        state="connecting",
        queued_count=pending_count,
        current_job=job_meta,
        last_printed_at=last_printed_at,
        last_error=None,
        active_printer=printer_name,
        active_mac=mac,
    )

    def can_reset_bt() -> bool:
        return last_bt_reset_ts is None or (time.monotonic() - last_bt_reset_ts) >= BT_RESET_COOLDOWN_S

    # Use BLE GATT FIRST for dual-mode NIIMBOT D110 so BlueZ never caches the
    # shared MAC (e.g. 06:15:EA:F7:A8:C1) as Classic BR/EDR before BLE scanning.
    ble_attempted = False
    ble_fail_reason: str | None = None
    if model == "d110" and not _stop_event.is_set():
        ble_attempted = True
        log(f"Attempting BLE GATT first for {printer_name} ({mac})...")

        def _mark_ble_printing() -> None:
            write_status(
                state="printing",
                queued_count=pending_count,
                current_job=job_meta,
                last_printed_at=last_printed_at,
                last_error=None,
                active_printer=printer_name,
                active_mac=mac,
            )

        ble_bytes, ble_exc, ble_rx = stream_niimbot_ble(
            mac, path, "d110", queue=printer_name, on_connected=_mark_ble_printing
        )
        if ble_bytes > 0:
            if ble_exc is not None:
                log(
                    f"Warning: BLE send[{ptype}](bytes_sent={ble_bytes}): {ble_exc} for {filename}; "
                    "removing job to prevent duplicate printing."
                )
            record_recent_job(job_meta.get("sha256"))
            remove_spool_file(path)
            printed_at = utc_now_iso()
            ms["consecutive_fails"] = 0
            ms["next_retry_at"] = 0.0
            ms["last_offline_count"] = None
            ms["last_offline_log_ts"] = 0.0
            log(
                f"Printed [{ptype}] {filename} ({ble_bytes} bytes) cleanly "
                f"via BLE GATT (transport=BLE GATT, rx={ble_rx})."
            )
            remaining = len(list_pending_jobs())
            write_status(
                state="idle" if remaining == 0 else "waiting_for_printer",
                queued_count=remaining,
                current_job=None,
                last_printed_at=printed_at,
                last_error=None,
                active_printer=None,
                active_mac=None,
            )
            return "printed", printed_at, None, last_bt_reset_ts
        ble_fail_reason = getattr(ble_exc, "strerror", None) or str(ble_exc) or "BLE GATT failed"
        log(f"NIIMBOT D110 BLE GATT failed ({ble_fail_reason}); falling back to Classic RFCOMM...")

    ran_sdp = False
    sdp_ealready = False
    if ms["cached_channel"] is not None:
        channel = ms["cached_channel"]
    else:
        channel, discovered, sdp_ealready = lookup_rfcomm_channel(mac)
        ran_sdp = True
        if sdp_ealready and can_reset_bt() and not _stop_event.is_set():
            reset_bluetooth_adapter(f"sdptool EALREADY for {mac}")
            last_bt_reset_ts = time.monotonic()
            ms["consecutive_fails"] = 0
            channel, discovered, sdp_ealready = lookup_rfcomm_channel(mac)
        if discovered:
            ms["cached_channel"] = channel
            log(f"SDP resolved SPP RFCOMM channel {channel} for {mac} ({ptype}).")
        if POST_SDP_SETTLE_S > 0:
            time.sleep(POST_SDP_SETTLE_S)

    sock, conn_exc = _connect_once(mac, channel)

    if (
        sock is None
        and ran_sdp
        and getattr(conn_exc, "errno", None) == errno.ECONNRESET
        and not _stop_event.is_set()
    ):
        log(
            f"connect(ch={channel}, mac={mac}) hit ECONNRESET right after SDP lookup; "
            f"retrying once in {ECONNRESET_RETRY_DELAY_S}s..."
        )
        time.sleep(ECONNRESET_RETRY_DELAY_S)
        sock, conn_exc = _connect_once(mac, channel)

    if sock is None:
        err_no = getattr(conn_exc, "errno", None)
        reason = getattr(conn_exc, "strerror", None) or str(conn_exc) or conn_exc.__class__.__name__
        is_ealready = err_no == errno.EALREADY or "already in progress" in str(conn_exc).lower()

        # For D110, try BLE GATT fallback only if BLE wasn't already tried first.
        if model == "d110" and not ble_attempted and not is_ealready and not _stop_event.is_set():
            queue_name = str(job_meta.get("queue") or "NIIMBOT_D110")
            log(f"D110 RFCOMM connect failed ({reason}); attempting BLE GATT fallback...")
            write_status(
                state="printing",
                queued_count=pending_count,
                current_job=job_meta,
                last_printed_at=last_printed_at,
                last_error=None,
                active_printer=printer_name,
                active_mac=mac,
            )
            ble_bytes, ble_exc, ble_rx = stream_niimbot_ble(mac, path, "d110", queue=queue_name)
            if ble_bytes > 0:
                if ble_exc is not None:
                    log(
                        f"Warning: BLE send[{ptype}](bytes_sent={ble_bytes}): {ble_exc} for {filename}; "
                        "removing job to prevent duplicate printing."
                    )
                record_recent_job(job_meta.get("sha256"))
                remove_spool_file(path)
                printed_at = utc_now_iso()
                ms["consecutive_fails"] = 0
                ms["next_retry_at"] = 0.0
                ms["last_offline_count"] = None
                ms["last_offline_log_ts"] = 0.0
                log(
                    f"Printed [{ptype}] {filename} ({ble_bytes} bytes) cleanly "
                    f"via BLE GATT (transport=BLE GATT, rx={ble_rx})."
                )
                remaining = len(list_pending_jobs())
                write_status(
                    state="idle" if remaining == 0 else "waiting_for_printer",
                    queued_count=remaining,
                    current_job=None,
                    last_printed_at=printed_at,
                    last_error=None,
                    active_printer=None,
                    active_mac=None,
                )
                return "printed", printed_at, None, last_bt_reset_ts
            ble_reason = getattr(ble_exc, "strerror", None) or str(ble_exc) or "BLE GATT failed"
            reason = f"{reason}; BLE GATT: {ble_reason}"
        elif ble_fail_reason:
            reason = f"BLE GATT: {ble_fail_reason}; RFCOMM: {reason}"

        ms["consecutive_fails"] += 1

        if (
            can_reset_bt()
            and not _stop_event.is_set()
            and (is_ealready or ms["consecutive_fails"] >= BT_RESET_AFTER_FAILS)
        ):
            reset_reason = (
                f"connect EALREADY (errno {errno.EALREADY}) for {ptype}"
                if is_ealready
                else f"{ms['consecutive_fails']} consecutive failed attempts for {ptype} ({reason})"
            )
            reset_bluetooth_adapter(reset_reason)
            last_bt_reset_ts = time.monotonic()
            ms["consecutive_fails"] = 0
            sock, conn_exc = _connect_once(mac, channel)
            if sock is None:
                err_no = getattr(conn_exc, "errno", None)
                reason = getattr(conn_exc, "strerror", None) or str(conn_exc) or conn_exc.__class__.__name__

    if sock is None:
        phase_err = f"{ptype} connect(ch={channel}): {reason}"
        now = time.monotonic()
        should_log = (
            force_log
            or ms["last_offline_count"] is None
            or pending_count != ms["last_offline_count"]
            or (now - ms["last_offline_log_ts"]) >= OFFLINE_LOG_INTERVAL_S
        )
        if should_log:
            log(
                f"Printer offline [{ptype}] during connect(ch={channel}, errno={err_no}): "
                f"{reason}; {pending_count} job(s) waiting in spool..."
            )
            if err_no == errno.ECONNRESET:
                hint = check_bluez_pairing(mac)
                if hint:
                    log(hint)
            ms["last_offline_log_ts"] = now
        ms["last_offline_count"] = pending_count
        ms["next_retry_at"] = now + OFFLINE_RETRY_S
        write_status(
            state="waiting_for_printer",
            queued_count=pending_count,
            current_job=job_meta,
            last_printed_at=last_printed_at,
            last_error=phase_err,
            active_printer=printer_name,
            active_mac=mac,
        )
        return "offline", last_printed_at, phase_err, last_bt_reset_ts

    # Connected — NOW transition dashboard state to "printing" and clear fail counter.
    ms["consecutive_fails"] = 0
    ms["next_retry_at"] = 0.0
    write_status(
        state="printing",
        queued_count=pending_count,
        current_job=job_meta,
        last_printed_at=last_printed_at,
        last_error=None,
        active_printer=printer_name,
        active_mac=mac,
    )
    log(
        f"Connected to {ptype} ({mac}) on RFCOMM channel {channel}; "
        f"streaming {filename} ({file_size} bytes)..."
    )

    bytes_sent = 0
    send_exc: Exception | None = None
    probe_zero_ack = False
    rx_summary = "none"
    transport = f"RFCOMM channel {channel}"
    try:
        if model in ("b1", "d110"):
            sock.settimeout(NIIMBOT_IO_TIMEOUT_S)
            queue_name = str(job_meta.get("queue") or ("NIIMBOT_B1" if model == "b1" else "NIIMBOT_D110"))
            bytes_sent, send_exc, probe_zero_ack, rx_summary = stream_niimbot_png(
                sock, path, model, queue=queue_name
            )
        else:
            sock.settimeout(SEND_TIMEOUT_S)
            bytes_sent, send_exc = stream_file(sock, path)

        if not probe_zero_ack and send_exc is None and bytes_sent > 0:
            try:
                sock.shutdown(socket.SHUT_WR)
            except (OSError, TimeoutError) as exc:
                log(
                    f"Warning: post-send RFCOMM shutdown warning for {filename} "
                    f"(ch={channel}, bytes_sent={bytes_sent}/{file_size}): {exc}"
                )
            time.sleep(POST_SEND_FLUSH_S)
        elif not probe_zero_ack and send_exc is not None and bytes_sent > 0:
            err_no = getattr(send_exc, "errno", None)
            reason = getattr(send_exc, "strerror", None) or str(send_exc)
            log(
                f"Warning: send[{ptype}](ch={channel}, bytes_sent={bytes_sent}, errno={err_no}): "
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

    # D110 returned 0 ACKs to RFCOMM heartbeat/get_info probe: fall back to BLE GATT
    # only if BLE wasn't already attempted first.
    if model == "d110" and not ble_attempted and probe_zero_ack and bytes_sent == 0 and not _stop_event.is_set():
        queue_name = str(job_meta.get("queue") or "NIIMBOT_D110")
        log("NIIMBOT D110 RFCOMM probe returned 0 ACKs; falling back to BLE GATT...")
        bytes_sent, send_exc, rx_summary = stream_niimbot_ble(mac, path, "d110", queue=queue_name)
        transport = "BLE GATT"
        if bytes_sent > 0:
            if send_exc is not None:
                log(
                    f"Warning: BLE send[{ptype}](bytes_sent={bytes_sent}): {send_exc} for {filename}; "
                    "removing job to prevent duplicate printing."
                )
            record_recent_job(job_meta.get("sha256"))
            remove_spool_file(path)

    if bytes_sent > 0:
        printed_at = utc_now_iso()
        ms["last_offline_count"] = None
        ms["last_offline_log_ts"] = 0.0
        if model in ("b1", "d110"):
            log(
                f"Printed [{ptype}] {filename} ({bytes_sent} bytes) cleanly "
                f"via {transport} (transport={'BLE GATT' if transport == 'BLE GATT' else 'RFCOMM'}, rx={rx_summary})."
            )
        else:
            log(f"Printed [{ptype}] {filename} ({bytes_sent} bytes) cleanly via {transport}.")
        remaining = len(list_pending_jobs())
        write_status(
            state="idle" if remaining == 0 else "waiting_for_printer",
            queued_count=remaining,
            current_job=None,
            last_printed_at=printed_at,
            last_error=None,
            active_printer=None,
            active_mac=None,
        )
        return "printed", printed_at, None, last_bt_reset_ts

    err_no = getattr(send_exc, "errno", None)
    err_reason = getattr(send_exc, "strerror", None) or str(send_exc) or "send failed"
    if ble_fail_reason:
        err_reason = f"BLE GATT: {ble_fail_reason}; RFCOMM: {err_reason}"
    phase_err = f"{ptype} send(ch={channel}, bytes_sent=0): {err_reason}"
    now = time.monotonic()
    should_log = (
        force_log
        or ms["last_offline_count"] is None
        or pending_count != ms["last_offline_count"]
        or (now - ms["last_offline_log_ts"]) >= OFFLINE_LOG_INTERVAL_S
    )
    if should_log:
        log(
            f"Warning: send[{ptype}](ch={channel}, bytes_sent=0, errno={err_no}): "
            f"{err_reason} for {filename}; will retry."
        )
        if err_no == errno.ECONNRESET:
            hint = check_bluez_pairing(mac)
            if hint:
                log(hint)
        ms["last_offline_log_ts"] = now
    ms["last_offline_count"] = pending_count
    ms["next_retry_at"] = now + OFFLINE_RETRY_S
    write_status(
        state="waiting_for_printer",
        queued_count=pending_count,
        current_job=job_meta,
        last_printed_at=last_printed_at,
        last_error=phase_err,
        active_printer=printer_name,
        active_mac=mac,
    )
    return "retry", last_printed_at, phase_err, last_bt_reset_ts


def main() -> int:
    global _manual_retry_requested

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, _handle_retry)

    # Ensure bleak and bluetoothctl always talk to host BlueZ, not private Avahi/CUPS D-Bus.
    if os.path.exists(HOST_DBUS_SOCKET):
        os.environ["DBUS_SYSTEM_BUS_ADDRESS"] = f"unix:path={HOST_DBUS_SOCKET}"

    configured = load_configured_printers()
    if not configured:
        log("No valid Bluetooth printer MACs configured; spooler exiting.")
        return 0

    os.makedirs(SPOOL_DIR, exist_ok=True)
    write_pidfile()
    desc = ", ".join(f"{k}={v}" for k, v in configured.items())
    log(
        f"Started multi-printer Bluetooth spooler ({desc}; "
        f"timeout={CONNECT_TIMEOUT_S}s, chunk={CHUNK_SIZE}B, "
        f"auto_reset_after={BT_RESET_AFTER_FAILS} fails, cooldown={BT_RESET_COOLDOWN_S}s)."
    )

    last_printed_at: str | None = None
    last_error: str | None = None
    last_bt_reset_ts: float | None = None
    mac_state: dict[str, dict] = {}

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
                _manual_retry_requested = False
                for ms in mac_state.values():
                    ms["consecutive_fails"] = 0
                    ms["last_offline_count"] = None
                    ms["last_offline_log_ts"] = 0.0
                    ms["next_retry_at"] = 0.0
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
            if force_log:
                _manual_retry_requested = False
                for ms in mac_state.values():
                    ms["next_retry_at"] = 0.0

            now = time.monotonic()
            chosen: str | None = None
            soonest_retry: float | None = None
            for job_path in pending:
                meta = read_job_metadata(job_path)
                _, mac, _ = _resolve_job_target(meta, configured)
                if not mac:
                    chosen = job_path
                    break
                retry_at = mac_state.get(mac, {}).get("next_retry_at", 0.0)
                if now >= retry_at:
                    chosen = job_path
                    break
                if soonest_retry is None or retry_at < soonest_retry:
                    soonest_retry = retry_at

            if chosen is None:
                wait_s = max(1.0, min(OFFLINE_RETRY_S, (soonest_retry or (now + IDLE_POLL_S)) - now))
                _wait_wakeable(wait_s)
                continue

            result, last_printed_at, last_error, last_bt_reset_ts = process_job(
                chosen,
                len(pending),
                configured,
                mac_state,
                last_printed_at=last_printed_at,
                last_bt_reset_ts=last_bt_reset_ts,
                force_log=force_log,
            )
            if result in ("printed", "empty") and len(pending) > 1:
                _wait_wakeable(BETWEEN_JOBS_S)
    finally:
        remove_pidfile()

    return 0


if __name__ == "__main__":
    sys.exit(main())
