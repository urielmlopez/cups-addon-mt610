# Home Assistant App: CUPS Print Server (MT610)

## About

**CUPS Print Server (MT610)** turns your Home Assistant server into a dedicated, zero-maintenance wireless **AirPrint** and **Bluetooth** print server for the **iDPRT MT610** portable thermal printer (and standard USB CUPS printers).

Built on Debian Bookworm with built-in QEMU user-mode emulation for the vendor's `x86_64` `raster-mt610` filter, it runs cleanly on Raspberry Pi 4 (`aarch64`) and `amd64` Home Assistant OS hosts with no host kernel changes required.

## Features

- 🖨️ **Wireless AirPrint (iOS & macOS)** — Advertises your MT610 over mDNS/Bonjour (`Avahi`) so iPhones, iPads, and Macs print natively with no extra apps.
- 🔋 **Decoupled Bluetooth Spooler** — Print anytime even when the MT610 is powered off; AirPrint completes immediately, the Bluetooth radio stays idle when empty, and waiting jobs print **exactly once** as soon as you turn the printer on.
- 📊 **Modern Ingress Dashboard** — Built-in Home Assistant sidebar UI (`MT610 Print Server`) with dark/light mode, live status pills, waiting spool queue, one-click job cancellation, test printing, and queue controls.
- 🔌 **USB & Bluetooth Support** — Supports both wireless RFCOMM Bluetooth (`mt610bt://`) and direct USB-C printing with the pre-installed `iDPRT MT610` PPD.
- 📄 **US Imperial & Metric Paper Sizes** — Standard PWG-mapped **US Letter (8.5 × 11 in)** (default), **US Legal (8.5 × 14 in)**, **A4**, **A5**, and square thermal paper sizes so iOS AirPrint displays clean US names instead of millimeters.

## Installation

1. In Home Assistant, navigate to **Settings** → **Apps** → **Install App** → 3-dot menu → **Repositories**, and add:
   ```text
   https://github.com/urielmlopez/cups-addon-mt610
   ```
2. Find **CUPS Print Server (MT610)** in the store and click **Install**.
3. Open the **Configuration** tab and set `bluetooth_mac` to your MT610's Bluetooth MAC address (e.g. `AA:BB:CC:DD:EE:FF`).
4. Go back to the **Info** tab and click **Start**.
5. Enable **Show in sidebar** to pin the **MT610 Print Server** dashboard directly to your Home Assistant sidebar.

## Configuration

### Available Options

```yaml
admin_username: "admin"
admin_password: "admin"
bluetooth_mac: "AA:BB:CC:DD:EE:FF"
printer_driver_deb: ""
```

| Option | Default | Description |
| :--- | :--- | :--- |
| `admin_username` | `"admin"` | Username for the raw CUPS `:631` administration pages. |
| `admin_password` | `"admin"` | Password for the raw CUPS `:631` administration pages. Set a strong password before exposing to your LAN, or leave empty to disable admin auth. |
| `bluetooth_mac` | `""` | Bluetooth MAC address of your iDPRT MT610 (e.g. `AA:BB:CC:DD:EE:FF`). Enables `mt610bt://` queue discovery and starts the decoupled Bluetooth spooler worker. |
| `printer_driver_deb` | `""` | Optional filename of a custom `.deb` printer driver placed in `/config` for additional printers. |

## Getting Started

1. Open **MT610 Print Server** from the Home Assistant sidebar (or click **Open Web UI** to access raw CUPS on port `631`).
2. Verify your Bluetooth queue (e.g. `iDPRT_Letter` using `mt610bt://AABBCCDDEEFF` and the pre-installed **iDPRT MT610** PPD) shows **Idle** and **AirPrint**.
   - *First-time queue setup:* Click **Open Raw CUPS :631** → **Administration** → **Add Printer**, select **iDPRT MT610 Bluetooth (`AA:BB:CC:DD:EE:FF`)**, enable **Share This Printer**, and pick the **iDPRT MT610** driver.
3. Click **Print Test Page** from the dashboard—or open any document/photo on your iPhone or Mac, tap **Print**, select your MT610 printer, and choose **Letter** (or **Legal** / **A4**).
4. If the MT610 is powered off, the job appears under **Spool Queue** and prints automatically the next time you power the printer on.

## Data Storage

- **`/config` (`app_config`)** — Persists CUPS configuration (`cupsd.conf`, `printers.conf`), SSL certificates, and queue PPDs (`/config/ppd/`) across restarts and updates.
- **`/data/spool`** — Stores waiting rasterized Bluetooth print jobs (`.bin`) and their dashboard metadata sidecars (`.json`) until delivered to the MT610 or cancelled from the Ingress UI.

## Documentation & Support

- **GitHub Repository:** [urielmlopez/cups-addon-mt610](https://github.com/urielmlopez/cups-addon-mt610)
- **Bug Reports & Feature Requests:** [GitHub Issues](https://github.com/urielmlopez/cups-addon-mt610/issues)
- **Release Notes:** [CHANGELOG.md](https://github.com/urielmlopez/cups-addon-mt610/blob/main/CHANGELOG.md)

## License

This project is licensed under the **Apache License 2.0**. See the [LICENSE](https://github.com/urielmlopez/cups-addon-mt610/blob/main/LICENSE) file in the repository for full details.
