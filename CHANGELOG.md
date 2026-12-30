# Changelog

## [1.7.8] — 2026-12-29

- Add per-printer **Enabled AirPrint Paper Sizes** filtering
  (`cups-dashboard.py`, `cups.sh`):
  - Keep master PPD templates untouched in `/usr/share/cups/model/` and store
    `enabled_paper_sizes` per printer in `/config/printer_settings.json`.
  - Add an **Enabled AirPrint Paper Sizes** checkbox list in each printer's
    **Settings** modal (always enforcing at least one checked size) and keep
    the **Default Paper / Label Size** dropdown synced to only checked sizes.
  - On save (`POST api/printers/<name>/settings`), generate
    `/tmp/<queue>_filtered.ppd` stripping `*PageSize`, `*PageRegion`,
    `*ImageableArea`, `*PaperDimension`, and localized size entries for
    unchecked sizes, update all four `*Default*` directives to the chosen
    default, and apply via
    `lpadmin -p <queue> -P /tmp/<queue>_filtered.ppd -o PageSize=<default> -o media-default=<default>`.
  - Add `cups-dashboard.py --apply-settings` and invoke it on startup in
    `cups.sh` so filtered PPDs stay active across container restarts and
    add-on updates.
- Trim **NIIMBOT D110** printable feed lengths to stop labels crossing the gap
  sensor (`niimbot_client.py`, `niimbotbt`, `cups-dashboard.py`):
  - `Label12x40` → `96×296 px` (from `320 px`), `Label12x30` → `96×220 px`
    (from `240 px`), `Label15x30` → `96×220 px`, `Label12x22` → `96×160 px`
    (from `176 px`), `Label40x12` → `96×296 px`, and `Label30x12` → `96×220 px`.
  - Give the D110 **Print Test Page** graphic a 4 px white margin on all sides
    with auto-fitted text inside the trimmed canvas.

## [1.7.7] — 2026-12-29

- Switch **NIIMBOT D110** back to direct **Classic Bluetooth RFCOMM**
  (`mt610-spooler.py`, `niimbot_client.py`):
  - Remove the `bleak`/BLE GATT subprocess worker path for **NIIMBOT D110**
    that deadlocked on Home Assistant OS.
  - Connect directly over `socket.AF_BLUETOOTH` / `BTPROTO_RFCOMM` (defaulting
    to channel `1` if `sdptool` returns empty, matching **NIIMBOT B1**) with a
    `5.0s` socket I/O timeout.
- Auto-detect Classic D110 vs. newer **D110-M (B1-style)** framing over RFCOMM
  (`niimbot_client.py`):
  - Enforce exact `96 px` width (`12` bytes/row) and density `1–3` for D110.
  - Skip blocking ACK waits on `set_label_density` (`0x21`) and
    `set_label_type` (`0x23`) while recording drained RX hex ACKs.
  - Probe 1-byte `start_print` (`0x01`): on a `0x02` ACK, use Classic D110
    framing (`allow_print_clear` `0x20`, `start_page_print` `0x03`, 4-byte
    `set_dimension(height, 96)`, `0x85` rows, `end_page_print`, `get_print_status`,
    `end_print`); if no `0x02` ACK arrives within `1.5s`, switch automatically
    to **B1/D110-M framing** (7-byte `start_print`, `start_page_print`, 6-byte
    `set_dimension(height, 96, 1)`, `0x85` rows, `end_page_print`,
    `get_print_status`, `end_print`).
  - Log `transport=RFCOMM`, active framing mode, and `rx=...` hex ACKs cleanly
    for every B1 and D110 job.

## [1.7.6] — 2026-12-29

- Add **Floyd-Steinberg dithering** for photos on **NIIMBOT B1 & D110**
  (`niimbot_client.py`, `niimbotbt`, `cups-dashboard.py`):
  - Add per-printer `dither_mode` setting (`"auto"`, `"dither"`, `"threshold"`,
    default `"auto"`).
  - `"dither"` applies subtle `ImageOps.autocontrast(gray, cutoff=2)` and
    converts to 1-bit using Floyd-Steinberg dithering
    (`Image.Dither.FLOYDSTEINBERG`).
  - `"threshold"` preserves crisp `L < 180` thresholding for text, barcodes,
    and QR codes.
  - `"auto"` detects midtones (more than 5% of fitted grayscale pixels between
    `30` and `225`) and selects dithering for photos or hard threshold for
    graphics/text.
  - Add a **Print Mode** dropdown (`Auto`, `Photo (Dithered)`,
    `Text / QR (Sharp)`) to the **AirPrint Hub** Settings modal and persist it
    in `/config/printer_settings.json`.
- Skip `BleakScanner.discover()` for **NIIMBOT D110** (`niimbot_client.py`):
  - Attempt a direct `BleakClient(mac, timeout=10.0)` connection immediately
    over host BlueZ D-Bus instead of burning the worker timeout on doomed scans.
  - Log `milestone=connected` and list all discovered GATT service and
    characteristic UUIDs/properties; enable notifications on
    `bef8d6c9-9c21-4c9e-b632-bd58c1009f9f` (or the first writable/notifiable
    characteristic under `e7810a71-73ae-499d-8c15-faa9aef0c3f2`) and stream
    D110 packets.
  - Only fall back to a single short
    `BleakScanner.find_device_by_address(mac, timeout=5.0)` when direct connect
    reports the device was not found, logging the exact exception on failure.
- Force host BlueZ D-Bus for all `bluetoothctl` calls (`mt610-spooler.py`,
  `cups-dashboard.py`):
  - Unconditionally pass
    `DBUS_SYSTEM_BUS_ADDRESS=unix:path=/run/dbus/system_bus_socket` in
    `reset_bluetooth_adapter()`, `check_bluez_pairing()`,
    `reset_bluetooth_and_retry()`, and the BLE worker environment so
    `bluetoothctl power off/on` never times out on the private container D-Bus.

## [1.7.5] — 2026-12-29

- Make spooler non-blocking across printers with **round-robin** scheduling
  (`mt610-spooler.py`):
  - Group waiting jobs in `/data/spool/` by target printer queue
    (e.g., `iDPRT_Letter`, `NIIMBOT_B1`, `NIIMBOT_D110`) with independent
    per-printer `next_retry_at` and `consecutive_failures` backoff state.
  - Rotate across ready printers in round-robin order so when one printer
    fails or times out, it backs off for 15s and waiting jobs for other
    printers run **immediately** on the very same loop pass.
  - Update `SIGTERM`/`SIGINT` handlers and interruptible subprocess/socket/sleep
    helpers to terminate cleanly within 2 seconds instead of hitting Docker
    `exit code 137`.
- Isolate & fix the hung **NIIMBOT D110** BLE scan (`mt610-spooler.py`,
  `niimbot_client.py`, `cups.sh`):
  - Run `bleak` BLE scan + GATT print inside an isolated subprocess
    (`mt610-spooler.py --ble-worker <job_json>`) with a hard `25s` kill
    timeout so a BlueZ D-Bus stall never freezes the main spooler.
  - Explicitly pass the **host** BlueZ `DBUS_SYSTEM_BUS_ADDRESS`
    (`/run/dbus/system_bus_socket`) when launching `mt610-spooler.py` from
    `cups.sh` and inside the BLE worker (avoiding the private Avahi/CUPS bus).
  - Wrap `BleakScanner.discover()` with `asyncio.wait_for(..., timeout=10.0)`
    and fall back from LE-filtered discovery (`SetDiscoveryFilter`) to
    unfiltered discovery and direct `find_device_by_address` /
    `find_device_by_filter` / `find_device_by_name` / passive
    `bluetoothctl devices` lookups when `SetDiscoveryFilter` stalls or raises
    `InProgress`.
  - Log flushed BLE milestones (`scan_start`, `device_found`, `connected`,
    `services_discovered`, `rows_sent`, `done`) for full visibility in Home
    Assistant logs.

## [1.7.4] — 2026-12-29

- Force `Label50x30` as the AirPrint default for **NIIMBOT B1**:
  - Verified `NIIMBOT_B1.ppd` lists `Label50x30` first across `*PageSize`,
    `*PageRegion`, `*ImageableArea`, and `*PaperDimension` with all four
    `*Default*` directives set to `Label50x30`.
  - Pass both `-o PageSize=<size>` and `-o media-default=<size>` to `lpadmin`
    during queue auto-provisioning and persisted settings re-application in
    `cups.sh`, and in `POST api/printers/<name>/settings` in
    `cups-dashboard.py`.
  - Prefer `media-default` when reading queue default media in
    `cups-dashboard.py`.
- Fix **NIIMBOT D110** dual-mode `[org.bluez.Error.BREDR.ProfileUnavailable]`
  error in BLE GATT fallback:
  - Use **BLE GATT first** for `niimbot_d110` in `mt610-spooler.py`, skipping
    Classic RFCOMM probing/connection unless BLE fails.
  - Clear any stale BR/EDR BlueZ cache entry with `bluetoothctl remove <mac>`
    (ignoring errors if not cached) before scanning in `NiimbotBLEClient`.
  - Scan strictly with LE-only BlueZ discovery filter
    (`BleakScanner.discover(timeout=8.0, bluez={"filters": {"Transport": "le"}})`)
    so BlueZ registers the printer as BLE rather than BR/EDR.
  - Connect via `BleakClient(discovered_device, timeout=12.0)`, log all
    discovered GATT services/characteristics and properties if
    `bef8d6c9-9c21-4c9e-b632-bd58c1009f9f` under
    `e7810a71-73ae-499d-8c15-faa9aef0c3f2` is missing, stream packets in
    20-byte (or `mtu_size - 3`) chunks with notifications enabled, and log raw
    hex ACKs received.
- Fix hardcoded `"Waiting for MT610"` status labels:
  - Emit `active_printer` and `active_mac` in `/run/mt610-spooler-status.json`
    from `mt610-spooler.py`.
  - Render the actual printer queue name and MAC (e.g.,
    `Waiting for NIIMBOT_D110 (06:15:EA:F7:A8:C1): ...`) in the
    **AirPrint Hub** spool banner and status subtext.

## [1.7.3] — 2026-12-29

- Fix **NIIMBOT B1** label canvas overflow (`384x401` → exact `384x240` for `Label50x30`):
  - Add exact 203 dpi label canvas mapping (`PAPER_SIZE_PX`) and `resolve_canvas_size()`
    in `niimbot_client.py` (`Label50x30` → `384×240`, `Label40x30` → `320×240`,
    `Label50x50` → `384×400`, `Label50x80` → `384×640`, `Label40x20` → `320×160`,
    `Label30x20` → `240×160`, `Label12x40` → `96×320`, `Label12x30` → `96×240`).
  - Scale with `ImageOps.contain()` and center onto a solid white canvas of the
    exact `(width_px, height_px)` after applying saved rotation; preserve pre-sized
    1-bit PNGs in `print_image()` without re-padding.
  - Resolve active paper size in `niimbotbt` from CUPS job options →
    `/config/printer_settings.json` → PPD `*DefaultPageSize:` → model default,
    and log `paper_size` alongside rendered dimensions.
  - Generate a compact single-label PNG test graphic (border, printer name, paper
    size, `"AirPrint Hub Test"`) for **NIIMBOT B1** and **D110** when clicking
    **Print Test Page** in **AirPrint Hub**.
- Faster **NIIMBOT B1** setup & **D110** RFCOMM probe + BLE GATT fallback:
  - Skip the `3.0s` blocking ACK wait on B1 `set_label_density` (`0x21`) and
    `set_label_type` (`0x23`) commands to eliminate false timeout warnings.
  - Probe **NIIMBOT D110** over RFCOMM with heartbeat (`0xDC`) / `get_info` (`0x40`)
    and log any raw hex bytes received before starting a job.
  - Install `python3-bleak` in `cups/Dockerfile` and add `NiimbotBLEClient` using
    host BlueZ D-Bus (`/run/dbus/system_bus_socket`) as an automatic BLE GATT
    fallback (service `e7810a71-73ae-499d-8c15-faa9aef0c3f2`, characteristic
    `bef8d6c9-9c21-4c9e-b632-bd58c1009f9f`) whenever D110 RFCOMM fails to connect
    or returns 0 ACKs.
  - Log clearly whether each D110 job used `RFCOMM` or `BLE GATT` along with any
    received response hex bytes.

## [1.7.2] — 2026-12-29

- Fix blank label prints on **NIIMBOT B1** and **D110**:
  - Update `niimbot_client.py` to use **7-byte** `START_PRINT` (`0x01`) and
    **6-byte** `SET_DIMENSION` (`0x13`, `>HHH` with copies) on B1 firmware vs.
    1-byte/4-byte + `SET_QUANTITY` on D110.
  - Invert bitmap polarity via `ImageOps.invert(...).convert("1")` so black
    pixels are `1`-bits, compute real 3-part row black-pixel popcounts in
    `0x85` packets, emit `0x84` for blank rows, and drain printer RX ACKs.
  - Update `niimbotbt` to composite transparency onto solid `#FFFFFF`, apply
    saved queue `rotation`, threshold at `L < 180`, log `black_pixel_pct` and
    dimensions, and save `/run/last_preview_<queue>.png`.
- Fix **NIIMBOT D110** hanging mid-stream:
  - Enforce strict `5.0s` RFCOMM read/write socket timeouts (`NIIMBOT_IO_TIMEOUT_S`)
    immediately after `sock.connect()` and across every NIIMBOT command/ACK
    so missing ACKs can never block the spooler thread.
  - Cleanly separate D110 framing (`set_label_type`, `set_label_density` 1–3,
    1-byte `start_print`, `allow_print_clear` `0x20`, `start_page_print`,
    4-byte `set_dimension`, `set_quantity`, rows, `end_page_print`,
    `end_print`) from B1 framing (7-byte `start_print`, 6-byte `set_dimension`,
    density 1–5).
  - Log exact NIIMBOT protocol step names (`start_print`, `set_dimension`,
    `rows_sent`, `end_print`) and row progress on any timeout or error.
- Add per-printer **Settings** modal and preview API in **AirPrint Hub**:
  - Persist `display_name`, `paper_size`, `darkness` (`1–5` B1/MT610, `1–3`
    D110), and `rotation` (`0`/`90`/`180`/`270`) in
    `/config/printer_settings.json` (re-applied on startup in `cups.sh` and
    read live by `mt610-spooler.py` before each NIIMBOT print).
  - Add `GET/POST api/printers/<name>/settings` and
    `GET api/printers/<name>/preview` endpoints.
  - Add a **Settings** (gear icon) button on every printer card opening a
    dark/light theme modal with live preview.

## [1.7.1] — 2026-12-29

- Rebrand add-on to **AirPrint Hub** (keeping `slug: cups_mt610` intact for
  seamless in-place upgrades preserving `/config` and `/data/spool`):
  - Update `name`, `panel_title`, and `description` in `cups/config.yaml` and
    remove `webui` so **Open Web UI** opens the Ingress dashboard directly.
  - Disable the legacy raw CUPS HTML admin UI (`WebInterface No` in `cups.sh`)
    while keeping IPP/AirPrint running on port `631`.
  - Clean up `cups-dashboard.py`: update `<title>`/`<h1>` to **AirPrint Hub**,
    remove the **Open Raw CUPS :631** button and **Raw CUPS Admin** quick
    navigation tile (4-column grid), and rename **CUPS Server** to
    **Print Engine**.
  - Rewrite `cups/DOCS.md` and `cups/README.md` for **AirPrint Hub**'s
    zero-touch multi-printer workflow (`iDPRT MT610`, `NIIMBOT B1`,
    `NIIMBOT D110`) with no manual `:631` setup references.

## [1.7.0] — 2026-12-29

- Add wireless Bluetooth label printing support for **NIIMBOT B1** (20–50 mm /
  384 px) and **NIIMBOT D110** (12 mm / 96 px) alongside the **iDPRT MT610**:
  - Add optional `niimbot_b1_mac` and `niimbot_d110_mac` config options in
    `cups/config.yaml`.
  - Install `python3-pil` (Pillow) and `poppler-utils` (`pdftoppm`) in
    `cups/Dockerfile`.
  - Vendor lightweight RFCOMM protocol client
    `/usr/local/lib/niimbot/niimbot_client.py` supporting B1 and D110 framing,
    XOR checksums, monochrome bitmap conversion, and `0x85` row encoding.
  - Add decoupled CUPS backend `/usr/lib/cups/backend/niimbotbt` supporting
    `niimbotbt://b1/<MAC>` and `niimbotbt://d110/<MAC>`, rendering jobs to
    203 dpi 1-bit PNG + `.json` sidecar in `/data/spool/<queue_name>/` with
    60-second SHA-256 deduplication and immediate `exit 0`.
  - Add 203 dpi label PPDs (`NIIMBOT_B1.ppd`, `NIIMBOT_D110.ppd`) and
    auto-provision/enable shared AirPrint queues in `cups.sh` when configured.
  - Extend `01-bluetooth.sh` to trust all configured Bluetooth MACs without
    scanning.
- Upgrade `mt610-spooler.py` into a multi-printer spooler watching both
  `/data/spool/*.bin` (MT610) and `/data/spool/<queue>/*.png` (NIIMBOT B1/D110),
  preserving all `1.6.4` reliability rules (4096-byte unthrottled MT610 writes,
  per-MAC retry backoff, shared `hci0` auto-heal with 120s cooldown, zero idle
  traffic, and immediate payload + sidecar deletion after `bytes_sent > 0`).
- Update the Ingress dashboard (`cups-dashboard.py`) to show model badges on
  all configured printer cards (`iDPRT MT610`, `NIIMBOT B1`, `NIIMBOT D110`),
  show the target printer on every waiting spool job, and support cancelling
  queued jobs across both MT610 and NIIMBOT spool folders.

## [1.6.4] — 2026-12-29

- Revert RFCOMM send throttling in `mt610-spooler.py` back to `4096`-byte
  chunks with `0ms` artificial pacing delay so jobs stream and start printing
  immediately.
- Auto-heal wedged Raspberry Pi 4 `hci0` Bluetooth adapter in
  `mt610-spooler.py` (only when jobs are waiting in `/data/spool/`):
  - Add `reset_bluetooth_adapter()` (`bluetoothctl power off`, sleep 2s,
    `bluetoothctl power on`, sleep 2s, with `hciconfig hci0 reset` fallback)
    using the host D-Bus socket `/run/dbus/system_bus_socket`.
  - Trigger immediately on `errno.EALREADY` (`114`) from `sdptool` or
    `connect()`, or after `4` consecutive failed connection attempts, guarded
    by a `120`-second cooldown.
- Add one-click **Reset BT** button next to **Retry Now** in the Spool Queue
  card backed by `POST api/bluetooth/reset`, which power-cycles the adapter and
  wakes `mt610-spooler.py` via `SIGUSR1`.

## [1.6.3] — 2026-12-29

- Fix Bluetooth `Connection reset by peer` (`ECONNRESET`) on large photo jobs
  (`mt610-spooler.py`):
  - Reduce RFCOMM chunk size from `4096` to `1024` bytes with a `15ms` pacing
    delay between chunks so 200+ KB photos do not overflow the MT610 buffer.
  - Cache the SDP-discovered RFCOMM channel and add a `0.5s` settle delay after
    `sdptool` exits (plus one direct retry on `ECONNRESET`) to avoid L2CAP ACL
    teardown collisions.
  - Log the exact failure phase (`connect(ch=N, errno=...)` vs.
    `send(ch=N, bytes_sent=X/Y, errno=...)`) and run a host BlueZ pairing/trust
    check on `ECONNRESET` (auto-trusting if known, or logging a clear hint).
- Stop dashboard flickering & add **Retry Now** (`mt610-spooler.py` &
  `cups-dashboard.py`):
  - Report `state="connecting"` during the handshake and only transition to
    `"printing"` after `sock.connect()` succeeds.
  - Add `/run/mt610-spooler.pid` + `SIGUSR1` instant wake handler, exposed as
    `POST api/spool/retry` and a **Retry Now** button next to **Clear All**.
- Add matching blue rounded-square printer icons (`cups/icon.png` 256×256 and
  `cups/logo.png` 512×512) matching the `MT610 Print Server` dashboard header.

## [1.6.2] — 2026-12-29

- Fix Bluetooth spooler connection timeouts (`mt610-spooler.py`):
  - Restore the `1.5.2` `sdptool search --bdaddr <MAC> SP` SDP SPP channel
    discovery (8s timeout, falling back to channel `1`) right before RFCOMM
    connect, and increase the RFCOMM connect timeout from `6s` to `12s` for
    Classic Bluetooth paging alongside HAOS BLE scanning.
  - Throttle offline log lines to once when entering the waiting state and at
    most once every 5 minutes (or when the queued job count changes), avoiding
    log spam when errors alternate between `Host is down` and `timed out`.
- Fix iOS AirPrint hanging at ~95% and retrying (`cups.sh` & `mt610bt`):
  - Set `PreserveJobHistory Yes` and `PreserveJobFiles No` so completed job
    metadata remains available when iOS polls `Get-Job-Attributes` right after
    `mt610bt` exits `0`.
  - Set `Order allow,deny` + `Allow all` (no auth) on `<Location />`,
    `<Location /printers>`, `<Location /jobs>`, and the `<Policy default>`
    job/status `<Limit>` blocks so IPv6 AirPrint clients are never rejected.
  - Set `LogLevel info` in `cupsd.conf` so Home Assistant logs show IPP
    requests and status codes clearly.
  - Ensure `mt610bt` always drains `stdin` to EOF and exits `0` without
    emitting `ERROR:` or `STATE: +offline-report`.
- Rewrite `cups/DOCS.md` and `cups/README.md` in a polished Music Assistant–style
  layout for the Home Assistant add-on Info and Documentation tabs.

## [1.6.1] — 2026-12-29

- Fix iOS AirPrint `ipps://` retries and duplicate queued jobs:
  - Change `DefaultEncryption Never` to `DefaultEncryption IfRequested` in
    `cups.sh` so `ipps://` TLS connections from iOS work cleanly while plain
    `http://homeassistant.local:631/admin` remains available.
  - Set `AuthType None` and `Order deny,allow` explicitly in `<Policy default>`
    for AirPrint/IPP job and status operations (`Create-Job`, `Print-Job`,
    `Print-URI`, `Validate-Job`, `Get-Job-Attributes`, `Get-Jobs`,
    `Get-Printer-Attributes`, `Send-Document`, `Send-URI`, `Cancel-Job`, etc.).
- Add 60-second SHA-256 deduplication in `mt610bt` (storing `sha256` in each
  `.json` sidecar and checking both waiting `.bin` files and recently printed
  hashes recorded by `mt610-spooler.py` in `/run/mt610-recent-jobs.json`),
  draining `stdin` to EOF and exiting `0` without `ERROR:` or
  `STATE: +offline-report`.
- Quiet repeated offline log spam in `mt610-spooler.py`: only log `Printer
  offline ...` when entering the offline state or when the queued count / error
  reason changes, while continuing to update `/run/mt610-spooler-status.json`.

## [1.6.0] — 2026-12-29

- Add a modern Home Assistant Ingress dashboard (`MT610 Print Server`, port
  `8099`, `mdi:printer` sidebar panel) inspired by Home-Assistant-Matter-Hub:
  - Implemented `/usr/local/bin/cups-dashboard.py` (Python 3 stdlib
    `ThreadingHTTPServer`) with Ingress-safe relative `./api/...` endpoints
    (`GET api/status`, `GET api/spool`, `POST api/spool/<filename>/cancel`,
    `POST api/spool/clear`, `POST api/printers/<name>/test`,
    `POST api/printers/<name>/toggle`).
  - Serves a responsive single-file dark/light UI with live status pill, 4
    metric cards (Printers, Waiting in Spool, AirPrint/Avahi, CUPS Server),
    printer action cards, live spool queue with one-click cancel/clear, and a
    bottom quick-navigation grid.
- Add minimal UI metadata hooks to the `1.5.9` decoupled Bluetooth spooler
  (without changing core printing logic):
  - `mt610bt` writes a matching JSON sidecar (`/data/spool/<unix_ms>_job<id>.json`)
    containing `job_id`, `user`, `title`, `size_bytes`, and `created_at`.
  - `mt610-spooler.py` atomically writes live state to
    `/run/mt610-spooler-status.json` and deletes the `.json` sidecar alongside
    the `.bin` file on completion.
- Document the sidebar Ingress dashboard in `cups/DOCS.md`.

## [1.5.9] — 2026-12-29

- Switch Bluetooth printing to a decoupled spooler architecture so AirPrint
  completes immediately, CUPS never pauses/retries, and jobs wait cleanly for
  the MT610 with zero idle Bluetooth traffic:
  - Convert `/usr/lib/cups/backend/mt610bt` into a pure spool-writer: reads
    filtered raster data once (never loops over `copies`), writes atomically to
    `/data/spool/<unix_ms>_job<job_id>.bin` via `.tmp` + `os.rename()`, logs a
    `WARNING:` with `job_id` and `bytes_spooled`, and exits `0` with no
    Bluetooth sockets.
  - Add `/usr/local/bin/mt610-spooler.py` background worker (launched from
    `cups.sh` when `bluetooth_mac` is configured): idles every 2s with zero
    Bluetooth calls when empty; delivers `.bin` files FIFO over RFCOMM channel 1
    (6s connect timeout, 15s offline retry logging once per cycle, 0.5s flush,
    clean socket close); deletes the `.bin` file immediately once
    `bytes_sent > 0` to prevent duplicate printing; pauses 2s between jobs.
- Update `cups/DOCS.md` to document the decoupled spooler workflow.

## [1.5.8] — 2026-12-29

- Eliminate duplicate Bluetooth prints and retry loops in
  `/usr/lib/cups/backend/mt610bt`:
  - Track transmitted bytes incrementally (`bytes_sent`) and never return a
    CUPS retry exit code (`7`) once `bytes_sent > 0`; post-send
    `ConnectionResetError`/`BrokenPipeError` or `shutdown()`/`close()` warnings
    log a `WARNING:` and exit `0` so the job is never reprinted.
  - Fail fast when the printer is powered off: attempt at most 2 RFCOMM
    connections (6s timeout, 2s pause), log an `ERROR:` with MAC, channel, and
    exception/errno (visible under `LogLevel warn`), and exit `1`
    (`CUPS_BACKEND_FAILED`).
  - Wait `0.5s` for buffer flush and always close the RFCOMM socket cleanly in
    `finally:`; remove leftover `/run/mt610bt.lock` lockfile handling.
- Prevent queues from ever getting stuck in `Paused`:
  - Set `ErrorPolicy abort-job` in the managed `cupsd.conf` block and apply
    `lpadmin -p <queue> -o printer-error-policy=abort-job` to all `mt610bt://`
    queues on startup alongside `cupsaccept`, `cupsenable`, and
    `printer-is-shared=true`.

## [1.5.7] — 2026-12-29

- Remove the auto-pausing background Bluetooth presence monitor
  (`mt610-bt-monitor.py`) so `mt610bt://` queues are no longer stuck in `Paused`
  when `sdptool`/RFCOMM probes time out.
- Add a one-shot startup step in `cups.sh` that waits for `cupsd` and
  automatically runs `cupsaccept`, `cupsenable`, and
  `lpadmin -p <queue> -o printer-is-shared=true` on any existing `mt610bt://`
  queues so they start Idle, Accepting Jobs, and Shared.
- Keep `JobRetryLimit 1` in `cupsd.conf` to prevent endless retries when the
  printer is powered off.
- Update `iDPRT_MT610.ppd` standard page sizes (`Letter`, `Legal`, `A4`, `A5`)
  to exact PWG point dimensions (`612x792`, `612x1008`, `595x842`, `420x595`)
  while preserving the thermal printhead printable widths (`594`, `594`, `577`,
  `402` pt) via 9pt left/right margins in `*ImageableArea`, so iOS AirPrint
  maps them to **Letter**, **Legal**, **A4**, and **A5** instead of `mm`.

## [1.5.6] — 2026-12-29

- Tune Bluetooth presence monitor (`mt610-bt-monitor.py`) for Raspberry Pi 4:
  increase RFCOMM connect timeout from `3s` to `8s` and polling interval from
  `15s` to `20s`.
- Discover and cache the MT610's actual SPP RFCOMM channel via
  `sdptool search --bdaddr <MAC> SP` (6s timeout, falling back to channel `1`),
  log the probed channel, and log offline probe errors whenever the reason
  changes or every 5 minutes.
- Clean up stale `/etc/avahi/services/AirPrint-*.service` files and reset
  `/run/avahi-daemon/{pid,socket}` before starting `avahi-daemon` so deleted
  queues disappear from AirPrint discovery.
- Refresh cached `iDPRT MT610` PPDs in `/config/ppd/*.ppd` from
  `/usr/share/cups/model/iDPRT_MT610.ppd` on startup so existing queues (such
  as `iDPRT_Letter`) immediately show US Imperial paper sizes and US Legal.

## [1.5.5] — 2026-12-29

- Fix Bluetooth presence detection in `mt610-bt-monitor.py`: replace
  BlueZ/L2CAP/`sdptool` probing with a direct Python `socket.AF_BLUETOOTH`
  (`BTPROTO_RFCOMM`) connect check to channel `1` (3s timeout, closed
  immediately on success) and log the exact failure reason on the first failed
  probe.
- Fix AirPrint `client-error-not-authorized` on `Create-Job`: add explicit
  `AuthType None` to `<Limit Create-Job Print-Job Print-URI Validate-Job>` in
  `<Policy default>` while keeping `DefaultAuthType Basic` and
  `DefaultEncryption Never` for CUPS web admin actions.

## [1.5.4] — 2026-12-29

- Reject new jobs while the Bluetooth printer is offline: `mt610-bt-monitor.py`
  now runs `cupsreject -r "Printer is powered off / disconnected" <queue>`
  alongside `cupsdisable` and `printer-is-shared=false` so clients with cached
  AirPrint entries cannot submit jobs to a powered-off printer.
- Order online recovery as `cupsaccept` → `cupsenable` →
  `printer-is-shared=true` so any waiting jobs resume immediately (polling is
  gated strictly on `/run/mt610bt.lock` PID liveness, never `lpstat -o`).
- Fix CUPS web UI `Unauthorized` / `Basic authentication is not enabled.` on
  admin actions (e.g. Resume Printer) by setting `DefaultAuthType Basic` in the
  managed `cupsd.conf` block alongside `DefaultEncryption Never`.

## [1.5.3] — 2026-12-29

- Add lightweight Bluetooth presence monitor (`/usr/local/bin/mt610-bt-monitor.py`)
  that polls the configured `bluetooth_mac` every 15s (using BlueZ connection
  state + unprivileged L2CAP SDP probe with `sdptool` fallback, skipping while
  `/run/mt610bt.lock` is held) and automatically hides `mt610bt://` queues from
  AirPrint (`printer-is-shared=false` + `cupsdisable`) after 2 consecutive
  failed probes, restoring them immediately when the printer powers back on.
- Stop endless job retries: change `JobRetryLimit 0` to `JobRetryLimit 1` in
  `cups.sh` (and migrate existing persisted `/config/cupsd.conf` files).
- Write `/run/mt610bt.lock` in `/usr/lib/cups/backend/mt610bt` while
  connecting/streaming so the presence monitor pauses during active prints, and
  remove the retry backoff sleep so offline jobs exit promptly.
- Document auto-hide AirPrint offline behavior in `cups/DOCS.md`.

## [1.5.2] — 2026-12-29

- Fix `avahi-daemon` startup on the private container D-Bus for AirPrint:
  ensure `/etc/dbus-1/cups-system.conf` includes `system.d` policy directories,
  set `/run/cups-dbus` permissions to `755`, export `DBUS_SYSTEM_BUS_ADDRESS`
  before starting `avahi-daemon --daemonize --no-rlimits` and `cupsd`, and stop
  hiding `avahi-daemon` stderr on failure.
- Add live CUPS `STATE:` and `INFO:` status updates to
  `/usr/lib/cups/backend/mt610bt` (`+connecting-to-device`, `+offline-report`,
  and clearing both on connect/completion).
- Add `webui: "http://[HOST]:631"` in `cups/config.yaml` to show the **Open Web
  UI** button on the Home Assistant add-on Info tab.
- Copy `CHANGELOG.md` to `cups/CHANGELOG.md` so Home Assistant Supervisor shows
  release notes in the add-on update dialog.

## [1.5.1] — 2026-12-29

- Fix `Bad device-uri` error when adding the Bluetooth printer in CUPS:
  output colon-free MAC hostnames (e.g. `mt610bt://AABBCCDDEEFF`) during
  discovery in `/usr/lib/cups/backend/mt610bt` so `httpSeparateURI()` accepts
  them, while keeping the colon-formatted MAC in the description.
- Accept colon-free, hyphenated, and colon-separated MACs in
  `parse_device_uri()`, normalizing back to `XX:XX:XX:XX:XX:XX` for `sdptool`
  and `socket.AF_BLUETOOTH`.
- Update `cups/DOCS.md` to document the colon-free URI format.
- Update `iDPRT_MT610.ppd` page size labels to US Imperial names (preserving
  underlying keys and dimensions) and add `Legal/US Legal (8.5 x 14 in)`
  (`612 x 1008` pt).

## [1.5.0] — 2026-12-29

- Add wireless Bluetooth RFCOMM printing support for the iDPRT MT610:
  - Enable `host_dbus: true` in `cups/config.yaml` and install `bluez` and
    `python3` in `cups/Dockerfile`.
  - Add custom CUPS backend `/usr/lib/cups/backend/mt610bt` supporting
    `mt610bt://<MAC_ADDRESS>` URIs with automatic SPP/RFCOMM channel lookup
    and `CUPS_BACKEND_RETRY_CURRENT` (exit code `7`) so jobs stay queued and
    automatically retry when the printer is powered off.
  - Add optional `bluetooth_mac` add-on option (default `""`)
    and non-blocking startup trust helper `01-bluetooth.sh`.
  - Set `JobRetryLimit 0` and `JobRetryInterval 15` in the managed
    `cupsd.conf` block so queued jobs wait indefinitely for the printer.
  - Isolate Avahi/CUPS D-Bus on `/run/cups-dbus/system_bus_socket` when
    `host_dbus: true` mounts the host D-Bus at `/run/dbus/system_bus_socket`.
- Document Bluetooth queue setup in `cups/DOCS.md`.

## [1.4.1] — 2026-12-29

- Fix CUPS startup failure on Debian (`Unknown directive JobSheets`): remove
  `JobSheets none,none` from the generated `cupsd.conf` template in
  `cups/rootfs/etc/cont-init.d/cups.sh`.
- Automatically strip any existing `JobSheets` lines from persisted
  `/config/cupsd.conf` on startup.

## [1.4.0] — 2026-12-29

- Switch base image from Alpine to Debian Bookworm
  (`ghcr.io/home-assistant/{arch}-base-debian:bookworm`) via `cups/build.yaml`
  and `cups/Dockerfile`, replacing `apk` packages with Debian `apt-get`
  equivalents and removing Alpine-only custom filter builds (`rastertokpsl`,
  `dymo-cups-drivers`, `brlaser`, `cups-bjnp`).
- Add `amd64` multiarch support and `qemu-user-static` on `arm64`/`aarch64`
  with an explicit `/usr/lib/cups/filter/raster-mt610` wrapper invoking
  `/usr/bin/qemu-x86_64-static` so the x86_64 iDPRT MT610 filter runs without
  host `binfmt_misc`.
- Bundle `iDPRT_MT610.ppd` in `/usr/share/cups/model/iDPRT_MT610.ppd`.
- Update `cups/rootfs/etc/cont-init.d/cups.sh` for Debian user management
  (`groupadd`/`useradd`/`usermod`), `/run/cups` creation, and stale D-Bus/Avahi
  PID cleanup.
- Rename add-on `slug` to `cups_mt610`, `name` to `CUPS Print Server (MT610)`,
  and update repository metadata (`repository.json`, `url`) to avoid conflicting
  with the upstream add-on.
- Add `cups/DOCS.md` with quick setup instructions for the iDPRT MT610.

## [1.3.7] — 2026-11-07

- Add Canon BJNP network printing support using cups-bjnp 2.0.3.
- Verify the BJNP source archive using SHA-256.
- Add smoke-test checks for the BJNP backend and its runtime dependencies.

## [1.3.6] — 2026-11-06

- Stop using `/share` for runtime data. CUPS configuration now lives in the
  Supervisor-managed app config folder (`/config`), while cache, logs and state
  stay inside the container. cupsd's error log is written to stderr, so it is
  shown in the app log. Existing `/share/cups/config` data is migrated when the
  old directory is still available during an upgrade.

## [1.3.5] — 2026-10-24

- Add the open-source brlaser driver (Owl-Maintain/brlaser v6.2.8) for Brother
  host-based (GDI) laser printers such as the HL-2130, HL-2140, HL-1110 and
  DCP-7030/7055. These printers understand neither PCL nor PostScript, so the
  bundled Gutenprint drivers left them silent. The models now appear in the
  add-printer list as "Brother <model>, using Owl-Maintain/brlaser v6.2.8".

## [1.3.4] — 2026-10-21

- Preserve manual `cupsd.conf` edits (for example `ServerAlias *` made from the
  CUPS web UI) across app restarts and updates. The add-on now rewrites only
  its marked managed block and leaves user-added directives outside it intact.

## [1.3.3] — 2026-10-21

- Fix `admin_username`/`admin_password` being ignored: create the configured
  CUPS system user in the `lpadmin` group and require Basic authentication for
  the Administration web UI and printer-management IPP operations. Job
  submission and cancellation remain available to anonymous LAN clients; leave
  `admin_password` empty to disable admin authentication.

## [1.3.2] — 2026-09-09

- Fix web UI "Cancel Job" returning Unauthorized: put Cancel-Job in a real
  Policy with AuthType None (top-level Limit is ignored; no admin user exists)
- Advertise shared printers via AirPrint/Bonjour: run Avahi (reflector mode)
  and enable CUPS DNS-SD browsing so Apple devices can discover the queues
- Allow IPv6 LAN clients (@LOCAL, fe80::/10, fd00::/8). Port 631 listens on
  v6 and macOS prefers AAAA for *.local, which otherwise 403s the web UI

## [1.3.1] — 2026-09-09

- Fix missing Canon/HP/Brother CUPS PPDs: Alpine splits Gutenprint, so install
  `gutenprint-cups` (filters + PPDs) in addition to `gutenprint`

## [1.2.1] — 2026-05-17

- Fix: remove hardcoded aarch64 default from BUILD_FROM ARG

## [1.2.0] — 2026-05-15

- Fix printer list not persisting across container restarts: replace file-level
  CUPS config symlinks with a directory-level symlink (/etc/cups → /share/cups/config)
  to prevent CUPS atomic file writes from breaking the symlink and writing to
  ephemeral storage

## [1.1.1] — 2026-05-15

- Fix build failure on Alpine 3.23 (HA OS 2026.5): remove unavailable packages hplip, foomatic-db, foomatic-db-ppds

## [1.1.0] — 2026-05-15

- Upgrade to CUPS 3.0
- Fix CUPS printer config persistence to HA shared directory (/share/cups)
- Fix build_from config with default BUILD_FROM arg for reliable Docker builds

## [1.0.0] — 2026-03-30

- Add Canon MF4412 (UFR II) printer driver support
- Install printer drivers (HP, Gutenprint, Foomatic) in container setup

## [0.9.0] — 2026-01-25

- Persist PPD documents across restarts

## [0.8.0] — 2025-05-08

- Move everything into a subfolder and add repository YAML
- Update docs for manual installation

## [0.7.0] — 2025-03-18

- Add Epson printer drivers
- Persist configuration and printer lists

## [0.6.0] — 2025-03-15

- Remove basic authentication
- Initial CUPS add-on release
