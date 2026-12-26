#!/bin/sh
# Set up OpenCreator plugins on the SBC for this checkout: the oc-plugin
# command, linking the plugins before every Klipper and Moonraker start (the
# update manager only pulls them), and oc-plugins.service, which starts their
# background programs at boot. Safe to rerun; prints one line per change and
# restarts neither Klipper nor Moonraker. See README.md ("Plugins").
#
# --auto: run by the updater, where nobody can type a password. Without
# passwordless sudo it changes nothing and says what to run.
set -eu
AUTO=0
[ "${1:-}" != --auto ] || AUTO=1

say() { echo "opencreator-plugins: $*"; }
fail() { say "$*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || fail "run as your normal user, not root"
HERE=$(cd "$(dirname "$0")" && pwd -P)
BIN=${OC_BIN_DIR:-/usr/local/bin}/oc-plugin
UNITS=${OC_UNIT_DIR:-/etc/systemd/system}
MARK="# Written by OpenCreator's pi/plugin-manager/install.sh"

if [ -e "$BIN" ] || [ -L "$BIN" ]; then
    grep -qxF "$MARK" "$BIN" 2>/dev/null ||
        fail "$BIN is not from this installer; move it away and run: sh $HERE/install.sh"
fi
for service in klipper moonraker; do
    systemctl cat "$service.service" >/dev/null 2>&1 ||
        fail "$service.service not found (several printers on one SBC need setting up by hand)"
done

# Folders: given, else what an earlier run used, else the usual ones.
folder() {  # folder NAME DEFAULT
    eval "value=\${$1:-}"
    [ -n "$value" ] || value=$(sed -n "s/^export $1='\(.*\)'\$/\1/p" "$BIN" 2>/dev/null || true)
    echo "${value:-$2}"
}
workdir=$(systemctl show -p WorkingDirectory --value klipper.service 2>/dev/null || true)
[ -f "$workdir/klippy/klippy.py" ] || workdir=$HOME/klipper
KLIPPER=$(folder OC_KLIPPER_DIR "$workdir")
MOONRAKER=$(folder OC_MOONRAKER_DIR "$HOME/moonraker")
CONFIG=$(folder OC_CONFIG_DIR "${OC_DATA:-$HOME/printer_data}/config")
PLUGINS=$(folder OC_PLUGINS_DIR "$HOME/opencreator-plugins")
[ -d "$KLIPPER/klippy" ] || fail "Klipper not found at $KLIPPER (set OC_KLIPPER_DIR)"
[ -d "$MOONRAKER/moonraker/components" ] || fail "Moonraker not found at $MOONRAKER (set OC_MOONRAKER_DIR)"
[ -f "$CONFIG/printer.cfg" ] || fail "no printer.cfg in $CONFIG (set OC_CONFIG_DIR)"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' 0
changed=0
put() {  # put FILE DEST MODE
    if cmp -s "$1" "$2"; then return; fi
    if [ "$AUTO" = 1 ] && ! sudo -n true 2>/dev/null; then
        say "plugins aren't set up yet, and that needs your password. Run once: sh $HERE/install.sh"
        exit 0
    fi
    sudo mkdir -p "$(dirname "$2")"
    sudo install -m "$3" "$1" "$2"
    changed=1
    say "installed $2"
}

cat > "$tmp/oc-plugin" <<EOF
#!/bin/sh
$MARK
[ "\$(id -un)" = '$(id -un)' ] || { echo "oc-plugin: run it as $(id -un), without sudo" >&2; exit 1; }
export OC_HOST=sbc
export OC_PLUGINS_DIR='$PLUGINS'
export OC_KLIPPER_DIR='$KLIPPER'
export OC_CONFIG_DIR='$CONFIG'
export OC_MOONRAKER_DIR='$MOONRAKER'
exec sh '$HERE/oc-plugin' "\$@"
EOF
put "$tmp/oc-plugin" "$BIN" 755

# "-": a plugin problem never keeps Klipper or Moonraker from starting
for service in klipper moonraker; do
    printf '%s\n[Service]\nExecStartPre=-%s sync --only %s\n' "$MARK" "$BIN" "$service" > "$tmp/$service.conf"
    put "$tmp/$service.conf" "$UNITS/$service.service.d/oc-plugins.conf" 644
done

cat > "$tmp/oc-plugins.service" <<EOF
$MARK
[Unit]
Description=OpenCreator plugins' background programs
Wants=network-online.target
After=network-online.target moonraker.service

[Service]
Type=oneshot
RemainAfterExit=yes
User=$(id -un)
ExecStart=$BIN boot
ExecStop=$BIN stop

[Install]
WantedBy=multi-user.target
EOF
put "$tmp/oc-plugins.service" "$UNITS/oc-plugins.service" 644

# The includes and the OC_PLUGINS dialog; both services read them at their next start
"$BIN" sync || say "some plugins couldn't be linked, see above"
if [ "$changed" = 1 ]; then
    sudo systemctl daemon-reload
    sudo systemctl enable oc-plugins.service
    sudo systemctl start --no-block oc-plugins.service
    say "ready: oc-plugin search lists the plugins. Restart Klipper and Moonraker once when nothing is printing"
fi
