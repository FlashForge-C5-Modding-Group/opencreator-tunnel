#!/bin/sh
# Enable USB peripheral mode (Raspberry Pi, Armbian on RK3328 and Orange Pi Zero 3W)
# and install the c5-tunnel gadget service plus the klipper.service drop-in.
# Run with sudo from pi/.
set -e
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
cd "$(dirname "$0")"

ensure_line() {  # ensure_line FILE LINE
    grep -qxF "$2" "$1" 2>/dev/null || echo "$2" >> "$1"
}

BOARD=other

# Orange Pi Zero 3W: official image uses orangepiEnv.txt, Armbian armbianEnv.txt.
OPI_ENV=
for f in /boot/orangepiEnv.txt /boot/armbianEnv.txt; do
    if [ -f "$f" ]; then OPI_ENV=$f; break; fi
done
OPI_FDT=
if [ -n "$OPI_ENV" ]; then
    OPI_FDT=$(sed -n 's/^[[:space:]]*fdtfile=[[:space:]]*//p' "$OPI_ENV" | tail -n 1)
fi
IS_ZERO3W=0
if tr '\0' '\n' < /proc/device-tree/compatible 2>/dev/null |
        grep -qx 'xunlong,orangepi-zero3w'; then
    IS_ZERO3W=1
fi
case "$OPI_FDT" in
    *sun60i-a733-orangepi-zero3w.dtb) IS_ZERO3W=1 ;;
esac

if grep -qa "Raspberry Pi" /proc/device-tree/model 2>/dev/null; then
    BOARD=raspberry-pi
    CONFIG=/boot/firmware/config.txt
    [ -f "$CONFIG" ] || CONFIG=/boot/config.txt
    OVERLAY=dtoverlay=dwc2,dr_mode=peripheral

    if ! awk -v want="$OVERLAY" '/^\[/ { s = $0 }
            $0 == want && (s == "" || s == "[all]") { found = 1 }
            END { exit !found }' "$CONFIG"; then
        printf '\n[all]\n%s\n' "$OVERLAY" >> "$CONFIG"
    fi

    ensure_line /etc/modules dwc2
    echo "configured dwc2 peripheral mode in $CONFIG"

elif [ -f /boot/armbianEnv.txt ] &&
        tr '\0' '\n' < /proc/device-tree/compatible 2>/dev/null |
        grep -qx 'rockchip,rk3328'; then
    BOARD=rk3328
    ENV=/boot/armbianEnv.txt

    command -v dtc >/dev/null || apt-get install -y device-tree-compiler
    install -d /boot/overlay-user

    names=
    for dts in overlays/c5-usb-otg-*.dts; do
        name=$(basename "$dts" .dts)
        dtc -@ -q -I dts -O dtb -o "/boot/overlay-user/$name.dtbo" "$dts"
        names="$names $name"
    done

    current=$(sed -n 's/^user_overlays=//p' "$ENV" | tail -n 1)
    wanted=$current

    for name in $names; do
        case " $wanted " in
            *" $name "*) ;;
            *) wanted="${wanted:+$wanted }$name" ;;
        esac
    done

    if [ "$wanted" != "$current" ]; then
        sed -i '/^user_overlays=/d' "$ENV"
        echo "user_overlays=$wanted" >> "$ENV"
    fi

    echo "configured the RK3328 OTG port for peripheral mode in $ENV"

elif [ "$IS_ZERO3W" -eq 1 ]; then
    BOARD=orangepi-zero3w
    NODE=/soc@3000000/usbc2@12/xhci2-controller@6a00000

    FDTFILE=$OPI_FDT
    [ -n "$FDTFILE" ] || FDTFILE=allwinner/sun60i-a733-orangepi-zero3w.dtb

    case "$FDTFILE" in
        /*) DTB=$FDTFILE ;;
        *)  DTB="/boot/dtb/$FDTFILE" ;;
    esac

    [ -f "$DTB" ] || {
        echo "error: device tree not found: $DTB" >&2
        exit 1
    }

    if ! command -v fdtget >/dev/null || ! command -v fdtput >/dev/null; then
        apt-get install -y device-tree-compiler
    fi

    command -v fdtget >/dev/null && command -v fdtput >/dev/null || {
        echo "error: fdtget/fdtput are not available" >&2
        exit 1
    }

    fdtget -p "$DTB" "$NODE" >/dev/null 2>&1 || {
        echo "error: USB controller node not found in $DTB" >&2
        exit 1
    }

    # Helper that sets dr_mode=peripheral; it runs now, after every
    # apt/dpkg operation and at boot (a kernel update restores the DTB).
    cat > /usr/local/sbin/c5-dtb-fix.sh <<'EOF'
#!/bin/sh
D='@DTB@'
N='@NODE@'
FLAG=/var/lib/c5-dtb-fix.rebooted

fdtget -p "$D" "$N" >/dev/null 2>&1 || { echo "c5-dtb-fix: DTB or node not found" >&2; exit 1; }
if [ "$(fdtget -t s "$D" "$N" dr_mode 2>/dev/null)" != peripheral ]; then
    mkdir -p /var/backups/c5-dtb &&
    cp -p "$D" "/var/backups/c5-dtb/$(date +%Y%m%d-%H%M%S).dtb" || exit 1
    fdtput -t s "$D" "$N" dr_mode peripheral || exit 1
    sync
    echo "c5-dtb-fix: DTB fixed"
fi
[ "$(fdtget -t s "$D" "$N" dr_mode)" = peripheral ] || { echo "c5-dtb-fix: verification failed" >&2; exit 1; }
[ "$1" = boot ] || exit 0

if [ "$(tr -d '\0' 2>/dev/null < "/proc/device-tree$N/dr_mode")" = peripheral ]; then
    rm -f "$FLAG"
    exit 0
fi
# Reboot only once, to avoid a boot loop.
[ -e "$FLAG" ] && { echo "c5-dtb-fix: already rebooted once, giving up" >&2; exit 1; }
touch "$FLAG" && sync && systemctl reboot
EOF
    sed -i "s|@DTB@|$DTB|; s|@NODE@|$NODE|" /usr/local/sbin/c5-dtb-fix.sh
    chmod 755 /usr/local/sbin/c5-dtb-fix.sh

    /usr/local/sbin/c5-dtb-fix.sh

    cat > /etc/systemd/system/c5-dtb-fix.service <<'EOF'
[Unit]
Description=DTB fix for the C5 USB gadget
Before=c5-tunnel-gadget.service klipper.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/c5-dtb-fix.sh boot

[Install]
WantedBy=multi-user.target
EOF

    echo 'DPkg::Post-Invoke { "[ ! -x /usr/local/sbin/c5-dtb-fix.sh ] || /usr/local/sbin/c5-dtb-fix.sh || true"; };' \
        > /etc/apt/apt.conf.d/99-c5-dtb-fix

    systemctl daemon-reload
    systemctl enable c5-dtb-fix.service

    echo "configured Orange Pi Zero 3W USB controller for peripheral mode in $DTB"

else
    echo "no board-specific USB peripheral configuration available."
    echo "Ensure the USB device controller is configured manually."
fi

ensure_line /etc/modules libcomposite

# Prepare the gadget script.
GADGET_SOURCE=c5-tunnel-gadget.sh
GADGET_INSTALL=/usr/local/sbin/c5-tunnel-gadget.sh

if [ "$BOARD" = "orangepi-zero3w" ]; then
    # Patch a temporary copy, leaving the repository source unchanged.
    GADGET_TMP=$(mktemp)
    trap 'rm -f "$GADGET_TMP"' EXIT HUP INT TERM

    cp "$GADGET_SOURCE" "$GADGET_TMP"

    # Select the known-working UDC on Orange Pi Zero 3W.
    sed -i '/^if \[ -n "\$C5_TUNNEL_UDC" \]; then$/,/^fi$/c\
if tr "\\000" "\\n" < /proc/device-tree/compatible 2>/dev/null |\
        grep -qx "xunlong,orangepi-zero3w"; then\
    UDCS=6a00000.xhci2-controller\
elif [ -n "$C5_TUNNEL_UDC" ]; then\
    UDCS=$C5_TUNNEL_UDC\
elif [ -r "$UDC_FILE" ]; then\
    UDCS=$(cat "$UDC_FILE")\
else\
    UDCS=$(ls /sys/class/udc 2>/dev/null || true)\
fi' "$GADGET_TMP"

    # The compatible string may differ between images: force the UDC.
    sed -i 's/grep -qx "xunlong,orangepi-zero3w"; then$/grep -q "sun60i\\|orangepi-zero3w"; then/' "$GADGET_TMP"
    # Older gadget layout, with a single "udc=..." line.
    grep -q '6a00000\.xhci2-controller' "$GADGET_TMP" ||
        sed -i 's/^\([[:space:]]*\)udc=.*/\1udc=6a00000.xhci2-controller/' "$GADGET_TMP"

    grep -q '6a00000\.xhci2-controller' "$GADGET_TMP" || {
        echo "error: could not set the UDC in $GADGET_SOURCE" >&2
        exit 1
    }

    install -m 755 "$GADGET_TMP" "$GADGET_INSTALL"
    rm -f "$GADGET_TMP"
    trap - EXIT HUP INT TERM
    echo "installed gadget with Orange Pi Zero 3W UDC selection"

else
    install -m 755 "$GADGET_SOURCE" "$GADGET_INSTALL"
    echo "installed standard gadget script"
fi

install -m 644 c5-tunnel-gadget.service /etc/systemd/system/c5-tunnel-gadget.service
install -d /etc/systemd/system/klipper.service.d
install -m 644 klipper-c5-tunnel.conf /etc/systemd/system/klipper.service.d/c5-tunnel.conf

systemctl daemon-reload
systemctl enable c5-tunnel-gadget.service

if [ "$BOARD" = orangepi-zero3w ] &&
        [ "$(tr -d '\0' 2>/dev/null < "/proc/device-tree$NODE/dr_mode")" != peripheral ]; then
    echo "reboot required; then check: ls -l /dev/ttyGS*"
elif [ -n "$(ls /sys/class/udc 2>/dev/null)" ]; then
    systemctl start c5-tunnel-gadget.service
    ls -l /dev/ttyGS*
else
    echo "reboot required (no UDC yet); then check: ls -l /dev/ttyGS*"
fi