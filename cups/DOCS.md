# CUPS Print Server (MT610)

This Home Assistant add-on runs CUPS with AirPrint/Avahi support on Debian Bookworm and includes the pre-installed **iDPRT MT610** USB thermal printer driver and PPD (`iDPRT_MT610.ppd`), plus a custom **Bluetooth RFCOMM backend** (`mt610bt`).

On `aarch64` (Raspberry Pi 4 / Home Assistant OS), the vendor's `x86_64` `raster-mt610` filter runs via `qemu-user-static` with an explicit wrapper—no host `binfmt_misc` configuration is required.

## Ingress Dashboard (Sidebar UI)

This add-on provides a built-in **MT610 Print Server** dashboard via Home Assistant Ingress (enable **Show in sidebar** on the add-on's Info tab):

- **Live status header**: Shows overall server/spooler state (`Online`, `Waiting for Printer`, `Printing`, or `CUPS Offline`) with automatic dark/light theme support.
- **Summary cards**: Live printer counts, jobs waiting in `/data/spool/`, AirPrint/Avahi health, and CUPS server uptime.
- **Printer & spool controls**: Print a test page, pause or resume queues, inspect waiting Bluetooth jobs with size and queued time, cancel individual jobs or clear the spool, and jump straight to the raw CUPS `:631` admin interface.

## Configuration Options

- `admin_username` / `admin_password`: Credentials for the CUPS admin web UI (defaults: `admin` / `admin`).
- `bluetooth_mac`: Bluetooth MAC address of your iDPRT MT610 (default: `""`, e.g. `AA:BB:CC:DD:EE:FF`). On startup, the add-on checks BlueZ and marks this device trusted if it is already known, without blocking CUPS startup or scanning.
- `printer_driver_deb`: Optional `.deb` driver filename in `/config` for other printers.

## Setup (USB)

1. Connect your **iDPRT MT610** printer via USB and start the add-on.
2. Open the CUPS web interface at `http://homeassistant.local:631` (or `http://<your-ha-ip>:631`).
3. Go to **Administration** → **Add Printer** and sign in with your configured admin credentials.
4. Select the detected iDPRT MT610 USB printer, enable **Share This Printer**, and choose the pre-installed **iDPRT MT610** PPD/driver.
5. Complete the wizard. The shared printer will be advertised on your local network via AirPrint/Bonjour.

## Setup (Bluetooth — `mt610bt://AABBCCDDEEFF`)

1. If you have not already paired the printer with the Raspberry Pi 4's BlueZ stack, pair and trust it once from the host SSH/Terminal add-on:
   ```sh
   bluetoothctl
   power on
   scan on
   # Wait until AA:BB:CC:DD:EE:FF appears
   pair AA:BB:CC:DD:EE:FF
   trust AA:BB:CC:DD:EE:FF
   quit
   ```
   (The add-on uses `host_dbus: true` and does **not** run Bluetooth scans, so it will not interfere with Home Assistant's Bluetooth integration.)
2. Open `http://homeassistant.local:631` → **Administration** → **Add Printer** and sign in.
3. Under **Local Printers**, select **iDPRT MT610 Bluetooth (`AA:BB:CC:DD:EE:FF`)** — its connection URI will be `mt610bt://AABBCCDDEEFF` (CUPS rejects colons in URI hostnames). (You can also add an optional `?channel=N` suffix if your device uses a non-standard RFCOMM channel; otherwise SDP lookup is attempted with a fallback to channel `1`.)
4. Give the queue a name (e.g. `MT610_BT`), enable **Share This Printer**, and select the pre-installed **iDPRT MT610** PPD/driver.
5. Complete the wizard.

### Decoupled Bluetooth Spooler & Offline Handling

Bluetooth printing uses a decoupled spooler architecture:

1. When you print via AirPrint or CUPS, the `mt610bt` backend writes the filtered raster data once to `/data/spool/<unix_ms>_job<job_id>.bin` (atomically via `.tmp` + rename) and immediately exits `0`—AirPrint finishes right away and CUPS never pauses or retries.
2. When `bluetooth_mac` is configured, the background worker (`/usr/local/bin/mt610-spooler.py`) checks `/data/spool/*.bin` in FIFO order:
   - If the spool is empty, it sleeps 2 seconds with **zero Bluetooth traffic**.
   - If a job is waiting and the MT610 is powered off, it logs once per waiting cycle and retries every 15 seconds.
   - As soon as the MT610 connects over RFCOMM channel 1, it streams the file once, waits `0.5s` to flush, closes the socket cleanly, and deletes the `.bin` file as soon as `bytes_sent > 0` so the job never prints twice.
   - Multiple queued jobs pause 2 seconds between prints.

## Persistence

CUPS configuration and PPDs are stored in `/config` (mapped to the add-on's persistent `app_config` folder) and survive restarts and updates.
