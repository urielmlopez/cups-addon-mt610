#!/usr/bin/env python3
"""Lightweight Bluetooth presence monitor for the iDPRT MT610 CUPS queues.

Polls the configured Bluetooth MAC every 15 seconds (skipping polls while an
active print job holds /run/mt610bt.lock) and toggles AirPrint sharing and
enable/disable state on all mt610bt:// CUPS queues:

- ONLINE (first successful probe):
    cupsaccept <queue>
    cupsenable <queue>
    lpadmin -p <queue> -o printer-is-shared=true
- OFFLINE (2 consecutive failed probes, ~30s debounce):
    lpadmin -p <queue> -o printer-is-shared=false
    cupsreject -r "Printer is powered off / disconnected" <queue>
    cupsdisable -r "Printer is powered off / disconnected" <queue>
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
LOCKFILE_PATH = "/run/mt610bt.lock"
HOST_DBUS_SOCKET = "/run/dbus/system_bus_socket"

POLL_INTERVAL_S = 15
OFFLINE_DEBOUNCE_FAILS = 2
PROBE_TIMEOUT_S = 3
SDP_TIMEOUT_S = 4
SDP_PSM = 1  # L2CAP PSM 0x0001 (SDP) — no CAP_NET_RAW or SPP channel needed

MAC_HEX_RE = re.compile(r"^[0-9A-Fa-f]{12}$")
LPSTAT_DEVICE_RE = re.compile(r"^device for\s+(\S+):\s+(mt610bt://\S+)\s*$", re.IGNORECASE)

_stop_event = threading.Event()


def _handle_signal(signum, _frame):
    log(f"Received signal {signum}; shutting down Bluetooth monitor.")
    _stop_event.set()


def log(msg: str) -> None:
    print(f"[mt610-bt-monitor] {msg}", flush=True)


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
            return normalize_mac(raw)
    except FileNotFoundError:
        return None
    except Exception as exc:
        log(f"Warning: could not read {OPTIONS_PATH}: {exc}")
    return None


def is_lockfile_active() -> bool:
    """Return True if /run/mt610bt.lock is held by a live process."""
    try:
        with open(LOCKFILE_PATH, "r", encoding="utf-8") as fh:
            content = fh.read().strip()
    except FileNotFoundError:
        return False
    except OSError:
        return False

    if not content:
        # Lockfile just created; treat as active briefly
        try:
            age = time.time() - os.path.getmtime(LOCKFILE_PATH)
            return age < 10
        except OSError:
            return False

    try:
        pid = int(content.splitlines()[0])
    except ValueError:
        return False

    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        # Stale lockfile from an exited process
        try:
            os.unlink(LOCKFILE_PATH)
        except OSError:
            pass
        return False
    except PermissionError:
        return True


def is_cups_running() -> bool:
    try:
        res = subprocess.run(
            ["lpstat", "-r"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return res.returncode == 0 and "scheduler is running" in (res.stdout or "")
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def wait_for_cups() -> bool:
    while not _stop_event.is_set():
        if is_cups_running():
            return True
        _stop_event.wait(2)
    return False


def get_mt610bt_queues() -> list[str]:
    try:
        res = subprocess.run(
            ["lpstat", "-v"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []

    queues: list[str] = []
    for line in (res.stdout or "").splitlines():
        match = LPSTAT_DEVICE_RE.match(line.strip())
        if match:
            queues.append(match.group(1))
    return sorted(set(queues))


def is_bluez_connected(mac: str) -> bool:
    """Fast local BlueZ cache check — avoids RF traffic if already connected."""
    if not os.path.exists(HOST_DBUS_SOCKET):
        return False
    env = os.environ.copy()
    env["DBUS_SYSTEM_BUS_ADDRESS"] = f"unix:path={HOST_DBUS_SOCKET}"
    try:
        res = subprocess.run(
            ["bluetoothctl", "info", mac],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_S,
            env=env,
            check=False,
        )
        return bool(re.search(r"Connected:\s*yes", res.stdout or "", re.IGNORECASE))
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def probe_sdp_via_sdptool(mac: str) -> bool:
    try:
        res = subprocess.run(
            ["sdptool", "search", "--bdaddr", mac, "SP"],
            capture_output=True,
            text=True,
            timeout=SDP_TIMEOUT_S,
            check=False,
        )
        out = res.stdout or ""
        return res.returncode == 0 and ("Channel:" in out or "Service Name:" in out)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def probe_bluetooth(mac: str) -> bool:
    """Probe whether the printer is powered on and reachable without CAP_NET_RAW."""
    if is_bluez_connected(mac):
        return True

    sock = None
    fallback_to_sdptool = False
    try:
        sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        sock.settimeout(PROBE_TIMEOUT_S)
        sock.connect((mac, SDP_PSM))
        return True
    except (OSError, TimeoutError) as exc:
        err_no = getattr(exc, "errno", None)
        if err_no in (errno.EPROTONOSUPPORT, errno.EAFNOSUPPORT, errno.EINVAL):
            fallback_to_sdptool = True
        else:
            return False
    except AttributeError:
        fallback_to_sdptool = True
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    if fallback_to_sdptool:
        return probe_sdp_via_sdptool(mac)
    return False


def run_cmd(cmd: list[str]) -> bool:
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            log(f"Warning: command {' '.join(cmd)} failed (rc={res.returncode}): {err}")
            return False
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        log(f"Warning: command {' '.join(cmd)} error: {exc}")
        return False


def apply_queue_state(queues: list[str], online: bool) -> None:
    for queue in queues:
        if online:
            run_cmd(["cupsaccept", queue])
            run_cmd(["cupsenable", queue])
            run_cmd(["lpadmin", "-p", queue, "-o", "printer-is-shared=true"])
        else:
            run_cmd(["lpadmin", "-p", queue, "-o", "printer-is-shared=false"])
            run_cmd(["cupsreject", "-r", "Printer is powered off / disconnected", queue])
            run_cmd(["cupsdisable", "-r", "Printer is powered off / disconnected", queue])


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    mac = load_configured_mac()
    if not mac:
        log("No valid bluetooth_mac configured; monitor exiting.")
        return 0

    log(f"Starting Bluetooth presence monitor for {mac} (interval={POLL_INTERVAL_S}s, offline_debounce={OFFLINE_DEBOUNCE_FAILS}).")
    if not wait_for_cups():
        return 0

    current_state: str | None = None
    applied_queues: tuple[str, ...] = ()
    fail_count = 0

    while not _stop_event.is_set():
        if is_lockfile_active():
            log("Active Bluetooth print job detected; skipping probe.")
            _stop_event.wait(POLL_INTERVAL_S)
            continue

        queues = get_mt610bt_queues()
        if not queues:
            _stop_event.wait(POLL_INTERVAL_S)
            continue

        reachable = probe_bluetooth(mac)
        queues_tuple = tuple(queues)

        if reachable:
            fail_count = 0
            if current_state != "online" or queues_tuple != applied_queues:
                log(f"Printer {mac} is ONLINE; enabling AirPrint sharing for {', '.join(queues)}.")
                apply_queue_state(queues, online=True)
                current_state = "online"
                applied_queues = queues_tuple
        else:
            fail_count += 1
            if fail_count >= OFFLINE_DEBOUNCE_FAILS:
                if current_state != "offline" or queues_tuple != applied_queues:
                    log(
                        f"Printer {mac} is OFFLINE after {fail_count} failed probes; "
                        f"hiding from AirPrint and disabling {', '.join(queues)}."
                    )
                    apply_queue_state(queues, online=False)
                    current_state = "offline"
                    applied_queues = queues_tuple
            else:
                log(f"Probe failed for {mac} ({fail_count}/{OFFLINE_DEBOUNCE_FAILS}); waiting to confirm offline.")

        _stop_event.wait(POLL_INTERVAL_S)

    return 0


if __name__ == "__main__":
    sys.exit(main())
