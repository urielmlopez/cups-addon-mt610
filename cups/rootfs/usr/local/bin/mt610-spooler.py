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
import tempfile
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
BLE_WORKER_TIMEOUT_S = 25.0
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
_active_lock = threading.Lock()
_active_proc: subprocess.Popen | None = None
_active_sock: socket.socket | None = None


def _terminate_process(proc: subprocess.Popen, grace_s: float = 0.8) -> None:
    """Terminate a subprocess (and its POSIX process group) promptly."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass

    deadline = time.monotonic() + max(0.1, grace_s)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        try:
            proc.wait(timeout=0.05)
            return
        except subprocess.TimeoutExpired:
            continue

    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass


def _close_active_socket() -> None:
    with _active_lock:
        sock = _active_sock
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass


def _handle_stop(signum, _frame):
    log(f"Received signal {signum}; shutting down spooler.")
    _stop_event.set()
    _wake_event.set()
    with _active_lock:
        proc = _active_proc
        sock = _active_sock
    if proc is not None and proc.poll() is None:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except OSError:
            pass
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass


def _handle_retry(_signum, _frame):
    global _manual_retry_requested
    _manual_retry_requested = True
    _wake_event.set()
    log("Manual retry requested via SIGUSR1; waking spooler immediately.")


def _wait_wakeable(timeout: float) -> None:
    _wake_event.wait(max(0.0, timeout))
    if not _stop_event.is_set():
        _wake_event.clear()


def _sleep_interruptible(timeout: float) -> bool:
    """Sleep up to timeout seconds; return True if interrupted by shutdown."""
    return _stop_event.wait(max(0.0, timeout))


def _run_interruptible_subprocess(
    cmd: list[str],
    timeout: float,
    env: dict[str, str] | None = None,
    capture_output: bool = True,
) -> tuple[int, str, str, bool, bool]:
    """Run subprocess with hard kill timeout and fast SIGTERM abort.

    Returns (returncode, stdout, stderr, timed_out, stopped).
    """
    global _active_proc

    if _stop_event.is_set():
        return -1, "", "", False, True

    popen_kwargs: dict = {
        "env": env,
        "text": True,
        "stdout": subprocess.PIPE if capture_output else None,
        "stderr": subprocess.PIPE if capture_output else None,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except FileNotFoundError as exc:
        return 127, "", str(exc), False, False
    except OSError as exc:
        return 1, "", str(exc), False, False

    with _active_lock:
        _active_proc = proc

    timed_out = False
    stopped = False
    stdout = ""
    stderr = ""
    deadline = time.monotonic() + max(0.1, float(timeout))
    try:
        while proc.poll() is None:
            if _stop_event.is_set():
                stopped = True
                _terminate_process(proc)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _terminate_process(proc)
                break
            try:
                if capture_output:
                    out_c, err_c = proc.communicate(timeout=min(0.2, remaining))
                    stdout = out_c or ""
                    stderr = err_c or ""
                    break
                proc.wait(timeout=min(0.2, remaining))
            except subprocess.TimeoutExpired:
                continue

        if capture_output and not timed_out and not stopped and not stdout and not stderr:
            try:
                out_c, err_c = proc.communicate(timeout=0.3)
                stdout = out_c or ""
                stderr = err_c or ""
            except (subprocess.TimeoutExpired, OSError, ValueError):
                pass
        elif capture_output and (timed_out or stopped):
            try:
                out_c, err_c = proc.communicate(timeout=0.2)
                stdout = out_c or ""
                stderr = err_c or ""
            except (subprocess.TimeoutExpired, OSError, ValueError):
                pass
    finally:
        with _active_lock:
            if _active_proc is proc:
                _active_proc = None

    rc = proc.returncode if proc.returncode is not None else -1
    return rc, stdout, stderr, timed_out, stopped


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

    rc_off, out_off, err_off, to_off, stopped = _run_interruptible_subprocess(
        ["bluetoothctl", "power", "off"], timeout=8, env=env, capture_output=True
    )
    if stopped or _sleep_interruptible(BT_RESET_POWER_SLEEP_S):
        return False
    rc_on, out_on, err_on, to_on, stopped = _run_interruptible_subprocess(
        ["bluetoothctl", "power", "on"], timeout=8, env=env, capture_output=True
    )
    if stopped or _sleep_interruptible(BT_RESET_POWER_SLEEP_S):
        return False
    if not to_off and not to_on and rc_off == 0 and rc_on == 0:
        log("Bluetooth adapter reset complete via bluetoothctl.")
        return True
    err = (err_on or err_off or out_on or out_off or ("timeout" if (to_off or to_on) else "")).strip()
    log(f"Warning: bluetoothctl power cycle returned non-zero ({err}); trying hciconfig hci0 reset.")

    rc_hci, out_hci, err_hci, to_hci, stopped = _run_interruptible_subprocess(
        ["hciconfig", "hci0", "reset"], timeout=8, capture_output=True
    )
    if stopped or _sleep_interruptible(BT_RESET_POWER_SLEEP_S):
        return False
    if not to_hci and rc_hci == 0:
        log("Bluetooth adapter reset complete via hciconfig hci0 reset.")
        return True
    err = (err_hci or out_hci or ("timeout" if to_hci else "")).strip()
    log(f"Warning: hciconfig hci0 reset failed (rc={rc_hci}): {err}")
    return False


def lookup_rfcomm_channel(mac: str) -> tuple[int, bool, bool]:
    """Query BlueZ SDP for the SPP (0x1101) RFCOMM channel.

    Returns (channel, discovered_via_sdp, hit_ealready). Falls back to DEFAULT_CHANNEL (1).
    """
    rc, output, stderr, timed_out, stopped = _run_interruptible_subprocess(
        ["sdptool", "search", "--bdaddr", mac, "SP"], timeout=SDP_TIMEOUT_S, capture_output=True
    )
    if rc == 127 or timed_out or stopped:
        return DEFAULT_CHANNEL, False, False
    combined = f"{output}\n{stderr}"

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
    rc, out, _err, timed_out, stopped = _run_interruptible_subprocess(
        ["bluetoothctl", "info", mac], timeout=5, env=env, capture_output=True
    )
    if rc == 127 or timed_out or stopped:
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
        t_rc, _t_out, _t_err, t_to, t_stopped = _run_interruptible_subprocess(
            ["bluetoothctl", "trust", mac], timeout=5, env=env, capture_output=True
        )
        if not t_to and not t_stopped and t_rc == 0:
            return f"Auto-trusted {mac} in host BlueZ."

    if not paired:
        return (
            f"BlueZ hint: {mac} is not paired on host BlueZ — run "
            f"'bluetoothctl pair {mac}' & 'bluetoothctl trust {mac}' once, or "
            "ensure no phone is actively connected to the printer."
        )
    return None


def _connect_once(mac: str, channel: int) -> tuple[socket.socket | None, Exception | None]:
    global _active_sock
    if _stop_event.is_set():
        return None, InterruptedError("Spooler shutting down")
    sock = None
    try:
        sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        sock.settimeout(CONNECT_TIMEOUT_S)
        with _active_lock:
            _active_sock = sock
        sock.connect((mac, channel))
        return sock, None
    except (OSError, TimeoutError) as exc:
        with _active_lock:
            if _active_sock is sock:
                _active_sock = None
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


def _write_ble_result(result_path: str | None, payload: dict) -> None:
    if not result_path:
        return
    tmp = f"{result_path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, result_path)
    except OSError as exc:
        log(f"Warning: could not write BLE worker result {result_path}: {exc}")


def run_ble_worker(job_json_path: str) -> int:
    """Isolated subprocess entrypoint for bleak BLE scan + GATT printing."""
    def _worker_exit(signum, _frame):
        log(f"BLE worker received signal {signum}; exiting.")
        sys.exit(143)

    signal.signal(signal.SIGTERM, _worker_exit)
    signal.signal(signal.SIGINT, _worker_exit)

    if os.path.exists(HOST_DBUS_SOCKET):
        os.environ["DBUS_SYSTEM_BUS_ADDRESS"] = f"unix:path={HOST_DBUS_SOCKET}"

    try:
        with open(job_json_path, "r", encoding="utf-8") as fh:
            job = json.load(fh)
    except Exception as exc:
        log(f"BLE worker failed to read job JSON {job_json_path}: {exc}")
        return 1

    mac = str(job.get("mac") or "")
    path = str(job.get("path") or "")
    model = str(job.get("model") or "d110")
    density = job.get("density")
    io_timeout = float(job.get("io_timeout") or NIIMBOT_IO_TIMEOUT_S)
    result_path = job.get("result_path")

    if NiimbotBLEClient is None:
        err = "NiimbotBLEClient (bleak) is not available"
        _write_ble_result(
            result_path,
            {"ok": False, "bytes_sent": 0, "error": err, "rx_summary": "none", "last_step": "init"},
        )
        return 1

    from PIL import Image

    client = NiimbotBLEClient(mac, model=model, log_fn=log, io_timeout=io_timeout)
    try:
        with Image.open(path) as img:
            log(
                f"Sending NIIMBOT {model.upper()} label via BLE worker "
                f"({img.width}x{img.height}, density={density}, protocol={client.protocol})..."
            )
            client.print_image(img, density=density)
        _write_ble_result(
            result_path,
            {
                "ok": True,
                "bytes_sent": client.bytes_sent,
                "error": None,
                "rx_summary": client.rx_hex_summary(),
                "last_step": client.last_step,
                "rows_sent": client.rows_sent,
                "rows_total": client.rows_total,
            },
        )
        return 0
    except Exception as exc:
        log(
            f"Warning: NIIMBOT {model.upper()} BLE error at step={client.last_step} "
            f"(rows_sent={client.rows_sent}/{client.rows_total}, bytes_sent={client.bytes_sent}): {exc}"
        )
        _write_ble_result(
            result_path,
            {
                "ok": False,
                "bytes_sent": client.bytes_sent,
                "error": str(exc) or exc.__class__.__name__,
                "rx_summary": client.rx_hex_summary(),
                "last_step": client.last_step,
                "rows_sent": client.rows_sent,
                "rows_total": client.rows_total,
            },
        )
        return 1


def stream_niimbot_ble(
    mac: str,
    path: str,
    model: str,
    queue: str | None = None,
    on_connected=None,
    worker_timeout: float = BLE_WORKER_TIMEOUT_S,
) -> tuple[int, Exception | None, str]:
    """Run BLE scan + GATT print inside an isolated subprocess with hard timeout.

    Returns (bytes_sent, send_exc, rx_hex_summary).
    """
    _ = on_connected  # Subprocess streams live milestone logs directly to stdout.
    settings = load_printer_settings(queue)
    spec = MODEL_SPECS.get(model, {})
    raw_darkness = settings.get("darkness")
    try:
        density = int(raw_darkness) if raw_darkness is not None else int(spec.get("density", 2))
    except (TypeError, ValueError):
        density = int(spec.get("density", 2))

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    if os.path.exists(HOST_DBUS_SOCKET):
        env["DBUS_SYSTEM_BUS_ADDRESS"] = f"unix:path={HOST_DBUS_SOCKET}"

    with tempfile.TemporaryDirectory(prefix="niimbot_ble_") as tmpdir:
        job_json_path = os.path.join(tmpdir, "job.json")
        result_path = os.path.join(tmpdir, "result.json")
        payload = {
            "mac": mac,
            "path": path,
            "model": model,
            "queue": queue,
            "density": density,
            "io_timeout": NIIMBOT_IO_TIMEOUT_S,
            "result_path": result_path,
        }
        with open(job_json_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)

        cmd = [sys.executable, os.path.abspath(__file__), "--ble-worker", job_json_path]
        rc, _out, _err, timed_out, stopped = _run_interruptible_subprocess(
            cmd, timeout=worker_timeout, env=env, capture_output=False
        )

        result_data: dict = {}
        try:
            with open(result_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                result_data = loaded
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            result_data = {}

        bytes_sent = int(result_data.get("bytes_sent") or 0)
        rx_summary = str(result_data.get("rx_summary") or "none")

        if stopped:
            return bytes_sent, InterruptedError("Spooler shutting down"), rx_summary
        if timed_out:
            log(
                f"Warning: NIIMBOT {model.upper()} BLE worker timed out after {worker_timeout:.0f}s "
                "(killed subprocess); moving on to other printers."
            )
            return bytes_sent, TimeoutError(f"BLE worker timed out after {worker_timeout:.0f}s"), rx_summary

        err_msg = result_data.get("error")
        if err_msg:
            return bytes_sent, RuntimeError(str(err_msg)), rx_summary
        if rc != 0:
            return bytes_sent, RuntimeError(f"BLE worker exited with code {rc}"), rx_summary
        return bytes_sent, None, rx_summary


def _resolve_job_target(job_meta: dict, configured: dict[str, str]) -> tuple[str, str | None, str]:
    """Return (printer_type, mac, model_label)."""
    ptype = str(job_meta.get("printer_type") or "mt610")
    mac = normalize_mac(str(job_meta.get("mac") or "")) if job_meta.get("mac") else configured.get(ptype)
    if ptype == "niimbot_b1":
        return ptype, mac, "b1"
    if ptype == "niimbot_d110":
        return ptype, mac, "d110"
    return "mt610", mac, "mt610"


def resolve_printer_key(job_meta: dict, configured: dict[str, str] | None = None) -> str:
    """Return stable queue/printer identifier for round-robin grouping and backoff."""
    _ = configured
    queue = str(job_meta.get("queue") or "").strip()
    if queue:
        return queue
    ptype = str(job_meta.get("printer_type") or "mt610")
    if ptype == "niimbot_b1":
        return "NIIMBOT_B1"
    if ptype == "niimbot_d110":
        return "NIIMBOT_D110"
    return "iDPRT_MT610"


def group_pending_jobs(
    pending_paths: list[str], configured: dict[str, str] | None = None
) -> dict[str, list[str]]:
    """Group FIFO-sorted pending job paths by target printer queue."""
    grouped: dict[str, list[str]] = {}
    for path in pending_paths:
        meta = read_job_metadata(path)
        key = resolve_printer_key(meta, configured)
        grouped.setdefault(key, []).append(path)
    return grouped


def build_round_robin_order(keys: list[str], last_serviced: str | None) -> list[str]:
    """Return keys rotated so the printer after last_serviced is tried first."""
    if not keys:
        return []
    ordered = sorted(keys)
    if last_serviced in ordered:
        idx = (ordered.index(last_serviced) + 1) % len(ordered)
        return ordered[idx:] + ordered[:idx]
    return ordered


def _new_printer_state() -> dict:
    return {
        "cached_channel": None,
        "consecutive_failures": 0,
        "last_offline_count": None,
        "last_offline_log_ts": 0.0,
        "next_retry_at": 0.0,
    }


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
    global _active_sock

    filename = os.path.basename(path)
    job_meta = read_job_metadata(path)
    ptype, mac, model = _resolve_job_target(job_meta, configured)
    printer_name = resolve_printer_key(job_meta, configured)

    try:
        file_size = os.path.getsize(path)
    except OSError:
        return "empty", last_printed_at, None, last_bt_reset_ts

    if file_size == 0:
        remove_spool_file(path)
        log(f"Removed empty spool file {filename}.")
        return "empty", last_printed_at, None, last_bt_reset_ts

    ps = mac_state.setdefault(printer_name, _new_printer_state())

    if not mac:
        reason = f"no Bluetooth MAC configured for {ptype}"
        ps["consecutive_failures"] += 1
        ps["next_retry_at"] = time.monotonic() + OFFLINE_RETRY_S
        log(f"Warning: skipping {filename} ({reason}); next retry in {OFFLINE_RETRY_S}s.")
        return "offline", last_printed_at, reason, last_bt_reset_ts

    job_meta["queue"] = printer_name
    job_meta["mac"] = mac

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
            ps["consecutive_failures"] = 0
            ps["next_retry_at"] = 0.0
            ps["last_offline_count"] = None
            ps["last_offline_log_ts"] = 0.0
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

        if _stop_event.is_set() or isinstance(ble_exc, InterruptedError):
            return "stopping", last_printed_at, None, last_bt_reset_ts

        ble_fail_reason = getattr(ble_exc, "strerror", None) or str(ble_exc) or "BLE GATT failed"
        if isinstance(ble_exc, TimeoutError):
            # Hard timeout already killed the hung BLE worker: immediately back off
            # this printer so other printers run on the very same round-robin pass.
            now = time.monotonic()
            ps["consecutive_failures"] += 1
            ps["last_offline_count"] = pending_count
            ps["last_offline_log_ts"] = now
            ps["next_retry_at"] = now + OFFLINE_RETRY_S
            phase_err = f"{ptype} BLE GATT: {ble_fail_reason}"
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

        log(f"NIIMBOT D110 BLE GATT failed ({ble_fail_reason}); falling back to Classic RFCOMM...")

    if _stop_event.is_set():
        return "stopping", last_printed_at, None, last_bt_reset_ts

    ran_sdp = False
    sdp_ealready = False
    if ps["cached_channel"] is not None:
        channel = ps["cached_channel"]
    else:
        channel, discovered, sdp_ealready = lookup_rfcomm_channel(mac)
        ran_sdp = True
        if sdp_ealready and can_reset_bt() and not _stop_event.is_set():
            reset_bluetooth_adapter(f"sdptool EALREADY for {mac}")
            last_bt_reset_ts = time.monotonic()
            ps["consecutive_failures"] = 0
            channel, discovered, sdp_ealready = lookup_rfcomm_channel(mac)
        if discovered:
            ps["cached_channel"] = channel
            log(f"SDP resolved SPP RFCOMM channel {channel} for {mac} ({ptype}).")
        if POST_SDP_SETTLE_S > 0 and _sleep_interruptible(POST_SDP_SETTLE_S):
            return "stopping", last_printed_at, None, last_bt_reset_ts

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
        if _sleep_interruptible(ECONNRESET_RETRY_DELAY_S):
            return "stopping", last_printed_at, None, last_bt_reset_ts
        sock, conn_exc = _connect_once(mac, channel)

    if sock is None:
        if _stop_event.is_set() or isinstance(conn_exc, InterruptedError):
            return "stopping", last_printed_at, None, last_bt_reset_ts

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
                ps["consecutive_failures"] = 0
                ps["next_retry_at"] = 0.0
                ps["last_offline_count"] = None
                ps["last_offline_log_ts"] = 0.0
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

        ps["consecutive_failures"] += 1

        if (
            can_reset_bt()
            and not _stop_event.is_set()
            and (is_ealready or ps["consecutive_failures"] >= BT_RESET_AFTER_FAILS)
        ):
            reset_reason = (
                f"connect EALREADY (errno {errno.EALREADY}) for {ptype}"
                if is_ealready
                else f"{ps['consecutive_failures']} consecutive failed attempts for {ptype} ({reason})"
            )
            reset_bluetooth_adapter(reset_reason)
            last_bt_reset_ts = time.monotonic()
            ps["consecutive_failures"] = 0
            sock, conn_exc = _connect_once(mac, channel)
            if sock is None:
                if _stop_event.is_set() or isinstance(conn_exc, InterruptedError):
                    return "stopping", last_printed_at, None, last_bt_reset_ts
                err_no = getattr(conn_exc, "errno", None)
                reason = getattr(conn_exc, "strerror", None) or str(conn_exc) or conn_exc.__class__.__name__

    if sock is None:
        phase_err = f"{ptype} connect(ch={channel}): {reason}"
        now = time.monotonic()
        should_log = (
            force_log
            or ps["last_offline_count"] is None
            or pending_count != ps["last_offline_count"]
            or (now - ps["last_offline_log_ts"]) >= OFFLINE_LOG_INTERVAL_S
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
            ps["last_offline_log_ts"] = now
        ps["last_offline_count"] = pending_count
        ps["next_retry_at"] = now + OFFLINE_RETRY_S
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
    ps["consecutive_failures"] = 0
    ps["next_retry_at"] = 0.0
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
            _sleep_interruptible(POST_SEND_FLUSH_S)
        elif not probe_zero_ack and send_exc is not None and bytes_sent > 0:
            err_no = getattr(send_exc, "errno", None)
            reason = getattr(send_exc, "strerror", None) or str(send_exc)
            log(
                f"Warning: send[{ptype}](ch={channel}, bytes_sent={bytes_sent}, errno={err_no}): "
                f"{reason} for {filename}; removing job to prevent duplicate printing."
            )
    finally:
        with _active_lock:
            if _active_sock is sock:
                _active_sock = None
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
        ps["last_offline_count"] = None
        ps["last_offline_log_ts"] = 0.0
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

    if _stop_event.is_set() or isinstance(send_exc, InterruptedError):
        return "stopping", last_printed_at, None, last_bt_reset_ts

    err_no = getattr(send_exc, "errno", None)
    err_reason = getattr(send_exc, "strerror", None) or str(send_exc) or "send failed"
    if ble_fail_reason:
        err_reason = f"BLE GATT: {ble_fail_reason}; RFCOMM: {err_reason}"
    phase_err = f"{ptype} send(ch={channel}, bytes_sent=0): {err_reason}"
    now = time.monotonic()
    should_log = (
        force_log
        or ps["last_offline_count"] is None
        or pending_count != ps["last_offline_count"]
        or (now - ps["last_offline_log_ts"]) >= OFFLINE_LOG_INTERVAL_S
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
        ps["last_offline_log_ts"] = now
    ps["consecutive_failures"] += 1
    ps["last_offline_count"] = pending_count
    ps["next_retry_at"] = now + OFFLINE_RETRY_S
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
        f"timeout={CONNECT_TIMEOUT_S}s, ble_worker_timeout={BLE_WORKER_TIMEOUT_S:.0f}s, "
        f"chunk={CHUNK_SIZE}B, auto_reset_after={BT_RESET_AFTER_FAILS} fails, "
        f"cooldown={BT_RESET_COOLDOWN_S}s, scheduling=round-robin)."
    )

    last_printed_at: str | None = None
    last_error: str | None = None
    last_bt_reset_ts: float | None = None
    last_serviced_key: str | None = None
    printer_state: dict[str, dict] = {}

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
                for ps in printer_state.values():
                    ps["consecutive_failures"] = 0
                    ps["last_offline_count"] = None
                    ps["last_offline_log_ts"] = 0.0
                    ps["next_retry_at"] = 0.0
                write_status(
                    state="idle",
                    queued_count=0,
                    current_job=None,
                    last_printed_at=last_printed_at,
                    last_error=None,
                )
                _wait_wakeable(IDLE_POLL_S)
                continue

            grouped = group_pending_jobs(pending, configured)
            for pkey, ps in printer_state.items():
                if pkey not in grouped:
                    ps["consecutive_failures"] = 0
                    ps["last_offline_count"] = None
                    ps["last_offline_log_ts"] = 0.0
                    ps["next_retry_at"] = 0.0

            force_log = _manual_retry_requested
            if force_log:
                _manual_retry_requested = False
                for ps in printer_state.values():
                    ps["next_retry_at"] = 0.0

            # Non-blocking round-robin pass: if one printer fails/times out, immediately
            # continue to the next printer with waiting jobs on this very same pass.
            rr_keys = build_round_robin_order(list(grouped.keys()), last_serviced_key)
            progressed = False
            soonest_retry: float | None = None
            for pkey in rr_keys:
                if _stop_event.is_set():
                    break
                ps = printer_state.setdefault(pkey, _new_printer_state())
                now = time.monotonic()
                retry_at = ps["next_retry_at"]
                if now < retry_at:
                    if soonest_retry is None or retry_at < soonest_retry:
                        soonest_retry = retry_at
                    continue

                job_path = grouped[pkey][0]
                current_total = len(list_pending_jobs())
                result, last_printed_at, last_error, last_bt_reset_ts = process_job(
                    job_path,
                    current_total,
                    configured,
                    printer_state,
                    last_printed_at=last_printed_at,
                    last_bt_reset_ts=last_bt_reset_ts,
                    force_log=force_log,
                )
                last_serviced_key = pkey
                progressed = True
                if result == "stopping" or _stop_event.is_set():
                    break
                if result in ("offline", "retry"):
                    # Printer is now backed off (next_retry_at = now + OFFLINE_RETRY_S);
                    # immediately advance to other printers with waiting jobs.
                    r_at = ps["next_retry_at"]
                    if soonest_retry is None or r_at < soonest_retry:
                        soonest_retry = r_at
                    continue
                if result in ("printed", "empty") and len(list_pending_jobs()) > 0:
                    _wait_wakeable(BETWEEN_JOBS_S)

            if not progressed and not _stop_event.is_set():
                wait_s = max(0.5, min(OFFLINE_RETRY_S, (soonest_retry or (time.monotonic() + IDLE_POLL_S)) - time.monotonic()))
                _wait_wakeable(wait_s)
    finally:
        with _active_lock:
            proc = _active_proc
        if proc is not None and proc.poll() is None:
            _terminate_process(proc, grace_s=0.5)
        _close_active_socket()
        remove_pidfile()

    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--ble-worker":
        sys.exit(run_ble_worker(sys.argv[2]))
    sys.exit(main())
