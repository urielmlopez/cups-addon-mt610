# Home Assistant App: AirPrint Hub

## About

**AirPrint Hub** turns your Home Assistant server into a dedicated, zero-maintenance wireless **AirPrint** and **Bluetooth** print server for thermal and label printers—supporting the **iDPRT MT610**, **NIIMBOT B1**, and **NIIMBOT D110**.

Everything is managed automatically from Home Assistant's **Configuration** tab and the built-in **AirPrint Hub** sidebar dashboard—no manual setup required.

## Features

- 🖨️ **Wireless AirPrint (iOS & macOS)** — Advertises your printers over mDNS/Bonjour (`Avahi`) so iPhones, iPads, and Macs print natively with no extra apps.
- 🔋 **Decoupled Bluetooth Spooler** — Print anytime even when your printer is powered off; AirPrint completes immediately, the Bluetooth radio stays idle when empty, and waiting jobs print **exactly once** as soon as you turn the printer on.
- 📊 **Modern Ingress Dashboard** — Built-in **AirPrint Hub** sidebar UI with dark/light mode, live status pills, waiting spool queue, one-click job cancellation, **Retry Now**, **Reset BT**, test printing, and queue controls.
- 🏷️ **Multi-Printer Support** — Supports **iDPRT MT610** (Letter/Legal thermal sheets), **NIIMBOT B1** (20–50 mm / 384 px labels), and **NIIMBOT D110** (12 mm / 96 px labels).
- 📄 **US Imperial & Label Sizes** — Standard PWG-mapped **US Letter (8.5 × 11 in)** (default), **US Legal (8.5 × 14 in)**, **A4**, **A5**, plus NIIMBOT label sizes (`50×30 mm`, `40×30 mm`, `50×50 mm`, `12×40 mm`, `12×30 mm`, `15×30 mm`, and more).
- 🛠️ **Self-Healing Bluetooth** — Automatically power-cycles a wedged Raspberry Pi Bluetooth adapter (`EALREADY` or repeated offline failures, 120-second cooldown) so printing stays hands-off.

## Installation

1. In Home Assistant, navigate to **Settings** → **Apps** → **Install App** → 3-dot menu → **Repositories**, and add:
   ```text
   https://github.com/urielmlopez/cups-addon-mt610
   ```
2. Find **AirPrint Hub** in the store and click **Install**.
3. Open the **Configuration** tab and enter the Bluetooth MAC address for each printer you want to use (leave unused printers blank).
4. Go back to the **Info** tab and click **Start**.
5. Enable **Show in sidebar** to pin **AirPrint Hub** to your Home Assistant sidebar (or click **Open Web UI**).

## Configuration

### Available Options

```yaml
bluetooth_mac: "AA:BB:CC:DD:EE:FF"
niimbot_b1_mac: ""
niimbot_d110_mac: ""
admin_username: "admin"
admin_password: "admin"
printer_driver_deb: ""
```

| Option | Default | Description |
| :--- | :--- | :--- |
| `bluetooth_mac` | `""` | Bluetooth MAC address for your **iDPRT MT610** (e.g. `AA:BB:CC:DD:EE:FF`). |
| `niimbot_b1_mac` | `""` | Optional Bluetooth MAC address for your **NIIMBOT B1** label printer (`50x30mm`, `40x30mm`, `50x50mm`, `50x80mm`, `40x20mm`, `30x20mm`). |
| `niimbot_d110_mac` | `""` | Optional Bluetooth MAC address for your **NIIMBOT D110** label printer (`12x40mm`, `12x30mm`, `15x30mm`, `12x22mm`, `40x12mm`, `30x12mm`). |
| `admin_username` | `"admin"` | Reserved local system username for print engine administration. |
| `admin_password` | `"admin"` | Reserved local system password for print engine administration. |
| `printer_driver_deb` | `""` | Optional filename of a custom `.deb` printer driver placed in `/config`. |

## Getting Started

1. Enter your printer MAC address(es) in **Configuration** and start **AirPrint Hub**—queues are automatically provisioned, enabled, and shared over AirPrint.
2. Open **AirPrint Hub** from the Home Assistant sidebar (or click **Open Web UI**) to confirm your printers show **Idle** and **AirPrint**.
3. Click **Print Test Page** from the dashboard—or open any document/photo on your iPhone, iPad, or Mac, tap **Print**, and select your printer.
4. If the printer is powered off, the job appears under **Spool Queue** and prints automatically the next time you power it on. Use **Cancel**, **Clear All**, **Retry Now**, or **Reset BT** anytime from the dashboard.

## Data Storage

- **`/config` (`app_config`)** — Persists print engine configuration, certificates, and queue definitions across restarts and updates.
- **`/data/spool`** — Stores waiting Bluetooth print jobs (`.bin` for MT610, `.png` for NIIMBOT) and their metadata sidecars (`.json`) until delivered or cancelled.

## Documentation & Support

- **GitHub Repository:** [urielmlopez/cups-addon-mt610](https://github.com/urielmlopez/cups-addon-mt610)
- **Bug Reports & Feature Requests:** [GitHub Issues](https://github.com/urielmlopez/cups-addon-mt610/issues)
- **Release Notes:** [CHANGELOG.md](https://github.com/urielmlopez/cups-addon-mt610/blob/main/CHANGELOG.md)

## License

This project is licensed under the **Apache License 2.0**. See the [LICENSE](https://github.com/urielmlopez/cups-addon-mt610/blob/main/LICENSE) file in the repository for full details.
