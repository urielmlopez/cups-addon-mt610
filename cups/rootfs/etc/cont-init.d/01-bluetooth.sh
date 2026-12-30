#!/usr/bin/with-contenv bash

if [ ! -S /run/dbus/system_bus_socket ]; then
    echo "Info: host D-Bus socket (/run/dbus/system_bus_socket) not available; skipping Bluetooth trust check."
    exit 0
fi

if ! command -v bluetoothctl >/dev/null 2>&1; then
    echo "Warning: bluetoothctl not found; skipping Bluetooth trust check."
    exit 0
fi

export DBUS_SYSTEM_BUS_ADDRESS="unix:path=/run/dbus/system_bus_socket"

trust_mac() {
    local label="$1"
    local mac="$2"
    [ -n "$mac" ] || return 0

    if ! printf '%s' "$mac" | grep -Eq '^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$'; then
        echo "Warning: invalid ${label} '${mac}'; skipping Bluetooth trust check."
        return 0
    fi

    # Fast local BlueZ cache check — deliberately avoids scanning so we do not
    # interfere with Home Assistant's Bluetooth integration.
    local bt_info
    bt_info=$(timeout 5 bluetoothctl info "$mac" 2>/dev/null || true)
    if [ -z "$bt_info" ] || printf '%s' "$bt_info" | grep -qi "not available"; then
        echo "Info: Bluetooth printer ${label} (${mac}) is not yet known to BlueZ (or powered off); continuing startup."
        return 0
    fi

    if printf '%s' "$bt_info" | grep -qi "Trusted:[[:space:]]*yes"; then
        echo "Bluetooth printer ${label} (${mac}) is already trusted in BlueZ."
    else
        echo "Attempting to trust Bluetooth printer ${label} (${mac}) in BlueZ..."
        if timeout 5 bluetoothctl trust "$mac" >/dev/null 2>&1; then
            echo "Trusted Bluetooth printer ${label} (${mac})."
        else
            echo "Info: could not trust Bluetooth printer ${label} (${mac}) right now; continuing startup."
        fi
    fi
}

MT610_MAC=$(jq -r '.bluetooth_mac // empty' /data/options.json 2>/dev/null || true)
B1_MAC=$(jq -r '.niimbot_b1_mac // empty' /data/options.json 2>/dev/null || true)
D110_MAC=$(jq -r '.niimbot_d110_mac // empty' /data/options.json 2>/dev/null || true)

trust_mac "bluetooth_mac" "$MT610_MAC"
trust_mac "niimbot_b1_mac" "$B1_MAC"
trust_mac "niimbot_d110_mac" "$D110_MAC"

exit 0
