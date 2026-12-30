#!/usr/bin/with-contenv bash

CONFIG_DIR="/config"

# ─────────────────────────────────────────────────────────────
# CUPS cache, logs and state are runtime data and stay inside the
# container. Only the configuration lives in the Supervisor-managed
# app config folder (/config).
# ─────────────────────────────────────────────────────────────
mkdir -p "$CONFIG_DIR/ppd"
mkdir -p "$CONFIG_DIR/ssl"

# Set proper permissions
chown -R root:lp "$CONFIG_DIR"
chmod -R 775 "$CONFIG_DIR"

# ─────────────────────────────────────────────────────────────
# Configure CUPS admin authentication from the app options
# ─────────────────────────────────────────────────────────────
ADMIN_USER=$(jq -r '.admin_username // empty' /data/options.json 2>/dev/null || true)
ADMIN_PASSWORD=$(jq -r '.admin_password // empty' /data/options.json 2>/dev/null || true)

AUTH_LOCATION=""
AUTH_POLICY="AuthType None"

if [ -n "$ADMIN_USER" ] && [ -n "$ADMIN_PASSWORD" ]; then
    case "$ADMIN_USER" in
        *:*|*[[:space:]]*|*/*)
            echo "Warning: invalid admin_username '${ADMIN_USER}'; admin authentication disabled."
            ;;
        *)
            AUTH_READY=1
            getent group lpadmin >/dev/null 2>&1 || groupadd -r lpadmin
            if ! id "$ADMIN_USER" >/dev/null 2>&1; then
                if ! useradd --no-create-home --shell /usr/sbin/nologin --groups lpadmin "$ADMIN_USER"; then
                    echo "Warning: could not create admin user '${ADMIN_USER}'; admin authentication disabled."
                    AUTH_READY=0
                fi
            else
                # Existing users must still be members of CUPS' admin group.
                usermod -aG lpadmin "$ADMIN_USER" >/dev/null 2>&1 || true
            fi

            admin_groups=$(id -nG "$ADMIN_USER" 2>/dev/null || true)
            case " ${admin_groups} " in
                *" lpadmin "*) ;;
                *)
                    if [ "$AUTH_READY" -eq 1 ]; then
                        echo "Warning: '${ADMIN_USER}' is not in the lpadmin group; admin authentication disabled."
                    fi
                    AUTH_READY=0
                    ;;
            esac

            if [ "$AUTH_READY" -eq 1 ]; then
                if printf '%s:%s\n' "$ADMIN_USER" "$ADMIN_PASSWORD" | chpasswd; then
                    AUTH_LOCATION=$'  AuthType Basic\n  Require user @SYSTEM'
                    AUTH_POLICY=$'    AuthType Basic\n    Require user @SYSTEM'
                    echo "Admin authentication enabled for user '${ADMIN_USER}'."
                else
                    echo "Warning: could not set the password for '${ADMIN_USER}'; admin authentication disabled."
                fi
            fi
            ;;
    esac
else
    echo "Admin authentication disabled (admin_username/admin_password empty)."
fi

# Migrate legacy configuration to /config. Older releases kept everything
# under /share/cups; /share is no longer mapped for new installs, but the
# directory may still be visible during an in-place upgrade. /data/cups is
# the location used by releases older than 1.1.0.
if [ ! -f "$CONFIG_DIR/.migrated" ]; then
    for legacy in /share/cups/config /data/cups/config; do
        [ -d "$legacy" ] || continue
        if [ ! -f "$CONFIG_DIR/cupsd.conf" ] && [ ! -f "$CONFIG_DIR/printers.conf" ]; then
            echo "Migrating CUPS configuration from $legacy to $CONFIG_DIR..."
            cp -a "$legacy/." "$CONFIG_DIR/" 2>/dev/null || true
        fi
    done
    touch "$CONFIG_DIR/.migrated"
fi

# ─────────────────────────────────────────────────────────────
# Install cupsd.conf, preserving user customisations
#
# Only the block between the managed markers is owned by the
# add-on. It is regenerated on every start so changes to the
# app options (for example the admin credentials) take effect.
# Directives added outside the markers (for example
# "ServerAlias *" from the CUPS web UI) are kept as-is.
# ─────────────────────────────────────────────────────────────
CUPSD_CONF="$CONFIG_DIR/cupsd.conf"
MANAGED_BEGIN="# >>> CUPS ADD-ON MANAGED CONFIG (regenerated on start; add custom settings outside) >>>"
MANAGED_END="# <<< CUPS ADD-ON MANAGED CONFIG <<<"

render_managed_config() {
    printf '%s\n' "$MANAGED_BEGIN"
    cat << EOL
# Listen on all interfaces (Port covers TCP+UDP for IPP/AirPrint)
Port 631
Listen /run/cups/cups.sock

LogLevel info
WebInterface No
DefaultAuthType Basic
DefaultEncryption IfRequested
SystemGroup lpadmin
Browsing Yes
BrowseLocalProtocols dnssd
DefaultShared Yes
PreserveJobHistory Yes
PreserveJobFiles No
ErrorPolicy abort-job
JobRetryLimit 1
JobRetryInterval 15

# Allow LAN and IPv6 AirPrint clients (including global IPv6 prefixes)
# to query printer and job status without authentication.
<Location />
  Order allow,deny
  Allow all
</Location>

<Location /printers>
  Order allow,deny
  Allow all
</Location>

<Location /admin>
  Order allow,deny
  Allow localhost
  Allow @LOCAL
  Allow 10.0.0.0/8
  Allow 172.16.0.0/12
  Allow 192.168.0.0/16
  Allow fe80::/10
  Allow fd00::/8
${AUTH_LOCATION}
</Location>

<Location /admin/conf>
  Order allow,deny
  Allow localhost
  Allow @LOCAL
  Allow 10.0.0.0/8
  Allow 172.16.0.0/12
  Allow 192.168.0.0/16
  Allow fe80::/10
  Allow fd00::/8
${AUTH_LOCATION}
</Location>

<Location /jobs>
  Order allow,deny
  Allow all
</Location>

# Top-level <Limit> is ignored by cupsd; job ops must live in a Policy.
# Cancel-Job (the web UI "Cancel Job" button) is not Cancel-My-Jobs.
# The baked-in default policy requires @OWNER/@SYSTEM, so job cancels are
# explicitly kept anonymous while printer administration uses the configured
# admin account (when one is set).
<Policy default>
  JobPrivateAccess all
  JobPrivateValues none
  SubscriptionPrivateAccess all
  SubscriptionPrivateValues none

  <Limit Create-Job Print-Job Print-URI Validate-Job Get-Job-Attributes Get-Jobs Get-Printer-Attributes>
    AuthType None
    Order allow,deny
    Allow all
  </Limit>

  <Limit Send-Document Send-URI Hold-Job Release-Job Restart-Job Purge-Jobs Set-Job-Attributes Create-Job-Subscription Renew-Subscription Cancel-Subscription Get-Notifications Reprocess-Job Cancel-Job Cancel-Jobs Cancel-Current-Job Cancel-My-Jobs Suspend-Current-Job Resume-Job Close-Job CUPS-Move-Job CUPS-Get-Document>
    AuthType None
    Order allow,deny
    Allow all
  </Limit>

  # Printer/class administration requires the configured admin account when
  # one is set; the job operations above stay available anonymously.
  <Limit Pause-Printer Resume-Printer Enable-Printer Disable-Printer Pause-Printer-After-Current-Job Hold-New-Jobs Release-Held-New-Jobs CUPS-Accept-Jobs CUPS-Reject-Jobs Promote-Job CUPS-Add-Modify-Printer CUPS-Delete-Printer CUPS-Add-Modify-Class CUPS-Delete-Class CUPS-Set-Default CUPS-Get-Devices>
${AUTH_POLICY}
    Order allow,deny
    Allow localhost
    Allow @LOCAL
    Allow 10.0.0.0/8
    Allow 172.16.0.0/12
    Allow 192.168.0.0/16
    Allow fe80::/10
    Allow fd00::/8
  </Limit>

  <Limit All>
    AuthType None
    Order allow,deny
    Allow localhost
    Allow @LOCAL
    Allow 10.0.0.0/8
    Allow 172.16.0.0/12
    Allow 192.168.0.0/16
    Allow fe80::/10
    Allow fd00::/8
  </Limit>
</Policy>
EOL
    printf '%s\n' "$MANAGED_END"
}

update_managed_block() {
    awk -v begin="$MANAGED_BEGIN" -v end="$MANAGED_END" -v managed="$CUPSD_CONF.new" '
        $0 == begin {
            while ((getline line < managed) > 0) print line
            close(managed)
            in_managed = 1
            next
        }
        $0 == end { in_managed = 0; next }
        !in_managed { print }
    ' "$CUPSD_CONF" > "$CUPSD_CONF.tmp"
}

render_managed_config > "$CUPSD_CONF.new"

if [ ! -s "$CUPSD_CONF" ]; then
    mv "$CUPSD_CONF.new" "$CUPSD_CONF"
    echo "Created cupsd.conf with the managed configuration block."
elif grep -qF -- "$MANAGED_BEGIN" "$CUPSD_CONF" &&
     grep -qF -- "$MANAGED_END" "$CUPSD_CONF"; then
    update_managed_block
    mv "$CUPSD_CONF.tmp" "$CUPSD_CONF"
    rm -f "$CUPSD_CONF.new"
    echo "Updated the managed cupsd.conf block; custom settings preserved."
else
    # Older versions rewrote cupsd.conf on every start. Migrate only when the
    # file is still byte-for-byte what we generated; otherwise treat any
    # difference as a user customisation and leave the file untouched.
    awk -v begin="$MANAGED_BEGIN" -v end="$MANAGED_END" \
        '$0 != begin && $0 != end' "$CUPSD_CONF.new" > "$CUPSD_CONF.legacy"
    if cmp -s "$CUPSD_CONF" "$CUPSD_CONF.legacy"; then
        mv "$CUPSD_CONF.new" "$CUPSD_CONF"
        echo "Migrated cupsd.conf to the managed configuration block."
    else
        rm -f "$CUPSD_CONF.new"
        echo "Preserving existing cupsd.conf with custom changes (no managed markers)."
        echo "To let the add-on manage it again, back it up and remove it before restarting."
    fi
    rm -f "$CUPSD_CONF.legacy"
fi

# Remove deprecated/unsupported JobSheets directive and stop endless retries
# from any persisted cupsd.conf
if [ -f "$CUPSD_CONF" ]; then
    sed -i '/^[[:space:]]*JobSheets\([[:space:]]\|$\)/d' "$CUPSD_CONF"
    sed -i -E 's/^([[:space:]]*JobRetryLimit[[:space:]]+)0([[:space:]]|$)/\11\2/' "$CUPSD_CONF"
fi

# ─────────────────────────────────────────────────────────────
# Replace /etc/cups with a directory-level symlink so that
# CUPS atomic file writes (write .N, rename .O, rename .N)
# operate inside the persistent storage instead of replacing
# individual file symlinks with ephemeral real files.
#
# Background: CUPS saves printers.conf atomically — it writes
# printers.conf.N, renames printers.conf→printers.conf.O, then
# renames printers.conf.N→printers.conf. With file-level
# symlinks the first rename() replaces the symlink itself with
# a real file in the container's ephemeral layer, so all
# subsequent writes bypass the persistent storage. After a
# container restart the real file is gone and the old
# (empty/stale) printers.conf in the persistent config folder is used again.
#
# A directory symlink avoids this because rename() only touches
# files inside the resolved target directory, leaving /etc/cups
# as a symlink intact.
# ─────────────────────────────────────────────────────────────

if [ -d /etc/cups ] && [ ! -L /etc/cups ]; then
    echo "Replacing /etc/cups directory with symlink to $CONFIG_DIR..."

    # Copy any default config files from the package-installed
    # /etc/cups/ (e.g. cups-files.conf) that don't yet exist in
    # the persistent storage.
    for item in /etc/cups/*; do
        [ -e "$item" ] || continue
        base="$(basename "$item")"
        # Skip files/dirs we manage ourselves or that may be
        # stale from a previous file-level symlink approach.
        case "$base" in
            cupsd.conf|printers.conf|printers.conf.O|ppd|ssl)
                continue
                ;;
        esac
        if [ ! -e "$CONFIG_DIR/$base" ]; then
            cp -r "$item" "$CONFIG_DIR/$base"
            echo "  Copied default $base to persistent storage."
        fi
    done

    # Safeguard: make sure printers.conf exists in the
    # persistent location before we switch over.
    touch "$CONFIG_DIR/printers.conf"

    rm -rf /etc/cups
    ln -sf "$CONFIG_DIR" /etc/cups
    echo "/etc/cups → $CONFIG_DIR"
else
    # Already a symlink or does not exist — just ensure it.
    rm -rf /etc/cups
    ln -sf "$CONFIG_DIR" /etc/cups
fi

# Verify printers.conf exists in the persistent location
if [ ! -f "$CONFIG_DIR/printers.conf" ]; then
    touch "$CONFIG_DIR/printers.conf"
fi

# ─────────────────────────────────────────────────────────────
# Send the cupsd error log to stderr so it appears in the app
# log. Access and page logs keep their default location under
# /var/log/cups inside the container.
#
# ErrorLog is a cups-files.conf directive (not cupsd.conf), and
# the package default points it at a file. Replace an existing
# active directive without touching the other user settings.
# ─────────────────────────────────────────────────────────────
CUPS_FILES_CONF="$CONFIG_DIR/cups-files.conf"
if [ ! -f "$CUPS_FILES_CONF" ] ||
   ! grep -Eq '^[[:space:]]*ErrorLog[[:space:]]+stderr([[:space:]]|$)' "$CUPS_FILES_CONF"; then
    if [ -f "$CUPS_FILES_CONF" ]; then
        awk '!/^[[:space:]]*ErrorLog[[:space:]]/' "$CUPS_FILES_CONF" > "$CUPS_FILES_CONF.tmp"
    else
        : > "$CUPS_FILES_CONF.tmp"
    fi
    printf '\n# Managed by the CUPS add-on: show scheduler errors in the app log.\nErrorLog stderr\n' \
        >> "$CUPS_FILES_CONF.tmp"
    mv "$CUPS_FILES_CONF.tmp" "$CUPS_FILES_CONF"
fi

# Install user-supplied printer driver .deb (e.g. Canon UFR II for MF4412)
DRIVER_DEB=$(jq -r '.printer_driver_deb // empty' /data/options.json 2>/dev/null)
if [ -n "$DRIVER_DEB" ]; then
    DRIVER_PATH="$CONFIG_DIR/${DRIVER_DEB}"
    if [ -f "$DRIVER_PATH" ]; then
        echo "Installing printer driver from ${DRIVER_PATH}..."
        EXTRACT_DIR=$(mktemp -d)
        dpkg -x "$DRIVER_PATH" "$EXTRACT_DIR"
        # Copy CUPS filters
        if [ -d "${EXTRACT_DIR}/usr/lib/cups/filter" ]; then
            cp -r "${EXTRACT_DIR}/usr/lib/cups/filter/." /usr/lib/cups/filter/
            chmod 755 /usr/lib/cups/filter/*
        fi
        # Copy shared libraries
        if [ -d "${EXTRACT_DIR}/usr/lib" ]; then
            find "${EXTRACT_DIR}/usr/lib" -name "*.so*" -exec cp {} /usr/lib/ \;
        fi
        # Copy PPD files
        if [ -d "${EXTRACT_DIR}/usr/share/cups/model" ]; then
            cp -r "${EXTRACT_DIR}/usr/share/cups/model/." /usr/share/cups/model/
        fi
        rm -rf "$EXTRACT_DIR"
        echo "Printer driver installed."
    else
        echo "Warning: printer_driver_deb set to '${DRIVER_DEB}' but $CONFIG_DIR/${DRIVER_DEB} was not found."
    fi
fi

# Verify printer drivers are available
echo "Available printer drivers:"
lpinfo -m 2>/dev/null | head -20 || echo "CUPS not yet running; drivers will be listed after start."

# D-Bus + Avahi so cupsd can advertise shared queues as AirPrint (_ipp._tcp).
# This init script blocks on cupsd -f, so daemons must start here rather than
# as sibling s6 services.
#
# When host_dbus: true mounts the HA OS host D-Bus at /run/dbus/system_bus_socket
# (used by BlueZ / bluetoothctl), run a separate container-local D-Bus on
# /run/cups-dbus/system_bus_socket for Avahi and CUPS so they can claim
# org.freedesktop.Avahi without conflicting with the host daemon.
echo "Starting D-Bus and Avahi for AirPrint..."
mkdir -p /run/cups /run/dbus /run/cups-dbus /run/avahi-daemon
chmod 755 /run/cups-dbus
dbus-uuidgen --ensure >/dev/null 2>&1 || true

if [ -S /run/dbus/system_bus_socket ]; then
    echo "Host D-Bus detected; starting private container D-Bus for Avahi/CUPS..."
    export DBUS_SYSTEM_BUS_ADDRESS="unix:path=/run/cups-dbus/system_bus_socket"
    if [ ! -S /run/cups-dbus/system_bus_socket ]; then
        rm -f /run/cups-dbus/pid
        dbus-daemon --config-file=/etc/dbus-1/cups-system.conf || echo "Warning: private dbus-daemon failed to start"
    fi
    for _ in $(seq 1 25); do
        [ -S /run/cups-dbus/system_bus_socket ] && break
        sleep 0.2
    done
    if [ ! -S /run/cups-dbus/system_bus_socket ]; then
        echo "Warning: /run/cups-dbus/system_bus_socket did not appear in time."
    fi
else
    if [ ! -S /run/dbus/system_bus_socket ]; then
        rm -f /run/dbus/pid
        dbus-daemon --system || echo "Warning: dbus-daemon failed to start"
    fi
    for _ in $(seq 1 25); do
        [ -S /run/dbus/system_bus_socket ] && break
        sleep 0.2
    done
fi

# Remove any leftover static AirPrint service files so only active, shared
# CUPS queues are advertised via native DNS-SD (BrowseLocalProtocols dnssd).
rm -f /etc/avahi/services/AirPrint-*.service

# Ensure Avahi starts fresh with no stale cached socket/PID registrations.
rm -f /run/avahi-daemon/pid /run/avahi-daemon/socket
if avahi-daemon --daemonize --no-rlimits; then
    echo "Avahi started."
else
    echo "Warning: avahi-daemon failed (exit $?); AirPrint discovery may not work."
fi
for _ in $(seq 1 25); do
    [ -S /run/avahi-daemon/socket ] && break
    sleep 0.2
done

# Refresh any cached iDPRT MT610 / NIIMBOT PPDs in /config/ppd/ so existing
# queues pick up updated paper size labels and filter definitions on upgrade.
refresh_cached_ppd() {
    local src="$1"
    local pattern="$2"
    local label="$3"
    [ -f "$src" ] && [ -d "$CONFIG_DIR/ppd" ] || return 0
    for cached_ppd in "$CONFIG_DIR/ppd/"*.ppd; do
        [ -f "$cached_ppd" ] || continue
        if grep -qE "$pattern" "$cached_ppd"; then
            if ! cmp -s "$src" "$cached_ppd"; then
                cp "$src" "$cached_ppd"
                chown root:lp "$cached_ppd"
                chmod 644 "$cached_ppd"
                echo "Refreshed cached ${label} PPD: $cached_ppd"
            fi
        fi
    done
}

refresh_cached_ppd "/usr/share/cups/model/iDPRT_MT610.ppd" 'iDPRT MT610|PCFileName:.*"iDPRT_MT610\.ppd"' "iDPRT MT610"
refresh_cached_ppd "/usr/share/cups/model/NIIMBOT_B1.ppd" 'NIIMBOT B1|PCFileName:.*"NIIMBOT_B1\.ppd"' "NIIMBOT B1"
refresh_cached_ppd "/usr/share/cups/model/NIIMBOT_D110.ppd" 'NIIMBOT D110|PCFileName:.*"NIIMBOT_D110\.ppd"' "NIIMBOT D110"

# Read configured Bluetooth printer MACs
BT_MAC=$(jq -r '.bluetooth_mac // empty' /data/options.json 2>/dev/null || true)
NIIMBOT_B1_MAC=$(jq -r '.niimbot_b1_mac // empty' /data/options.json 2>/dev/null || true)
NIIMBOT_D110_MAC=$(jq -r '.niimbot_d110_mac // empty' /data/options.json 2>/dev/null || true)

# One-shot startup recovery & auto-provisioning: once cupsd is running,
# create/update configured NIIMBOT queues and ensure all Bluetooth queues
# (mt610bt:// and niimbotbt://) are enabled, accepting jobs, shared, and set
# to printer-error-policy=abort-job.
(
    for _ in $(seq 1 30); do
        if lpstat -r 2>/dev/null | grep -q "scheduler is running"; then
            break
        fi
        sleep 1
    done
    if lpstat -r 2>/dev/null | grep -q "scheduler is running"; then
        provision_niimbot_queue() {
            local qname="$1"
            local model="$2"
            local raw_mac="$3"
            local ppd="$4"
            local desc="$5"
            local default_media="$6"
            [ -n "$raw_mac" ] && [ -f "$ppd" ] || return 0
            local hex
            hex=$(printf '%s' "$raw_mac" | tr -d ':-' | tr '[:lower:]' '[:upper:]')
            if ! printf '%s' "$hex" | grep -Eq '^[0-9A-F]{12}$'; then
                echo "Warning: invalid MAC '${raw_mac}' for ${qname}; skipping auto-provision."
                return 0
            fi
            echo "Auto-provisioning ${qname} queue (niimbotbt://${model}/${hex}, default=${default_media:-ppd})..."
            local media_args=()
            if [ -n "$default_media" ]; then
                media_args=(-o "PageSize=${default_media}" -o "media-default=${default_media}")
            fi
            lpadmin -p "$qname" -E \
                -v "niimbotbt://${model}/${hex}" \
                -P "$ppd" \
                -D "$desc" \
                -o printer-is-shared=true \
                -o printer-error-policy=abort-job \
                "${media_args[@]}" || true
            cupsaccept "$qname" || true
            cupsenable "$qname" || true
        }

        provision_niimbot_queue "NIIMBOT_B1" "b1" "$NIIMBOT_B1_MAC" "/usr/share/cups/model/NIIMBOT_B1.ppd" "NIIMBOT B1 Label Printer" "Label50x30"
        provision_niimbot_queue "NIIMBOT_D110" "d110" "$NIIMBOT_D110_MAC" "/usr/share/cups/model/NIIMBOT_D110.ppd" "NIIMBOT D110 Label Printer" "Label12x40"

        while IFS= read -r queue; do
            [ -n "$queue" ] || continue
            echo "Enabling, sharing, and setting abort-job policy on Bluetooth queue '${queue}'..."
            cupsaccept "$queue" || true
            cupsenable "$queue" || true
            lpadmin -p "$queue" -o printer-is-shared=true || true
            lpadmin -p "$queue" -o printer-error-policy=abort-job || true
        done < <(lpstat -v 2>/dev/null | awk '/(mt610bt|niimbotbt):\/\// { sub(/:$/, "", $3); print $3 }')

        # Re-apply persisted per-printer settings (display_name, paper_size, filtered PPDs)
        SETTINGS_FILE="$CONFIG_DIR/printer_settings.json"
        if [ -f "$SETTINGS_FILE" ]; then
            if [ -x /usr/local/bin/cups-dashboard.py ]; then
                echo "Re-applying persisted printer settings and filtered PPDs..."
                /usr/local/bin/cups-dashboard.py --apply-settings || true
            else
                while IFS= read -r qname; do
                    [ -n "$qname" ] || continue
                    disp=$(jq -r --arg q "$qname" '.[$q].display_name // empty' "$SETTINGS_FILE" 2>/dev/null || true)
                    psize=$(jq -r --arg q "$qname" '.[$q].paper_size // empty' "$SETTINGS_FILE" 2>/dev/null || true)
                    if [ -n "$disp" ]; then
                        echo "Applying display name '${disp}' to queue '${qname}'..."
                        lpadmin -p "$qname" -D "$disp" || true
                    fi
                    if [ -n "$psize" ]; then
                        echo "Applying default media '${psize}' to queue '${qname}'..."
                        lpadmin -p "$qname" -o "PageSize=${psize}" -o "media-default=${psize}" || true
                    fi
                done < <(jq -r 'keys[]' "$SETTINGS_FILE" 2>/dev/null || true)
            fi
        fi
    fi
) &

# Ensure spool directory exists and start multi-printer Bluetooth spooler worker
# whenever any Bluetooth printer MAC is configured.
if { [ -n "$BT_MAC" ] || [ -n "$NIIMBOT_B1_MAC" ] || [ -n "$NIIMBOT_D110_MAC" ]; } && [ -x /usr/local/bin/mt610-spooler.py ]; then
    mkdir -p /data/spool
    echo "Starting multi-printer Bluetooth spooler worker..."
    # Explicitly pass the host BlueZ D-Bus socket (NOT the private Avahi/CUPS D-Bus).
    if [ -S /run/dbus/system_bus_socket ]; then
        DBUS_SYSTEM_BUS_ADDRESS="unix:path=/run/dbus/system_bus_socket" /usr/local/bin/mt610-spooler.py &
    else
        /usr/local/bin/mt610-spooler.py &
    fi
fi

# Start Home Assistant Ingress dashboard on port 8099
if [ -x /usr/local/bin/cups-dashboard.py ]; then
    echo "Starting MT610 Ingress dashboard on port 8099..."
    /usr/local/bin/cups-dashboard.py &
fi

# Start CUPS service
/usr/sbin/cupsd -f
