#!/usr/bin/env python3
"""Home Assistant Ingress dashboard server for AirPrint Hub.

Listens on 0.0.0.0:8099 and serves a Matter Hub-inspired single-file web UI
plus JSON API endpoints under relative paths for Home Assistant Ingress.
"""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

_NIIMBOT_LIB_DIR = "/usr/local/lib/niimbot"
if _NIIMBOT_LIB_DIR not in sys.path:
    sys.path.insert(0, _NIIMBOT_LIB_DIR)

try:
    from niimbot_client import resolve_canvas_size
except ImportError:
    _FALLBACK_PAPER_PX = {
        "label50x30": (384, 240),
        "label40x30": (320, 240),
        "label50x50": (384, 400),
        "label50x80": (384, 640),
        "label40x20": (320, 160),
        "label30x20": (240, 160),
        "label12x40": (96, 296),
        "label12x30": (96, 220),
        "label15x30": (96, 220),
        "label12x22": (96, 160),
        "label40x12": (96, 296),
        "label30x12": (96, 220),
    }

    def resolve_canvas_size(model: str, paper_size: str | None = None) -> tuple[int, int]:
        if paper_size:
            hit = _FALLBACK_PAPER_PX.get(str(paper_size).strip().lower())
            if hit:
                return hit
        return (96, 296) if str(model).lower() == "d110" else (384, 240)

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 8099
SPOOL_DIR = "/data/spool"
OPTIONS_PATH = "/data/options.json"
SETTINGS_PATH = "/config/printer_settings.json"
SPOOLER_STATUS_PATH = "/run/mt610-spooler-status.json"
SPOOLER_PID_PATH = "/run/mt610-spooler.pid"
HOST_DBUS_SOCKET = "/run/dbus/system_bus_socket"
AVAHI_SOCKET = "/run/avahi-daemon/socket"
PPD_DIR = "/config/ppd"
MODEL_PPD_DIR = "/usr/share/cups/model"
FILTERED_PPD_DIR = "/tmp"
PREVIEW_PREFIX = "/run/last_preview_"
TESTPRINT_CANDIDATES = (
    "/usr/share/cups/data/testprint",
    "/usr/share/cups/data/default-testpage.pdf",
)

START_MONO = time.monotonic()

SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.(bin|png|json)$")
SAFE_DIR_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SAFE_PRINTER_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
MAC_HEX_RE = re.compile(r"^[0-9A-Fa-f]{12}$")


def log(msg: str) -> None:
    print(f"[cups-dashboard] {msg}", flush=True)


def run_cmd(cmd: list[str], timeout: int = 8) -> tuple[int, str, str]:
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return res.returncode, res.stdout or "", res.stderr or ""
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return 1, "", str(exc)


def format_mac(raw: str) -> str | None:
    compact = raw.strip().replace(":", "").replace("-", "").upper()
    if MAC_HEX_RE.match(compact):
        return ":".join(compact[i:i + 2] for i in range(0, 12, 2))
    return None


def read_options() -> dict:
    try:
        with open(OPTIONS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}


def read_spooler_status() -> dict:
    opts = read_options()
    bt_mac = format_mac(str(opts.get("bluetooth_mac") or ""))
    b1_mac = format_mac(str(opts.get("niimbot_b1_mac") or ""))
    d110_mac = format_mac(str(opts.get("niimbot_d110_mac") or ""))
    default = {
        "state": "idle",
        "queued_count": 0,
        "current_job": None,
        "last_printed_at": None,
        "last_error": None,
        "updated_at": None,
        "configured": bool(bt_mac or b1_mac or d110_mac),
        "active_printer": None,
        "active_mac": None,
        "bluetooth_mac": bt_mac,
        "niimbot_b1_mac": b1_mac,
        "niimbot_d110_mac": d110_mac,
    }
    try:
        with open(SPOOLER_STATUS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            default.update(data)
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        pass
    return default


def _printer_label(printer_type: str | None, queue: str | None) -> str:
    if printer_type == "niimbot_b1":
        return "NIIMBOT B1"
    if printer_type == "niimbot_d110":
        return "NIIMBOT D110"
    if queue and queue != "iDPRT_MT610":
        return queue
    return "iDPRT MT610"


def list_spool_jobs() -> list[dict]:
    if not os.path.isdir(SPOOL_DIR):
        return []

    found: list[tuple[str, str, str | None]] = []
    try:
        for name in os.listdir(SPOOL_DIR):
            full = os.path.join(SPOOL_DIR, name)
            if os.path.isfile(full) and name.endswith(".bin"):
                found.append((name, full, None))
            elif os.path.isdir(full) and SAFE_DIR_RE.match(name):
                try:
                    for sub_name in os.listdir(full):
                        sub_full = os.path.join(full, sub_name)
                        if os.path.isfile(sub_full) and sub_name.endswith(".png"):
                            found.append((sub_name, sub_full, name))
                except OSError:
                    continue
    except OSError:
        return []

    found.sort(key=lambda item: item[0])

    jobs: list[dict] = []
    for base_name, payload_path, subdir in found:
        rel_name = f"{subdir}/{base_name}" if subdir else base_name
        stem, _ = os.path.splitext(payload_path)
        meta_path = f"{stem}.json"

        entry: dict = {}
        try:
            with open(meta_path, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
            if isinstance(parsed, dict):
                entry = parsed
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            entry = {}

        try:
            st = os.stat(payload_path)
            fallback_size = st.st_size
            fallback_created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime))
        except OSError:
            fallback_size = 0
            fallback_created = None

        job_id_match = re.search(r"_job([^.]+)\.(bin|png)$", base_name)
        fallback_job_id = job_id_match.group(1) if job_id_match else os.path.splitext(base_name)[0]

        if "printer_type" in entry:
            ptype = str(entry["printer_type"])
        elif subdir and "d110" in subdir.lower():
            ptype = "niimbot_d110"
        elif subdir:
            ptype = "niimbot_b1"
        else:
            ptype = "mt610"

        queue = str(entry.get("queue") or subdir or "iDPRT_MT610")

        jobs.append({
            "filename": rel_name,
            "job_id": str(entry.get("job_id") or fallback_job_id),
            "user": str(entry.get("user") or "airprint"),
            "title": str(entry.get("title") or base_name),
            "size_bytes": int(entry.get("size_bytes") if entry.get("size_bytes") is not None else fallback_size),
            "created_at": entry.get("created_at") or fallback_created,
            "printer_type": ptype,
            "printer_label": _printer_label(ptype, queue),
            "queue": queue,
        })
    return jobs


def read_ppd_default_media(printer_name: str) -> str | None:
    ppd_path = os.path.join(PPD_DIR, f"{printer_name}.ppd")
    try:
        with open(ppd_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("*DefaultPageSize:"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return None


def parse_lpoptions(text: str) -> dict[str, str]:
    opts: dict[str, str] = {}
    for match in re.finditer(r"([A-Za-z0-9_.-]+)=('[^']*'|\"[^\"]*\"|\S+)", text):
        key = match.group(1)
        val = match.group(2).strip("'\"")
        opts[key] = val
    return opts


def get_printers() -> list[dict]:
    printers: dict[str, dict] = {}

    rc_v, out_v, _ = run_cmd(["lpstat", "-v"])
    if rc_v == 0:
        for line in out_v.splitlines():
            m = re.match(r"^device for\s+(\S+):\s+(\S+)", line.strip())
            if not m:
                continue
            name = m.group(1).rstrip(":")
            uri = m.group(2)
            bt_mac = None
            printer_model = "USB / Network"
            low_uri = uri.lower()
            if low_uri.startswith("mt610bt://"):
                bt_mac = format_mac(urlparse(uri).netloc)
                printer_model = "iDPRT MT610"
            elif low_uri.startswith("niimbotbt://"):
                parsed_uri = urlparse(uri)
                model_key = (parsed_uri.netloc or "").lower()
                bt_mac = format_mac((parsed_uri.path or "").strip("/"))
                if model_key == "b1":
                    printer_model = "NIIMBOT B1"
                elif model_key == "d110":
                    printer_model = "NIIMBOT D110"
                else:
                    printer_model = f"NIIMBOT {model_key.upper()}"
            printers[name] = {
                "name": name,
                "uri": uri,
                "bluetooth_mac": bt_mac,
                "printer_model": printer_model,
                "state": "unknown",
                "status_text": "",
                "accepting": True,
                "default_media": None,
                "shared": False,
            }

    rc_p, out_p, _ = run_cmd(["lpstat", "-p"])
    if rc_p == 0:
        current_name = None
        for line in out_p.splitlines():
            m = re.match(r"^printer\s+(\S+)\s+(.*)$", line.strip())
            if m:
                current_name = m.group(1)
                rest = m.group(2)
                entry = printers.setdefault(current_name, {
                    "name": current_name,
                    "uri": "",
                    "bluetooth_mac": None,
                    "state": "unknown",
                    "status_text": "",
                    "accepting": True,
                    "default_media": None,
                    "shared": False,
                })
                low = rest.lower()
                if "disabled" in low:
                    entry["state"] = "disabled"
                elif "now printing" in low or "printing" in low:
                    entry["state"] = "printing"
                elif "is idle" in low:
                    entry["state"] = "idle"
                else:
                    entry["state"] = "unknown"
                entry["status_text"] = rest.strip()
            elif current_name and line.startswith("\t") and line.strip():
                printers[current_name]["status_text"] = (
                    f"{printers[current_name]['status_text']} — {line.strip()}"
                ).strip(" —")

    rc_a, out_a, _ = run_cmd(["lpstat", "-a"])
    if rc_a == 0:
        for line in out_a.splitlines():
            m = re.match(r"^(\S+)\s+(not accepting|accepting)", line.strip(), re.IGNORECASE)
            if m and m.group(1) in printers:
                printers[m.group(1)]["accepting"] = m.group(2).lower() == "accepting"

    saved_all = load_all_printer_settings()
    for name, entry in printers.items():
        rc_o, out_o, _ = run_cmd(["lpoptions", "-p", name])
        if rc_o == 0:
            opts = parse_lpoptions(out_o)
            entry["shared"] = opts.get("printer-is-shared", "false").lower() == "true"
            entry["default_media"] = opts.get("media-default") or opts.get("media") or opts.get("PageSize")
            if opts.get("printer-info"):
                entry["display_name"] = opts["printer-info"]
        saved = saved_all.get(name) if isinstance(saved_all.get(name), dict) else {}
        if saved.get("display_name"):
            entry["display_name"] = str(saved["display_name"])
        else:
            entry.setdefault("display_name", name)
        if saved.get("paper_size"):
            entry["default_media"] = str(saved["paper_size"])
        if not entry["default_media"]:
            entry["default_media"] = read_ppd_default_media(name) or "Letter"
        entry["has_preview"] = os.path.isfile(f"{PREVIEW_PREFIX}{name}.png")

    return [printers[k] for k in sorted(printers.keys())]


def load_all_printer_settings() -> dict:
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}


def save_printer_settings(printer_name: str, entry: dict) -> tuple[bool, str]:
    all_settings = load_all_printer_settings()
    all_settings[printer_name] = entry
    tmp_path = f"{SETTINGS_PATH}.tmp"
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(all_settings, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, SETTINGS_PATH)
        return True, ""
    except OSError as exc:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False, str(exc)


def _safe_queue_filename(printer_name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", printer_name) or "printer"


def _find_model_ppd_by_pcfilename(pcfilename: str) -> str | None:
    target = os.path.basename(pcfilename.strip().strip('"')).lower()
    if not target or not os.path.isdir(MODEL_PPD_DIR):
        return None
    for dirpath, _dirnames, filenames in os.walk(MODEL_PPD_DIR):
        for fname in filenames:
            if fname.lower() == target:
                return os.path.join(dirpath, fname)
    return None


def _resolve_master_ppd(printer_name: str, printer_info: dict | None = None) -> str | None:
    """Locate the untouched master PPD template for a printer queue."""
    uri_low = str((printer_info or {}).get("uri") or "").lower()
    mapped_name = None
    if uri_low.startswith("niimbotbt://b1/"):
        mapped_name = "NIIMBOT_B1.ppd"
    elif uri_low.startswith("niimbotbt://d110/"):
        mapped_name = "NIIMBOT_D110.ppd"
    elif uri_low.startswith("mt610bt://"):
        mapped_name = "iDPRT_MT610.ppd"
    if mapped_name:
        candidate = os.path.join(MODEL_PPD_DIR, mapped_name)
        if os.path.isfile(candidate):
            return candidate

    active_ppd = os.path.join(PPD_DIR, f"{printer_name}.ppd")
    backup_ppd = os.path.join(PPD_DIR, f"{_safe_queue_filename(printer_name)}.master.ppd")

    if os.path.isfile(active_ppd):
        try:
            with open(active_ppd, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("*PCFileName:"):
                        pcfile = line.split(":", 1)[1].strip()
                        hit = _find_model_ppd_by_pcfilename(pcfile)
                        if hit:
                            return hit
                        break
        except OSError:
            pass

    if os.path.isfile(backup_ppd):
        return backup_ppd

    if os.path.isfile(active_ppd):
        try:
            with open(active_ppd, "rb") as src, open(backup_ppd, "wb") as dst:
                dst.write(src.read())
            return backup_ppd
        except OSError:
            return active_ppd
    return None


def _parse_ppd_paper_sizes(ppd_path: str) -> list[dict]:
    sizes: list[dict] = []
    seen: set[str] = set()
    try:
        with open(ppd_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = re.match(r"^\*PageSize\s+([^/\s:]+)(?:/([^:]+))?:", line)
                if not m:
                    continue
                key = m.group(1).strip()
                label = (m.group(2) or key).strip()
                if key and key not in seen and not key.startswith("Custom."):
                    seen.add(key)
                    sizes.append({"value": key, "label": label})
    except OSError:
        pass
    return sizes


def _ppd_page_size_labels(printer_name: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    ppd_path = os.path.join(PPD_DIR, f"{printer_name}.ppd")
    for item in _parse_ppd_paper_sizes(ppd_path):
        labels[item["value"]] = item["label"]
    return labels


def get_available_paper_sizes(printer_name: str, printer_info: dict | None = None) -> list[dict]:
    """Always list all sizes from the untouched master PPD when available."""
    master_ppd = _resolve_master_ppd(printer_name, printer_info)
    if master_ppd:
        master_sizes = _parse_ppd_paper_sizes(master_ppd)
        if master_sizes:
            return master_sizes

    labels = _ppd_page_size_labels(printer_name)
    sizes: list[dict] = []
    seen: set[str] = set()
    rc, out, _ = run_cmd(["lpoptions", "-p", printer_name, "-l"])
    if rc == 0:
        for line in out.splitlines():
            if not line.startswith("PageSize/"):
                continue
            _, rest = line.split(":", 1)
            for token in rest.strip().split():
                key = token.lstrip("*")
                if key and key not in seen and not key.startswith("Custom."):
                    seen.add(key)
                    sizes.append({"value": key, "label": labels.get(key, key)})
    if not sizes and labels:
        for key, lbl in labels.items():
            sizes.append({"value": key, "label": lbl})
    return sizes


def build_filtered_ppd(
    master_ppd_path: str,
    enabled_sizes: list[str],
    default_size: str,
    output_path: str,
) -> bool:
    """Write a filtered PPD containing only enabled_sizes with default_size set."""
    enabled_set = {s for s in enabled_sizes if s}
    if not enabled_set:
        return False
    if default_size not in enabled_set:
        default_size = enabled_sizes[0]

    default_re = re.compile(r"^\*(DefaultPageSize|DefaultPageRegion|DefaultImageableArea|DefaultPaperDimension):")
    size_entry_re = re.compile(r"^\*(?:PageSize|PageRegion|ImageableArea|PaperDimension)\s+([^/\s:]+)")
    localized_size_re = re.compile(r"^\*[A-Za-z0-9_]+\.(?:PageSize|PageRegion)\s+([^/\s:]+)")

    out_lines: list[str] = []
    try:
        with open(master_ppd_path, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.rstrip("\r\n")
                m_def = default_re.match(line)
                if m_def:
                    out_lines.append(f"*{m_def.group(1)}: {default_size}")
                    continue
                m_sz = size_entry_re.match(line)
                if m_sz:
                    key = m_sz.group(1).strip()
                    if key not in enabled_set:
                        continue
                    out_lines.append(line)
                    continue
                m_loc = localized_size_re.match(line)
                if m_loc:
                    key = m_loc.group(1).strip()
                    if key not in enabled_set:
                        continue
                    out_lines.append(line)
                    continue
                out_lines.append(line)

        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        tmp_path = f"{output_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as out_fh:
            out_fh.write("\n".join(out_lines) + "\n")
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.replace(tmp_path, output_path)
        os.chmod(output_path, 0o644)
        return True
    except OSError as exc:
        log(f"Warning: failed to write filtered PPD {output_path}: {exc}")
        return False


def apply_printer_cups_settings(
    printer_name: str,
    entry: dict,
    printer_info: dict | None = None,
) -> tuple[bool, str]:
    """Apply display_name, default paper_size, and filtered PPD via lpadmin."""
    display_name = str(entry.get("display_name") or "").strip()
    default_size = str(entry.get("paper_size") or "").strip()
    raw_enabled = entry.get("enabled_paper_sizes")

    master_ppd = _resolve_master_ppd(printer_name, printer_info)
    filtered_ppd_path = None
    if master_ppd:
        master_keys = [item["value"] for item in _parse_ppd_paper_sizes(master_ppd)]
        if master_keys:
            if isinstance(raw_enabled, list) and raw_enabled:
                enabled_set = {str(s).strip() for s in raw_enabled if str(s).strip()}
                enabled = [k for k in master_keys if k in enabled_set]
            else:
                enabled = list(master_keys)
            if not enabled:
                enabled = list(master_keys)
            if not default_size or default_size not in enabled:
                default_size = enabled[0]
            candidate_path = os.path.join(
                FILTERED_PPD_DIR, f"{_safe_queue_filename(printer_name)}_filtered.ppd"
            )
            if build_filtered_ppd(master_ppd, enabled, default_size, candidate_path):
                filtered_ppd_path = candidate_path

    lp_cmd = ["lpadmin", "-p", printer_name]
    if filtered_ppd_path:
        lp_cmd.extend(["-P", filtered_ppd_path])
    if display_name:
        lp_cmd.extend(["-D", display_name])
    if default_size:
        lp_cmd.extend(["-o", f"PageSize={default_size}", "-o", f"media-default={default_size}"])

    rc, _, lp_err = run_cmd(lp_cmd)
    if rc != 0:
        return False, (lp_err or "lpadmin failed").strip()
    return True, ""


def apply_all_saved_settings() -> int:
    """Re-apply persisted display_name, default media, and filtered PPDs on startup."""
    saved_all = load_all_printer_settings()
    if not saved_all:
        return 0
    printers = {p["name"]: p for p in get_printers()}
    errors = 0
    for qname, entry in saved_all.items():
        if not isinstance(entry, dict) or qname not in printers:
            continue
        ok, err = apply_printer_cups_settings(qname, entry, printers[qname])
        if ok:
            enabled = entry.get("enabled_paper_sizes")
            size_info = f"{len(enabled)} enabled" if isinstance(enabled, list) and enabled else "all"
            log(
                f"Applied saved settings for '{qname}' "
                f"(default={entry.get('paper_size') or 'ppd'}, sizes={size_info})."
            )
        else:
            errors += 1
            log(f"Warning: failed applying saved settings for '{qname}': {err}")
    return 0 if errors == 0 else 1


def _printer_limits(printer_info: dict) -> tuple[bool, int, int, int]:
    """Return (is_niimbot, min_darkness, max_darkness, default_darkness)."""
    uri_low = str(printer_info.get("uri") or "").lower()
    if uri_low.startswith("niimbotbt://d110/"):
        return True, 1, 3, 2
    if uri_low.startswith("niimbotbt://b1/"):
        return True, 1, 5, 3
    return False, 1, 5, 3


def get_printer_settings_payload(raw_name: str) -> tuple[bool, dict, int]:
    name = validate_printer_name(raw_name)
    if not name:
        return False, {"error": "Unknown printer queue"}, HTTPStatus.NOT_FOUND

    printers = {p["name"]: p for p in get_printers()}
    info = printers[name]
    saved = load_all_printer_settings().get(name) or {}
    is_niimbot, min_dark, max_dark, def_dark = _printer_limits(info)
    paper_sizes = get_available_paper_sizes(name, info)
    all_keys = [item["value"] for item in paper_sizes]

    raw_enabled = saved.get("enabled_paper_sizes")
    if isinstance(raw_enabled, list) and raw_enabled and all_keys:
        enabled_set = {str(s).strip() for s in raw_enabled if str(s).strip()}
        enabled_paper_sizes = [k for k in all_keys if k in enabled_set]
        if not enabled_paper_sizes:
            enabled_paper_sizes = list(all_keys)
    else:
        enabled_paper_sizes = list(all_keys)

    paper_size = str(saved.get("paper_size") or info.get("default_media") or "")
    if enabled_paper_sizes and paper_size not in enabled_paper_sizes:
        paper_size = enabled_paper_sizes[0]

    try:
        darkness = int(saved.get("darkness") if saved.get("darkness") is not None else def_dark)
    except (TypeError, ValueError):
        darkness = def_dark
    darkness = max(min_dark, min(max_dark, darkness))

    try:
        rotation = int(saved.get("rotation") or 0)
    except (TypeError, ValueError):
        rotation = 0
    if rotation not in (0, 90, 180, 270):
        rotation = 0

    dither_mode = str(saved.get("dither_mode") or "auto").strip().lower()
    if dither_mode not in ("auto", "dither", "threshold"):
        dither_mode = "auto"

    return True, {
        "printer": name,
        "printer_model": info.get("printer_model") or "",
        "is_niimbot": is_niimbot,
        "settings": {
            "display_name": str(saved.get("display_name") or info.get("display_name") or name),
            "paper_size": paper_size,
            "enabled_paper_sizes": enabled_paper_sizes,
            "darkness": darkness,
            "rotation": rotation,
            "dither_mode": dither_mode,
        },
        "limits": {
            "min_darkness": min_dark,
            "max_darkness": max_dark,
        },
        "paper_sizes": paper_sizes,
        "has_preview": os.path.isfile(f"{PREVIEW_PREFIX}{name}.png"),
    }, HTTPStatus.OK


def update_printer_settings(raw_name: str, body: dict) -> tuple[bool, dict, int]:
    name = validate_printer_name(raw_name)
    if not name:
        return False, {"error": "Unknown printer queue"}, HTTPStatus.NOT_FOUND

    printers = {p["name"]: p for p in get_printers()}
    info = printers[name]
    is_niimbot, min_dark, max_dark, def_dark = _printer_limits(info)
    paper_sizes = get_available_paper_sizes(name, info)
    all_keys = [item["value"] for item in paper_sizes]

    display_name = str(body.get("display_name") or "").strip()[:80]
    paper_size = str(body.get("paper_size") or "").strip()
    if paper_size and not re.match(r"^[A-Za-z0-9_.-]+$", paper_size):
        return False, {"error": "Invalid paper size value"}, HTTPStatus.BAD_REQUEST

    raw_enabled = body.get("enabled_paper_sizes")
    if isinstance(raw_enabled, list):
        req_set = {str(s).strip() for s in raw_enabled if str(s).strip()}
        if all_keys:
            enabled_paper_sizes = [k for k in all_keys if k in req_set]
        else:
            enabled_paper_sizes = [s for s in req_set if re.match(r"^[A-Za-z0-9_.-]+$", s)]
        if not enabled_paper_sizes:
            return False, {"error": "At least one paper size must remain enabled"}, HTTPStatus.BAD_REQUEST
    else:
        enabled_paper_sizes = list(all_keys)

    if enabled_paper_sizes and paper_size not in enabled_paper_sizes:
        paper_size = enabled_paper_sizes[0]

    try:
        darkness = int(body.get("darkness") if body.get("darkness") is not None else def_dark)
    except (TypeError, ValueError):
        darkness = def_dark
    darkness = max(min_dark, min(max_dark, darkness))

    try:
        rotation = int(body.get("rotation") or 0)
    except (TypeError, ValueError):
        rotation = 0
    if rotation not in (0, 90, 180, 270):
        return False, {"error": "Rotation must be 0, 90, 180, or 270"}, HTTPStatus.BAD_REQUEST

    dither_mode = str(body.get("dither_mode") or "auto").strip().lower()
    if dither_mode not in ("auto", "dither", "threshold"):
        return False, {"error": "Print mode must be auto, dither, or threshold"}, HTTPStatus.BAD_REQUEST

    entry = {
        "display_name": display_name or name,
        "paper_size": paper_size,
        "enabled_paper_sizes": enabled_paper_sizes,
        "darkness": darkness,
        "rotation": rotation if is_niimbot else 0,
        "dither_mode": dither_mode if is_niimbot else "auto",
    }
    ok, err = save_printer_settings(name, entry)
    if not ok:
        return False, {"error": f"Failed to save settings: {err}"}, HTTPStatus.INTERNAL_SERVER_ERROR

    applied_ok, lp_err = apply_printer_cups_settings(name, entry, info)
    if not applied_ok:
        return False, {
            "error": f"Saved settings, but lpadmin failed: {lp_err}",
            "settings": entry,
        }, HTTPStatus.INTERNAL_SERVER_ERROR

    return True, {
        "ok": True,
        "printer": name,
        "settings": entry,
        "message": f"Saved settings for {entry['display_name']}",
    }, HTTPStatus.OK


def read_printer_preview(raw_name: str) -> tuple[bytes | None, int]:
    name = unquote(raw_name).strip()
    if not SAFE_PRINTER_RE.match(name):
        return None, HTTPStatus.BAD_REQUEST
    path = f"{PREVIEW_PREFIX}{name}.png"
    real_path = os.path.realpath(path)
    if not real_path.startswith(os.path.realpath("/run") + os.sep) or not os.path.isfile(real_path):
        return None, HTTPStatus.NOT_FOUND
    try:
        with open(real_path, "rb") as fh:
            return fh.read(), HTTPStatus.OK
    except OSError:
        return None, HTTPStatus.NOT_FOUND


def build_status() -> dict:
    rc_r, out_r, _ = run_cmd(["lpstat", "-r"])
    cups_online = rc_r == 0 and "scheduler is running" in out_r.lower()

    avahi_online = os.path.exists(AVAHI_SOCKET)
    if avahi_online:
        rc_pg, _, _ = run_cmd(["pgrep", "-x", "avahi-daemon"])
        if rc_pg != 0:
            avahi_online = False

    spool_jobs = list_spool_jobs()
    spooler = read_spooler_status()
    spooler["queued_count"] = len(spool_jobs)
    if len(spool_jobs) == 0 and spooler.get("state") == "waiting_for_printer":
        spooler["state"] = "idle"
        spooler["current_job"] = None

    printers = get_printers() if cups_online else []

    return {
        "services": {
            "cupsd": {"online": cups_online},
            "avahi": {"online": avahi_online},
            "spooler": spooler,
        },
        "uptime_seconds": int(time.monotonic() - START_MONO),
        "waiting_count": len(spool_jobs),
        "printers": printers,
    }


def cancel_spool_job(raw_filename: str) -> tuple[bool, str, int]:
    rel = unquote(raw_filename).strip().lstrip("/")
    if "\\" in rel or ".." in rel:
        return False, "Invalid spool filename", HTTPStatus.BAD_REQUEST

    parts = rel.split("/")
    if len(parts) == 1:
        subdir, base = None, parts[0]
    elif len(parts) == 2 and SAFE_DIR_RE.match(parts[0]):
        subdir, base = parts[0], parts[1]
    else:
        return False, "Invalid spool filename", HTTPStatus.BAD_REQUEST

    if not SAFE_FILENAME_RE.match(base):
        return False, "Invalid spool filename", HTTPStatus.BAD_REQUEST

    stem, ext = os.path.splitext(base)
    target_dir = os.path.join(SPOOL_DIR, subdir) if subdir else SPOOL_DIR
    payload_ext = ".png" if ext == ".png" or subdir else ".bin"
    payload_path = os.path.join(target_dir, f"{stem}{payload_ext}")
    json_path = os.path.join(target_dir, f"{stem}.json")

    real_spool = os.path.realpath(SPOOL_DIR)
    real_target = os.path.realpath(payload_path)
    if not real_target.startswith(real_spool + os.sep):
        return False, "Invalid spool path", HTTPStatus.BAD_REQUEST

    removed_any = False
    for path in (payload_path, json_path):
        try:
            os.unlink(path)
            removed_any = True
        except FileNotFoundError:
            pass
        except OSError as exc:
            return False, f"Failed to remove {os.path.basename(path)}: {exc}", HTTPStatus.INTERNAL_SERVER_ERROR

    if not removed_any:
        return False, "Spool job not found", HTTPStatus.NOT_FOUND
    return True, f"Cancelled {rel}", HTTPStatus.OK


def clear_spool_jobs() -> tuple[bool, int, str]:
    if not os.path.isdir(SPOOL_DIR):
        return True, 0, "Spool is already empty"
    cleared = 0
    try:
        for name in os.listdir(SPOOL_DIR):
            full = os.path.join(SPOOL_DIR, name)
            if os.path.isfile(full) and (name.endswith(".bin") or name.endswith(".json")):
                os.unlink(full)
                if name.endswith(".bin"):
                    cleared += 1
            elif os.path.isdir(full) and SAFE_DIR_RE.match(name):
                for sub_name in os.listdir(full):
                    sub_full = os.path.join(full, sub_name)
                    if os.path.isfile(sub_full) and (
                        sub_name.endswith(".png") or sub_name.endswith(".json") or sub_name.endswith(".bin")
                    ):
                        os.unlink(sub_full)
                        if sub_name.endswith((".png", ".bin")):
                            cleared += 1
    except OSError as exc:
        return False, cleared, f"Failed to clear spool: {exc}"
    return True, cleared, f"Cleared {cleared} queued job(s)"


def trigger_spooler_retry() -> tuple[bool, str, int]:
    try:
        with open(SPOOLER_PID_PATH, "r", encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except FileNotFoundError:
        return False, "Bluetooth spooler is not running (PID file missing)", HTTPStatus.SERVICE_UNAVAILABLE
    except (OSError, ValueError) as exc:
        return False, f"Could not read spooler PID: {exc}", HTTPStatus.INTERNAL_SERVER_ERROR

    sig = getattr(signal, "SIGUSR1", None)
    if sig is None:
        return False, "SIGUSR1 not supported on this platform", HTTPStatus.INTERNAL_SERVER_ERROR

    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return False, "Bluetooth spooler process is not running", HTTPStatus.SERVICE_UNAVAILABLE
    except OSError as exc:
        return False, f"Failed to signal spooler: {exc}", HTTPStatus.INTERNAL_SERVER_ERROR

    return True, "Triggered immediate Bluetooth retry", HTTPStatus.OK


def reset_bluetooth_and_retry() -> tuple[bool, str, int]:
    """Power-cycle hci0 via bluetoothctl (fallback: hciconfig) and wake spooler."""
    env = {**os.environ, "DBUS_SYSTEM_BUS_ADDRESS": f"unix:path={HOST_DBUS_SOCKET}"}

    reset_ok = False
    reset_err = ""
    try:
        r_off = subprocess.run(
            ["bluetoothctl", "power", "off"],
            capture_output=True,
            text=True,
            timeout=8,
            env=env,
            check=False,
        )
        time.sleep(2)
        r_on = subprocess.run(
            ["bluetoothctl", "power", "on"],
            capture_output=True,
            text=True,
            timeout=8,
            env=env,
            check=False,
        )
        if r_off.returncode == 0 and r_on.returncode == 0:
            reset_ok = True
        else:
            reset_err = (r_on.stderr or r_off.stderr or r_on.stdout or r_off.stdout or "").strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        reset_err = str(exc)

    if not reset_ok:
        try:
            r_hci = subprocess.run(
                ["hciconfig", "hci0", "reset"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if r_hci.returncode == 0:
                reset_ok = True
            else:
                reset_err = (r_hci.stderr or r_hci.stdout or reset_err or "hciconfig failed").strip()
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            reset_err = str(exc) if not reset_err else f"{reset_err}; {exc}"

    if not reset_ok:
        return False, f"Failed to reset Bluetooth adapter: {reset_err}", HTTPStatus.INTERNAL_SERVER_ERROR

    time.sleep(1)
    retry_ok, retry_msg, _ = trigger_spooler_retry()
    if retry_ok:
        return True, "Bluetooth adapter reset; triggered spooler retry", HTTPStatus.OK
    return True, f"Bluetooth adapter reset ({retry_msg})", HTTPStatus.OK


def validate_printer_name(raw_name: str) -> str | None:
    name = unquote(raw_name).strip()
    if not SAFE_PRINTER_RE.match(name):
        return None
    known = {p["name"] for p in get_printers()}
    if name not in known:
        return None
    return name


def _load_label_font(size: int):
    from PIL import ImageFont

    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/opentype/urw-base35/NimbusSans-Bold.otf",
    ):
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    # Pillow 9.4 (Debian Bookworm) load_default() does not accept a size argument.
    return ImageFont.load_default()


def _generate_niimbot_test_label(display_name: str, model: str, paper_size: str) -> str:
    """Create a compact single-label PNG test graphic sized to the active label."""
    from PIL import Image, ImageDraw

    target_w, target_h = resolve_canvas_size(model, paper_size)
    rotate_for_tape = target_w < target_h
    draw_w, draw_h = (target_h, target_w) if rotate_for_tape else (target_w, target_h)

    img = Image.new("L", (draw_w, draw_h), 255)
    draw = ImageDraw.Draw(img)

    inset = 4 if str(model).lower() == "d110" else 6
    draw.rectangle(
        [inset, inset, max(inset + 1, draw_w - inset - 1), max(inset + 1, draw_h - inset - 1)],
        outline=0,
        width=2,
    )

    lines = [
        (display_name[:28], max(11, min(28, draw_h // 5))),
        (f"{paper_size} · {target_w}x{target_h}", max(10, min(20, draw_h // 7))),
        ("AirPrint Hub Test", max(9, min(18, draw_h // 8))),
    ]

    max_text_w = max(24, draw_w - 2 * (inset + 4))
    max_text_h = max(20, draw_h - 2 * (inset + 3))
    measured = []
    gap = max(3, draw_h // 22)
    total_h = 0
    for text, fsize in lines:
        use_size = fsize
        while use_size >= 9:
            font = _load_label_font(use_size)
            bbox = draw.textbbox((0, 0), text, font=font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            if tw <= max_text_w:
                break
            use_size -= 1
        measured.append((text, font, tw, th, bbox[1]))
        total_h += th
    total_h += gap * (len(measured) - 1)
    if total_h > max_text_h and gap > 2:
        gap = max(1, (max_text_h - sum(m[3] for m in measured)) // max(1, len(measured) - 1))
        total_h = sum(m[3] for m in measured) + gap * (len(measured) - 1)

    y = max(inset + 3, (draw_h - total_h) // 2)
    for text, font, tw, th, top_offset in measured:
        x = max(inset + 3, (draw_w - tw) // 2)
        draw.text((x, y - top_offset), text, fill=0, font=font)
        y += th + gap

    if rotate_for_tape:
        img = img.rotate(90, expand=True, fillcolor=255)

    fd, tmp_path = tempfile.mkstemp(prefix="niimbot_test_", suffix=".png")
    os.close(fd)
    img.save(tmp_path, format="PNG")
    return tmp_path


def print_test_page(raw_name: str) -> tuple[bool, str, int]:
    name = validate_printer_name(raw_name)
    if not name:
        return False, "Unknown printer queue", HTTPStatus.NOT_FOUND

    info = {p["name"]: p for p in get_printers()}.get(name, {})
    uri_low = str(info.get("uri") or "").lower()
    if uri_low.startswith("niimbotbt://"):
        parsed_uri = urlparse(str(info.get("uri") or ""))
        model = (parsed_uri.netloc or "").strip().lower()
        if model not in ("b1", "d110"):
            model = "d110" if "d110" in name.lower() else "b1"
        paper_size = str(
            info.get("default_media") or ("Label12x40" if model == "d110" else "Label50x30")
        )
        display_name = str(info.get("display_name") or name)
        tmp_png = None
        try:
            tmp_png = _generate_niimbot_test_label(display_name, model, paper_size)
            rc, out, err = run_cmd(
                [
                    "lp",
                    "-d",
                    name,
                    "-o",
                    f"PageSize={paper_size}",
                    "-o",
                    f"media={paper_size}",
                    "-t",
                    "AirPrint Hub Test Label",
                    tmp_png,
                ],
                timeout=15,
            )
            if rc != 0:
                return False, (err or out or "lp command failed").strip(), HTTPStatus.INTERNAL_SERVER_ERROR
            return True, (out.strip() or f"Submitted test label ({paper_size}) to {name}"), HTTPStatus.OK
        except Exception as exc:
            return False, f"Failed to generate test label: {exc}", HTTPStatus.INTERNAL_SERVER_ERROR
        finally:
            if tmp_png:
                try:
                    os.unlink(tmp_png)
                except OSError:
                    pass

    test_file = next((p for p in TESTPRINT_CANDIDATES if os.path.isfile(p)), None)
    if not test_file:
        return False, "CUPS test page file not found", HTTPStatus.INTERNAL_SERVER_ERROR

    rc, out, err = run_cmd(["lp", "-d", name, "-t", "AirPrint Hub Test Page", test_file], timeout=15)
    if rc != 0:
        return False, (err or out or "lp command failed").strip(), HTTPStatus.INTERNAL_SERVER_ERROR
    return True, (out.strip() or f"Submitted test page to {name}"), HTTPStatus.OK


def toggle_printer(raw_name: str) -> tuple[bool, dict, int]:
    name = validate_printer_name(raw_name)
    if not name:
        return False, {"error": "Unknown printer queue"}, HTTPStatus.NOT_FOUND

    printers = {p["name"]: p for p in get_printers()}
    current = printers.get(name, {})
    if current.get("state") == "disabled":
        rc1, _, err1 = run_cmd(["cupsaccept", name])
        rc2, _, err2 = run_cmd(["cupsenable", name])
        if rc1 != 0 or rc2 != 0:
            return False, {"error": (err2 or err1 or "Failed to resume printer").strip()}, HTTPStatus.INTERNAL_SERVER_ERROR
        return True, {"ok": True, "printer": name, "state": "idle", "message": f"Resumed {name}"}, HTTPStatus.OK

    rc, _, err = run_cmd(["cupsdisable", "-r", "Paused from MT610 Dashboard", name])
    if rc != 0:
        return False, {"error": (err or "Failed to pause printer").strip()}, HTTPStatus.INTERNAL_SERVER_ERROR
    return True, {"ok": True, "printer": name, "state": "disabled", "message": f"Paused {name}"}, HTTPStatus.OK


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>AirPrint Hub</title>
<style>
  :root {
    --bg: #f4f6f9;
    --surface: #ffffff;
    --surface-2: #f0f4f8;
    --border: rgba(15, 23, 42, 0.09);
    --border-strong: rgba(15, 23, 42, 0.16);
    --text: #0f172a;
    --text-muted: #64748b;
    --accent: #0284c7;
    --accent-soft: rgba(2, 132, 199, 0.12);
    --green: #16a34a;
    --green-soft: rgba(22, 163, 74, 0.13);
    --amber: #d97706;
    --amber-soft: rgba(217, 119, 6, 0.14);
    --red: #dc2626;
    --red-soft: rgba(220, 38, 38, 0.13);
    --shadow: 0 1px 3px rgba(15, 23, 42, 0.06), 0 4px 14px rgba(15, 23, 42, 0.04);
    --radius: 14px;
    --radius-sm: 10px;
  }

  [data-theme="dark"] {
    --bg: #0f1419;
    --surface: #171e27;
    --surface-2: #1f2937;
    --border: rgba(255, 255, 255, 0.08);
    --border-strong: rgba(255, 255, 255, 0.16);
    --text: #e6edf3;
    --text-muted: #8b9bb0;
    --accent: #38bdf8;
    --accent-soft: rgba(56, 189, 248, 0.14);
    --green: #22c55e;
    --green-soft: rgba(34, 197, 94, 0.15);
    --amber: #f59e0b;
    --amber-soft: rgba(245, 158, 11, 0.16);
    --red: #f87171;
    --red-soft: rgba(248, 113, 113, 0.15);
    --shadow: 0 2px 10px rgba(0, 0, 0, 0.32);
  }

  * { box-sizing: border-box; }
  html { scroll-behavior: smooth; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, "Helvetica Neue", Arial, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }

  .wrap {
    max-width: 1120px;
    margin: 0 auto;
    padding: 24px 20px 44px;
  }

  /* Header */
  .topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    flex-wrap: wrap;
    margin-bottom: 24px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 14px;
  }
  .brand-icon {
    width: 44px;
    height: 44px;
    border-radius: 12px;
    background: var(--accent-soft);
    color: var(--accent);
    display: grid;
    place-items: center;
    border: 1px solid var(--border);
    flex-shrink: 0;
  }
  .brand h1 {
    margin: 0;
    font-size: 1.35rem;
    font-weight: 700;
    letter-spacing: -0.02em;
  }
  .brand-sub {
    font-size: 0.84rem;
    color: var(--text-muted);
  }
  .topbar-right {
    display: flex;
    align-items: center;
    gap: 10px;
  }

  /* Status Pill */
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 6px 13px;
    border-radius: 999px;
    font-size: 0.84rem;
    font-weight: 600;
    border: 1px solid transparent;
  }
  .pill .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: currentColor;
    box-shadow: 0 0 8px currentColor;
  }
  .pill.online { background: var(--green-soft); color: var(--green); border-color: rgba(34, 197, 94, 0.25); }
  .pill.waiting { background: var(--amber-soft); color: var(--amber); border-color: rgba(245, 158, 11, 0.28); }
  .pill.printing { background: var(--accent-soft); color: var(--accent); border-color: rgba(56, 189, 248, 0.28); }
  .pill.offline { background: var(--red-soft); color: var(--red); border-color: rgba(248, 113, 113, 0.28); }

  .icon-btn {
    width: 38px;
    height: 38px;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text);
    display: grid;
    place-items: center;
    cursor: pointer;
    transition: border-color 0.15s, background 0.15s;
  }
  .icon-btn:hover { border-color: var(--border-strong); background: var(--surface-2); }

  /* Metric Cards */
  .metrics {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 14px;
    margin-bottom: 26px;
  }
  .metric {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 18px 20px;
    box-shadow: var(--shadow);
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .metric-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    color: var(--text-muted);
    font-size: 0.82rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }
  .metric-val {
    font-size: 1.65rem;
    font-weight: 700;
    letter-spacing: -0.02em;
    line-height: 1.2;
  }
  .metric-sub {
    font-size: 0.82rem;
    color: var(--text-muted);
  }
  .text-green { color: var(--green); }
  .text-amber { color: var(--amber); }
  .text-red { color: var(--red); }
  .text-accent { color: var(--accent); }

  /* Sections */
  .section {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    box-shadow: var(--shadow);
    padding: 20px;
    margin-bottom: 22px;
  }
  .section-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    margin-bottom: 16px;
  }
  .section-title {
    display: flex;
    align-items: center;
    gap: 10px;
    margin: 0;
    font-size: 1.05rem;
    font-weight: 700;
  }
  .count-badge {
    font-size: 0.78rem;
    font-weight: 600;
    padding: 2px 9px;
    border-radius: 999px;
    background: var(--surface-2);
    color: var(--text-muted);
    border: 1px solid var(--border);
  }
  .actions {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }

  /* Buttons */
  .btn {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    padding: 8px 14px;
    border-radius: var(--radius-sm);
    font-size: 0.84rem;
    font-weight: 600;
    border: 1px solid var(--border);
    background: var(--surface-2);
    color: var(--text);
    cursor: pointer;
    text-decoration: none;
    transition: background 0.15s, border-color 0.15s, opacity 0.15s;
  }
  .btn:hover:not(:disabled) { border-color: var(--border-strong); filter: brightness(1.04); }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-primary {
    background: var(--accent);
    border-color: transparent;
    color: #ffffff;
  }
  [data-theme="dark"] .btn-primary { color: #082032; }
  .btn-danger {
    background: var(--red-soft);
    color: var(--red);
    border-color: rgba(248, 113, 113, 0.25);
  }
  .btn-sm { padding: 6px 11px; font-size: 0.8rem; }

  /* Printer Cards */
  .printer-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
    gap: 14px;
  }
  .printer-card {
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .printer-top {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 10px;
  }
  .printer-name {
    font-size: 1rem;
    font-weight: 700;
    margin: 0 0 3px;
  }
  .printer-uri {
    font-size: 0.78rem;
    color: var(--text-muted);
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    word-break: break-all;
  }
  .badges { display: flex; gap: 6px; flex-wrap: wrap; }
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 0.74rem;
    font-weight: 600;
  }
  .badge.idle { background: var(--green-soft); color: var(--green); }
  .badge.printing { background: var(--accent-soft); color: var(--accent); }
  .badge.disabled { background: var(--amber-soft); color: var(--amber); }
  .badge.shared { background: var(--accent-soft); color: var(--accent); }
  .badge.unshared { background: var(--surface); color: var(--text-muted); border: 1px solid var(--border); }

  .meta-row {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .chip {
    font-size: 0.78rem;
    color: var(--text-muted);
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 4px 9px;
  }
  .chip strong { color: var(--text); font-weight: 600; }

  .printer-actions {
    display: flex;
    gap: 8px;
    margin-top: auto;
    padding-top: 4px;
  }

  /* Spool Queue */
  .spool-banner {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    padding: 10px 14px;
    border-radius: var(--radius-sm);
    background: var(--amber-soft);
    color: var(--amber);
    font-size: 0.84rem;
    font-weight: 500;
    margin-bottom: 14px;
  }
  .spool-list {
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .spool-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    flex-wrap: wrap;
    padding: 13px 15px;
    border-radius: 12px;
    background: var(--surface-2);
    border: 1px solid var(--border);
  }
  .spool-info { min-width: 0; flex: 1; }
  .spool-title {
    font-weight: 600;
    font-size: 0.94rem;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .spool-meta {
    font-size: 0.8rem;
    color: var(--text-muted);
    display: flex;
    gap: 12px;
    flex-wrap: wrap;
    margin-top: 2px;
  }
  .empty {
    text-align: center;
    padding: 30px 16px;
    color: var(--text-muted);
    border: 1px dashed var(--border-strong);
    border-radius: 12px;
    font-size: 0.9rem;
  }
  .empty strong { display: block; color: var(--text); margin-bottom: 4px; }

  /* Quick Nav Grid (Matter Hub style) */
  .nav-heading {
    font-size: 0.82rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--text-muted);
    margin: 4px 0 12px;
  }
  .nav-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 12px;
  }
  .nav-tile {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 8px;
    padding: 16px;
    border-radius: var(--radius);
    background: var(--surface);
    border: 1px solid var(--border);
    box-shadow: var(--shadow);
    color: var(--text);
    text-decoration: none;
    cursor: pointer;
    transition: transform 0.14s, border-color 0.15s, background 0.15s;
  }
  .nav-tile:hover {
    transform: translateY(-2px);
    border-color: var(--accent);
    background: var(--surface-2);
  }
  .nav-tile-icon {
    width: 34px;
    height: 34px;
    border-radius: 9px;
    background: var(--accent-soft);
    color: var(--accent);
    display: grid;
    place-items: center;
  }
  .nav-tile-label { font-size: 0.88rem; font-weight: 700; }
  .nav-tile-desc { font-size: 0.76rem; color: var(--text-muted); }

  /* Toast */
  .toast {
    position: fixed;
    right: 20px;
    bottom: 20px;
    padding: 11px 16px;
    border-radius: 10px;
    background: var(--text);
    color: var(--bg);
    font-size: 0.86rem;
    font-weight: 600;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.25);
    opacity: 0;
    transform: translateY(10px);
    pointer-events: none;
    transition: opacity 0.2s, transform 0.2s;
    z-index: 100;
  }
  .toast.show { opacity: 1; transform: translateY(0); }
  .toast.error { background: var(--red); color: #fff; }

  /* Settings Modal */
  .modal-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(15, 23, 42, 0.58);
    display: none;
    align-items: center;
    justify-content: center;
    padding: 18px;
    z-index: 90;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    width: 100%;
    max-width: 480px;
    max-height: 92vh;
    overflow-y: auto;
    background: var(--surface);
    border: 1px solid var(--border-strong);
    border-radius: var(--radius);
    box-shadow: 0 20px 50px rgba(0, 0, 0, 0.35);
    padding: 22px;
  }
  .modal-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 16px;
  }
  .modal-title { margin: 0; font-size: 1.08rem; font-weight: 700; }
  .form-group { margin-bottom: 14px; }
  .form-label {
    display: flex;
    justify-content: space-between;
    font-size: 0.82rem;
    font-weight: 600;
    color: var(--text-muted);
    margin-bottom: 6px;
  }
  .form-input, .form-select {
    width: 100%;
    padding: 9px 12px;
    border-radius: var(--radius-sm);
    border: 1px solid var(--border-strong);
    background: var(--surface-2);
    color: var(--text);
    font-size: 0.9rem;
    font-family: inherit;
  }
  .form-range { width: 100%; accent-color: var(--accent); cursor: pointer; }
  .paper-size-list {
    display: flex;
    flex-direction: column;
    gap: 6px;
    max-height: 170px;
    overflow-y: auto;
    padding: 8px 10px;
    border-radius: var(--radius-sm);
    border: 1px solid var(--border-strong);
    background: var(--surface-2);
  }
  .paper-size-item {
    display: flex;
    align-items: center;
    gap: 9px;
    font-size: 0.86rem;
    color: var(--text);
    cursor: pointer;
    padding: 3px 2px;
  }
  .paper-size-item input[type="checkbox"] {
    width: 16px;
    height: 16px;
    accent-color: var(--accent);
    cursor: pointer;
    flex-shrink: 0;
  }
  .preview-box {
    margin-top: 8px;
    border: 1px dashed var(--border-strong);
    border-radius: var(--radius-sm);
    background: #ffffff;
    padding: 10px;
    text-align: center;
  }
  .preview-box img {
    max-width: 100%;
    max-height: 180px;
    object-fit: contain;
    image-rendering: pixelated;
  }
  .modal-actions {
    display: flex;
    justify-content: flex-end;
    gap: 8px;
    margin-top: 18px;
  }

  @media (max-width: 900px) {
    .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .nav-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
  @media (max-width: 540px) {
    .metrics { grid-template-columns: 1fr; }
    .nav-grid { grid-template-columns: 1fr; }
    .wrap { padding: 16px 14px 36px; }
  }
</style>
</head>
<body>
<div class="wrap" id="top">
  <!-- Header -->
  <header class="topbar">
    <div class="brand">
      <div class="brand-icon" aria-hidden="true">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <polyline points="6 9 6 2 18 2 18 9"></polyline>
          <path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"></path>
          <rect x="6" y="14" width="12" height="8"></rect>
        </svg>
      </div>
      <div>
        <h1>AirPrint Hub</h1>
        <div class="brand-sub" id="brandSub">Wireless AirPrint &amp; Bluetooth Print Server</div>
      </div>
    </div>
    <div class="topbar-right">
      <span class="pill online" id="globalPill"><span class="dot"></span><span id="globalPillText">Connecting...</span></span>
      <button class="icon-btn" id="refreshBtn" title="Refresh now" aria-label="Refresh">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <polyline points="23 4 23 10 17 10"></polyline>
          <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path>
        </svg>
      </button>
      <button class="icon-btn" id="themeBtn" title="Toggle dark/light theme" aria-label="Toggle theme">
        <svg id="themeIcon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="12" cy="12" r="5"></circle>
          <line x1="12" y1="1" x2="12" y2="3"></line><line x1="12" y1="21" x2="12" y2="23"></line>
          <line x1="4.22" y1="4.22" x2="5.64" y2="5.64"></line><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"></line>
          <line x1="1" y1="12" x2="3" y2="12"></line><line x1="21" y1="12" x2="23" y2="12"></line>
          <line x1="4.22" y1="19.78" x2="5.64" y2="18.36"></line><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"></line>
        </svg>
      </button>
    </div>
  </header>

  <!-- 4 Summary Metric Cards -->
  <section class="metrics" aria-label="Server summary">
    <div class="metric">
      <div class="metric-top"><span>Printers</span></div>
      <div class="metric-val" id="mPrinters">—</div>
      <div class="metric-sub" id="mPrintersSub">Loading queues...</div>
    </div>
    <div class="metric">
      <div class="metric-top"><span>Waiting in Spool</span></div>
      <div class="metric-val" id="mSpool">—</div>
      <div class="metric-sub" id="mSpoolSub">Checking /data/spool...</div>
    </div>
    <div class="metric">
      <div class="metric-top"><span>AirPrint / Avahi</span></div>
      <div class="metric-val" id="mAvahi">—</div>
      <div class="metric-sub" id="mAvahiSub">mDNS discovery</div>
    </div>
    <div class="metric">
      <div class="metric-top"><span>Print Engine</span></div>
      <div class="metric-val" id="mCups">—</div>
      <div class="metric-sub" id="mCupsSub">Uptime —</div>
    </div>
  </section>

  <!-- Printers Section -->
  <section class="section" id="printers">
    <div class="section-head">
      <h2 class="section-title">Printers <span class="count-badge" id="printerCountBadge">0</span></h2>
      <div class="actions">
        <button class="btn btn-primary" id="topTestPrintBtn" disabled>Test Print</button>
        <button class="btn btn-danger" id="topClearSpoolBtn" disabled>Clear Spool</button>
      </div>
    </div>
    <div id="printerContainer" class="printer-grid"></div>
  </section>

  <!-- Spool Queue Section -->
  <section class="section" id="spool">
    <div class="section-head">
      <h2 class="section-title">Spool Queue <span class="count-badge" id="spoolCountBadge">0</span></h2>
      <div class="actions">
        <span class="brand-sub" id="lastPrintedText"></span>
        <button class="btn btn-sm btn-primary" id="retrySpoolBtn" disabled>Retry Now</button>
        <button class="btn btn-sm" id="resetBtBtn">Reset BT</button>
        <button class="btn btn-sm btn-danger" id="clearSpoolBtn" disabled>Clear All</button>
      </div>
    </div>
    <div id="spoolBanner" class="spool-banner" style="display:none;"></div>
    <div id="spoolContainer"></div>
  </section>

  <!-- Quick Navigation Grid -->
  <div class="nav-heading">Quick Navigation</div>
  <nav class="nav-grid" aria-label="Quick navigation">
    <a class="nav-tile" href="#top" id="navDashboard">
      <span class="nav-tile-icon">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7"></rect><rect x="14" y="3" width="7" height="7"></rect><rect x="14" y="14" width="7" height="7"></rect><rect x="3" y="14" width="7" height="7"></rect></svg>
      </span>
      <span class="nav-tile-label">Dashboard</span>
      <span class="nav-tile-desc">Overview & live metrics</span>
    </a>
    <a class="nav-tile" href="#spool">
      <span class="nav-tile-icon">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="8" y1="6" x2="21" y2="6"></line><line x1="8" y1="12" x2="21" y2="12"></line><line x1="8" y1="18" x2="21" y2="18"></line><line x1="3" y1="6" x2="3.01" y2="6"></line><line x1="3" y1="12" x2="3.01" y2="12"></line><line x1="3" y1="18" x2="3.01" y2="18"></line></svg>
      </span>
      <span class="nav-tile-label">Spool Queue</span>
      <span class="nav-tile-desc">Waiting Bluetooth jobs</span>
    </a>
    <a class="nav-tile" href="#printers">
      <span class="nav-tile-icon">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 6 2 18 2 18 9"></polyline><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"></path><rect x="6" y="14" width="12" height="8"></rect></svg>
      </span>
      <span class="nav-tile-label">Printers</span>
      <span class="nav-tile-desc">Manage printer queues</span>
    </a>
    <a class="nav-tile" href="https://github.com/urielmlopez/cups-addon-mt610" target="_blank" rel="noopener noreferrer">
      <span class="nav-tile-icon">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="16" y1="13" x2="8" y2="13"></line><line x1="16" y1="17" x2="8" y2="17"></line></svg>
      </span>
      <span class="nav-tile-label">GitHub / Docs</span>
      <span class="nav-tile-desc">Setup & changelog</span>
    </a>
  </nav>
</div>

<div class="toast" id="toast" role="status" aria-live="polite"></div>

<!-- Printer Settings Modal -->
<div class="modal-backdrop" id="settingsBackdrop" role="dialog" aria-modal="true" aria-labelledby="settingsTitle">
  <div class="modal">
    <div class="modal-head">
      <h3 class="modal-title" id="settingsTitle">Printer Settings</h3>
      <button class="icon-btn" id="settingsCloseBtn" aria-label="Close settings">&times;</button>
    </div>
    <form id="settingsForm">
      <input type="hidden" id="setQueueName" />
      <div class="form-group">
        <label class="form-label" for="setDisplayName"><span>Display Name</span></label>
        <input class="form-input" id="setDisplayName" type="text" maxlength="80" placeholder="Friendly AirPrint name" />
      </div>
      <div class="form-group" id="setEnabledSizesGroup">
        <div class="form-label">
          <span>Enabled AirPrint Paper Sizes</span>
          <span id="setEnabledSizesCount" style="color:var(--text);font-weight:700;"></span>
        </div>
        <div class="paper-size-list" id="setEnabledSizesList"></div>
      </div>
      <div class="form-group">
        <label class="form-label" for="setPaperSize"><span>Default Paper / Label Size</span></label>
        <select class="form-select" id="setPaperSize"></select>
      </div>
      <div class="form-group">
        <label class="form-label" for="setDarkness">
          <span>Darkness / Density</span>
          <span id="setDarknessVal" style="color:var(--text);font-weight:700;">3</span>
        </label>
        <input class="form-range" id="setDarkness" type="range" min="1" max="5" step="1" value="3" />
      </div>
      <div class="form-group" id="setRotationGroup" style="display:none;">
        <label class="form-label" for="setRotation"><span>Label Rotation</span></label>
        <select class="form-select" id="setRotation">
          <option value="0">0&deg; (Auto)</option>
          <option value="90">90&deg; Clockwise</option>
          <option value="180">180&deg;</option>
          <option value="270">270&deg; Clockwise</option>
        </select>
      </div>
      <div class="form-group" id="setDitherModeGroup" style="display:none;">
        <label class="form-label" for="setDitherMode"><span>Print Mode</span></label>
        <select class="form-select" id="setDitherMode">
          <option value="auto">Auto</option>
          <option value="dither">Photo (Dithered)</option>
          <option value="threshold">Text / QR (Sharp)</option>
        </select>
      </div>
      <div class="form-group" id="setPreviewGroup" style="display:none;">
        <div class="form-label"><span>Last Rendered Preview</span></div>
        <div class="preview-box"><img id="setPreviewImg" alt="Last rendered label preview" /></div>
      </div>
      <div class="modal-actions">
        <button type="button" class="btn" id="settingsCancelBtn">Cancel</button>
        <button type="submit" class="btn btn-primary" id="settingsSaveBtn">Save</button>
      </div>
    </form>
  </div>
</div>

<script>
(() => {
  // Theme handling
  const rootEl = document.documentElement;
  const savedTheme = localStorage.getItem("mt610-theme");
  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  function setTheme(theme) {
    rootEl.setAttribute("data-theme", theme);
    localStorage.setItem("mt610-theme", theme);
  }
  setTheme(savedTheme || (prefersDark ? "dark" : "light"));
  document.getElementById("themeBtn").addEventListener("click", () => {
    setTheme(rootEl.getAttribute("data-theme") === "dark" ? "light" : "dark");
  });

  // Toast helper
  let toastTimer = null;
  function showToast(msg, isError = false) {
    const el = document.getElementById("toast");
    el.textContent = msg;
    el.className = "toast show" + (isError ? " error" : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 3200);
  }

  function esc(str) {
    return String(str ?? "").replace(/[&<>"']/g, c => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
  }

  function fmtBytes(n) {
    const b = Number(n) || 0;
    if (b < 1024) return `${b} B`;
    if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
    return `${(b / (1024 * 1024)).toFixed(2)} MB`;
  }

  function fmtUptime(sec) {
    const s = Math.max(0, Number(sec) || 0);
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d}d ${h}h ${m}m`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m ${s % 60}s`;
  }

  function fmtRelTime(iso) {
    if (!iso) return "just now";
    const diff = Math.max(0, Math.floor((Date.now() - Date.parse(iso)) / 1000));
    if (Number.isNaN(diff)) return iso;
    if (diff < 60) return `${diff}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
  }

  let latestPrinters = [];

  async function apiFetch(relPath, options = {}) {
    const res = await fetch(`./${relPath}`, {
      headers: { "Accept": "application/json" },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || data.message || `HTTP ${res.status}`);
    }
    return data;
  }

  function renderStatus(status) {
    const cupsOn = !!status.services?.cupsd?.online;
    const avahiOn = !!status.services?.avahi?.online;
    const spooler = status.services?.spooler || {};
    const printers = status.printers || [];
    latestPrinters = printers;

    const sharedCount = printers.filter(p => p.shared).length;
    const waiting = Number(status.waiting_count || 0);

    // Top status pill
    const pill = document.getElementById("globalPill");
    const pillText = document.getElementById("globalPillText");
    if (!cupsOn) {
      pill.className = "pill offline";
      pillText.textContent = "Offline";
    } else if (spooler.state === "printing") {
      pill.className = "pill printing";
      pillText.textContent = "Printing";
    } else if (spooler.state === "connecting") {
      pill.className = "pill waiting";
      pillText.textContent = "Connecting...";
    } else if (spooler.state === "waiting_for_printer" || waiting > 0) {
      pill.className = "pill waiting";
      pillText.textContent = "Waiting for Printer";
    } else {
      pill.className = "pill online";
      pillText.textContent = "Online";
    }

    // Metrics
    document.getElementById("mPrinters").textContent = String(printers.length);
    document.getElementById("mPrintersSub").textContent =
      printers.length ? `${sharedCount} shared via AirPrint` : "No queues configured";

    const activeJob = spooler.current_job || null;
    const activeType = activeJob?.printer_type || "";
    const activePrinter = spooler.active_printer || activeJob?.queue || (
      activeType === "niimbot_d110" ? "NIIMBOT_D110"
      : activeType === "niimbot_b1" ? "NIIMBOT_B1"
      : activeType === "mt610" ? "iDPRT_MT610"
      : "Printer"
    );
    const activeMac = spooler.active_mac || activeJob?.mac || (
      activeType === "niimbot_d110" ? spooler.niimbot_d110_mac
      : activeType === "niimbot_b1" ? spooler.niimbot_b1_mac
      : activeType === "mt610" ? spooler.bluetooth_mac
      : null
    ) || spooler.bluetooth_mac || "Bluetooth";

    const mSpool = document.getElementById("mSpool");
    mSpool.textContent = String(waiting);
    mSpool.className = "metric-val" + (waiting > 0 ? " text-amber" : "");
    document.getElementById("mSpoolSub").textContent =
      spooler.state === "printing" ? `Streaming to ${activePrinter}...`
      : spooler.state === "connecting" ? `Connecting to ${activePrinter}...`
      : waiting > 0 ? `Waiting for ${activePrinter} power-on`
      : "Idle · Zero BT traffic";

    const mAvahi = document.getElementById("mAvahi");
    mAvahi.textContent = avahiOn ? "Online" : "Offline";
    mAvahi.className = "metric-val " + (avahiOn ? "text-green" : "text-red");
    document.getElementById("mAvahiSub").textContent = avahiOn ? "Bonjour / AirPrint active" : "Daemon not running";

    const mCups = document.getElementById("mCups");
    mCups.textContent = cupsOn ? "Online" : "Offline";
    mCups.className = "metric-val " + (cupsOn ? "text-green" : "text-red");
    document.getElementById("mCupsSub").textContent = `Uptime ${fmtUptime(status.uptime_seconds)}`;

    // Printers section
    document.getElementById("printerCountBadge").textContent = String(printers.length);
    document.getElementById("topTestPrintBtn").disabled = printers.length === 0;
    document.getElementById("topClearSpoolBtn").disabled = waiting === 0;
    document.getElementById("retrySpoolBtn").disabled = waiting === 0;
    document.getElementById("clearSpoolBtn").disabled = waiting === 0;

    const lastPrintedEl = document.getElementById("lastPrintedText");
    lastPrintedEl.textContent = spooler.last_printed_at
      ? `Last printed ${fmtRelTime(spooler.last_printed_at)}`
      : "";

    const banner = document.getElementById("spoolBanner");
    if (waiting > 0 && spooler.last_error) {
      banner.style.display = "flex";
      banner.innerHTML = `<span>Waiting for ${esc(activePrinter)} (${esc(activeMac)}): ${esc(spooler.last_error)}</span><span>Retrying every 15s</span>`;
    } else {
      banner.style.display = "none";
    }

    const pContainer = document.getElementById("printerContainer");
    if (!printers.length) {
      pContainer.innerHTML = `<div class="empty" style="grid-column:1/-1;"><strong>No printers configured yet</strong>Add your Bluetooth printer MAC address in the app Configuration tab and restart AirPrint Hub.</div>`;
      return;
    }

    pContainer.innerHTML = printers.map(p => {
      const stateCls = p.state === "disabled" ? "disabled" : (p.state === "printing" ? "printing" : "idle");
      const stateLabel = p.state === "disabled" ? "Paused" : (p.state === "printing" ? "Printing" : "Idle");
      const toggleLabel = p.state === "disabled" ? "Resume" : "Pause";
      const displayTitle = p.display_name && p.display_name !== p.name ? p.display_name : p.name;
      return `
        <div class="printer-card">
          <div class="printer-top">
            <div>
              <h3 class="printer-name">${esc(displayTitle)}</h3>
              <div class="printer-uri">${esc(p.name)} · ${esc(p.uri)}</div>
            </div>
            <div class="badges">
              <span class="badge ${stateCls}">${stateLabel}</span>
              <span class="badge ${p.shared ? "shared" : "unshared"}">${p.shared ? "AirPrint" : "Local"}</span>
            </div>
          </div>
          <div class="meta-row">
            ${p.printer_model ? `<span class="chip">Model: <strong>${esc(p.printer_model)}</strong></span>` : ""}
            <span class="chip">Paper: <strong>${esc(p.default_media || "Letter")}</strong></span>
            ${p.bluetooth_mac ? `<span class="chip">BT MAC: <strong>${esc(p.bluetooth_mac)}</strong></span>` : ""}
            <span class="chip">Queue: <strong>${p.accepting ? "Accepting" : "Rejecting"}</strong></span>
          </div>
          <div class="printer-actions">
            <button class="btn btn-sm btn-primary" data-action="test" data-printer="${esc(p.name)}">Print Test Page</button>
            <button class="btn btn-sm" data-action="toggle" data-printer="${esc(p.name)}">${toggleLabel}</button>
            <button class="btn btn-sm" data-action="settings" data-printer="${esc(p.name)}" title="Printer settings">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"></circle><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09c-.66 0-1.25.4-1.51 1z"></path></svg>
              Settings
            </button>
          </div>
        </div>
      `;
    }).join("");
  }

  function renderSpool(data) {
    const jobs = data.jobs || [];
    document.getElementById("spoolCountBadge").textContent = String(jobs.length);
    const sContainer = document.getElementById("spoolContainer");
    if (!jobs.length) {
      sContainer.innerHTML = `<div class="empty"><strong>Spool is empty</strong>Bluetooth radio is idle. Print from AirPrint anytime — jobs will queue here if a printer is powered off.</div>`;
      return;
    }

    sContainer.innerHTML = `<div class="spool-list">${jobs.map(j => `
      <div class="spool-item">
        <div class="spool-info">
          <div class="spool-title">${esc(j.title)} <span class="badge shared" style="margin-left:6px;vertical-align:middle;">${esc(j.printer_label || j.queue || "iDPRT MT610")}</span></div>
          <div class="spool-meta">
            <span>Job #${esc(j.job_id)}</span>
            <span>User: ${esc(j.user)}</span>
            <span>Size: ${fmtBytes(j.size_bytes)}</span>
            <span>Queued ${fmtRelTime(j.created_at)}</span>
          </div>
        </div>
        <button class="btn btn-sm btn-danger" data-action="cancel" data-file="${esc(j.filename)}">Cancel</button>
      </div>
    `).join("")}</div>`;
  }

  async function refreshAll() {
    try {
      const [status, spool] = await Promise.all([
        apiFetch("api/status"),
        apiFetch("api/spool"),
      ]);
      renderStatus(status);
      renderSpool(spool);
    } catch (err) {
      const pill = document.getElementById("globalPill");
      pill.className = "pill offline";
      document.getElementById("globalPillText").textContent = "Disconnected";
    }
  }

  document.getElementById("refreshBtn").addEventListener("click", () => {
    refreshAll();
    showToast("Refreshed");
  });

  document.getElementById("navDashboard").addEventListener("click", () => refreshAll());

  document.getElementById("topTestPrintBtn").addEventListener("click", async () => {
    const target = latestPrinters.find(p => p.bluetooth_mac) || latestPrinters[0];
    if (!target) return;
    try {
      const res = await apiFetch(`api/printers/${encodeURIComponent(target.name)}/test`, { method: "POST" });
      showToast(res.message || `Test page sent to ${target.name}`);
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  async function handleClearSpool() {
    try {
      const res = await apiFetch("api/spool/clear", { method: "POST" });
      showToast(res.message || "Spool cleared");
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    }
  }
  document.getElementById("topClearSpoolBtn").addEventListener("click", handleClearSpool);
  document.getElementById("clearSpoolBtn").addEventListener("click", handleClearSpool);

  document.getElementById("retrySpoolBtn").addEventListener("click", async () => {
    const btn = document.getElementById("retrySpoolBtn");
    btn.disabled = true;
    try {
      const res = await apiFetch("api/spool/retry", { method: "POST" });
      showToast(res.message || "Retrying now...");
      setTimeout(refreshAll, 800);
    } catch (err) {
      showToast(err.message, true);
      btn.disabled = false;
    }
  });

  document.getElementById("resetBtBtn").addEventListener("click", async () => {
    const btn = document.getElementById("resetBtBtn");
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Resetting BT...";
    try {
      const res = await apiFetch("api/bluetooth/reset", { method: "POST" });
      showToast(res.message || "Bluetooth adapter reset");
      setTimeout(refreshAll, 1000);
    } catch (err) {
      showToast(err.message, true);
    } finally {
      btn.textContent = orig;
      btn.disabled = false;
    }
  });

  // Settings modal logic
  const settingsBackdrop = document.getElementById("settingsBackdrop");
  const setDarkness = document.getElementById("setDarkness");
  const setDarknessVal = document.getElementById("setDarknessVal");
  setDarkness.addEventListener("input", () => { setDarknessVal.textContent = setDarkness.value; });

  function closeSettings() {
    settingsBackdrop.classList.remove("open");
  }
  document.getElementById("settingsCloseBtn").addEventListener("click", closeSettings);
  document.getElementById("settingsCancelBtn").addEventListener("click", closeSettings);
  settingsBackdrop.addEventListener("click", (ev) => {
    if (ev.target === settingsBackdrop) closeSettings();
  });

  let modalAllPaperSizes = [];

  function syncDefaultPaperDropdown(preferredValue = "") {
    const paperSelect = document.getElementById("setPaperSize");
    const listEl = document.getElementById("setEnabledSizesList");
    const countEl = document.getElementById("setEnabledSizesCount");
    const checkedKeys = Array.from(listEl.querySelectorAll("input[type='checkbox']:checked")).map(cb => cb.value);
    const activeSizes = modalAllPaperSizes.filter(s => checkedKeys.includes(s.value));
    if (countEl) {
      countEl.textContent = modalAllPaperSizes.length ? `${checkedKeys.length}/${modalAllPaperSizes.length}` : "";
    }
    const current = preferredValue || paperSelect.value;
    paperSelect.innerHTML = activeSizes.length
      ? activeSizes.map(s => `<option value="${esc(s.value)}">${esc(s.label)}</option>`).join("")
      : `<option value="">No sizes enabled</option>`;
    if (current && checkedKeys.includes(current)) {
      paperSelect.value = current;
    } else if (activeSizes.length) {
      paperSelect.value = activeSizes[0].value;
    }
  }

  document.getElementById("setEnabledSizesList").addEventListener("change", (ev) => {
    const cb = ev.target;
    if (!cb || cb.type !== "checkbox") return;
    const listEl = document.getElementById("setEnabledSizesList");
    const checked = listEl.querySelectorAll("input[type='checkbox']:checked");
    if (checked.length === 0) {
      cb.checked = true;
      showToast("At least one paper size must remain enabled", true);
      return;
    }
    syncDefaultPaperDropdown();
  });

  async function openSettingsModal(printer) {
    try {
      const data = await apiFetch(`api/printers/${encodeURIComponent(printer)}/settings`);
      document.getElementById("settingsTitle").textContent = `Settings — ${data.printer_model || printer}`;
      document.getElementById("setQueueName").value = printer;
      document.getElementById("setDisplayName").value = data.settings.display_name || printer;

      const sizes = data.paper_sizes || [];
      modalAllPaperSizes = sizes.length
        ? sizes
        : [{ value: data.settings.paper_size || "Letter", label: data.settings.paper_size || "Letter" }];
      const enabledSet = new Set(
        Array.isArray(data.settings.enabled_paper_sizes) && data.settings.enabled_paper_sizes.length
          ? data.settings.enabled_paper_sizes
          : modalAllPaperSizes.map(s => s.value)
      );
      const listEl = document.getElementById("setEnabledSizesList");
      listEl.innerHTML = modalAllPaperSizes.map(s => `
        <label class="paper-size-item">
          <input type="checkbox" value="${esc(s.value)}" ${enabledSet.has(s.value) ? "checked" : ""} />
          <span>${esc(s.label)}</span>
        </label>
      `).join("");
      syncDefaultPaperDropdown(data.settings.paper_size || "");

      setDarkness.min = String(data.limits?.min_darkness ?? 1);
      setDarkness.max = String(data.limits?.max_darkness ?? 5);
      setDarkness.value = String(data.settings.darkness ?? 3);
      setDarknessVal.textContent = setDarkness.value;

      const rotGroup = document.getElementById("setRotationGroup");
      rotGroup.style.display = data.is_niimbot ? "block" : "none";
      document.getElementById("setRotation").value = String(data.settings.rotation ?? 0);

      const ditherGroup = document.getElementById("setDitherModeGroup");
      ditherGroup.style.display = data.is_niimbot ? "block" : "none";
      document.getElementById("setDitherMode").value = data.settings.dither_mode || "auto";

      const prevGroup = document.getElementById("setPreviewGroup");
      if (data.has_preview) {
        prevGroup.style.display = "block";
        document.getElementById("setPreviewImg").src = `./api/printers/${encodeURIComponent(printer)}/preview?t=${Date.now()}`;
      } else {
        prevGroup.style.display = "none";
      }

      settingsBackdrop.classList.add("open");
    } catch (err) {
      showToast(err.message, true);
    }
  }

  document.getElementById("settingsForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const printer = document.getElementById("setQueueName").value;
    const saveBtn = document.getElementById("settingsSaveBtn");
    saveBtn.disabled = true;
    const enabledPaperSizes = Array.from(
      document.querySelectorAll("#setEnabledSizesList input[type='checkbox']:checked")
    ).map(cb => cb.value);
    if (enabledPaperSizes.length === 0) {
      showToast("At least one paper size must remain enabled", true);
      return;
    }
    try {
      const res = await apiFetch(`api/printers/${encodeURIComponent(printer)}/settings`, {
        method: "POST",
        headers: { "Accept": "application/json", "Content-Type": "application/json" },
        body: JSON.stringify({
          display_name: document.getElementById("setDisplayName").value,
          paper_size: document.getElementById("setPaperSize").value,
          enabled_paper_sizes: enabledPaperSizes,
          darkness: Number(setDarkness.value),
          rotation: Number(document.getElementById("setRotation").value),
          dither_mode: document.getElementById("setDitherMode").value,
        }),
      });
      showToast(res.message || "Settings saved");
      closeSettings();
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    } finally {
      saveBtn.disabled = false;
    }
  });

  document.getElementById("printerContainer").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-action]");
    if (!btn) return;
    const action = btn.dataset.action;
    const printer = btn.dataset.printer;
    if (action === "settings") {
      await openSettingsModal(printer);
      return;
    }
    btn.disabled = true;
    try {
      if (action === "test") {
        const res = await apiFetch(`api/printers/${encodeURIComponent(printer)}/test`, { method: "POST" });
        showToast(res.message || `Test page sent to ${printer}`);
      } else if (action === "toggle") {
        const res = await apiFetch(`api/printers/${encodeURIComponent(printer)}/toggle`, { method: "POST" });
        showToast(res.message || `Updated ${printer}`);
      }
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("spoolContainer").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-action='cancel']");
    if (!btn) return;
    const file = btn.dataset.file;
    btn.disabled = true;
    try {
      const res = await apiFetch(`api/spool/${encodeURIComponent(file)}/cancel`, { method: "POST" });
      showToast(res.message || `Cancelled ${file}`);
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  refreshAll();
  setInterval(refreshAll, 5000);
})();
</script>
</body>
</html>
"""


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Keep container logs clean; only log errors explicitly.
        pass

    def _send_bytes(self, body: bytes, content_type: str, status: int = HTTPStatus.OK) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: dict, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 0:
            return self.rfile.read(min(length, 65536))
        return b""

    def _normalized_path(self) -> str:
        path = urlparse(self.path).path or "/"
        # Support direct calls and any prefix forwarding
        return path

    def do_GET(self) -> None:
        path = self._normalized_path()
        if path in ("/", "/index.html"):
            self._send_bytes(INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/status":
            self._send_json(build_status())
            return
        if path == "/api/spool":
            self._send_json({"jobs": list_spool_jobs()})
            return
        m_settings = re.match(r"^/api/printers/([^/]+)/settings$", path)
        if m_settings:
            ok, payload, status = get_printer_settings_payload(m_settings.group(1))
            self._send_json(payload, status)
            return
        m_preview = re.match(r"^/api/printers/([^/]+)/preview$", path)
        if m_preview:
            png, status = read_printer_preview(m_preview.group(1))
            if png is None:
                self._send_json({"error": "No preview available"}, status)
            else:
                self._send_bytes(png, "image/png", status)
            return
        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        raw_body = self._read_body()
        path = self._normalized_path()

        m_settings = re.match(r"^/api/printers/([^/]+)/settings$", path)
        if m_settings:
            try:
                body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                if not isinstance(body, dict):
                    raise ValueError("JSON object required")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json({"error": f"Invalid JSON body: {exc}"}, HTTPStatus.BAD_REQUEST)
                return
            ok, payload, status = update_printer_settings(m_settings.group(1), body)
            self._send_json(payload, status)
            return

        if path == "/api/bluetooth/reset":
            ok, msg, status = reset_bluetooth_and_retry()
            self._send_json({"ok": ok, "message": msg} if ok else {"error": msg}, status)
            return

        if path == "/api/spool/retry":
            ok, msg, status = trigger_spooler_retry()
            self._send_json({"ok": ok, "message": msg} if ok else {"error": msg}, status)
            return

        if path == "/api/spool/clear":
            ok, cleared, msg = clear_spool_jobs()
            status = HTTPStatus.OK if ok else HTTPStatus.INTERNAL_SERVER_ERROR
            self._send_json({"ok": ok, "cleared": cleared, "message": msg}, status)
            return

        m_cancel = re.match(r"^/api/spool/(.+)/cancel$", path)
        if m_cancel:
            ok, msg, status = cancel_spool_job(m_cancel.group(1))
            self._send_json({"ok": ok, "message": msg} if ok else {"error": msg}, status)
            return

        m_test = re.match(r"^/api/printers/([^/]+)/test$", path)
        if m_test:
            ok, msg, status = print_test_page(m_test.group(1))
            self._send_json({"ok": ok, "message": msg} if ok else {"error": msg}, status)
            return

        m_toggle = re.match(r"^/api/printers/([^/]+)/toggle$", path)
        if m_toggle:
            ok, payload, status = toggle_printer(m_toggle.group(1))
            self._send_json(payload, status)
            return

        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)


def main() -> int:
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), DashboardHandler)

    def _shutdown(signum, _frame):
        log(f"Received signal {signum}; shutting down dashboard.")
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    log(f"Serving AirPrint Hub Ingress dashboard on http://{LISTEN_HOST}:{LISTEN_PORT}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    if "--apply-settings" in sys.argv[1:]:
        sys.exit(apply_all_saved_settings())
    sys.exit(main())
