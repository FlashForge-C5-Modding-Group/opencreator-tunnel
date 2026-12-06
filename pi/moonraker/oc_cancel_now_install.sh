#!/bin/sh
# Cancel-during-print-start installer for the Creator 5: works in SoC mode
# (run as root on the printer) and in Tunneled mode (run as your normal user
# on the SBC). Safe to re-run: links are overwritten, config sections are
# added only if missing.  Run:  sh oc_cancel_now_install.sh
# Any path can be overridden with an environment variable (see below).
set -u
HERE=$(cd "$(dirname "$0")" && pwd)

if [ -d /usr/data/opencreator/klipper ]; then
  MODE=soc
  D_DEST=/usr/data/opencreator/moonraker
  D_EXTRAS=/usr/data/opencreator/klipper/klipper/klippy/extras
  D_COMP=/usr/prog/moonraker/moonraker/moonraker/components
  D_CFG=/usr/data/opencreator/klipper/config
else
  MODE=tunneled
  D_DEST=$HOME/opencreator-tunnel/pi/moonraker
  D_EXTRAS=$HOME/klipper/klippy/extras
  D_COMP=$HOME/moonraker/moonraker/components
  D_CFG=$HOME/printer_data/config
fi
DEST=${DEST:-$D_DEST}
KLIPPER_EXTRAS=${KLIPPER_EXTRAS:-$D_EXTRAS}
MOONRAKER_COMPONENTS=${MOONRAKER_COMPONENTS:-$D_COMP}
KLIPPER_CFG_DIR=${KLIPPER_CFG_DIR:-$D_CFG}

say() { echo "[oc-cancel-now] $*"; }
die() { echo "[oc-cancel-now] ERROR: $*" >&2; exit 1; }

say "mode: $MODE"
if [ "$MODE" = tunneled ] && [ "$(id -u)" = 0 ]; then
  die "in Tunneled mode run this as your normal user (not root / sudo)"
fi
[ -d "$KLIPPER_EXTRAS" ] || die "Klipper extras folder not found: $KLIPPER_EXTRAS"
[ -d "$MOONRAKER_COMPONENTS" ] || die "Moonraker components folder not found: $MOONRAKER_COMPONENTS"
[ -d "$KLIPPER_CFG_DIR" ] || die "Klipper config folder not found: $KLIPPER_CFG_DIR"

# --- 1. files live in $DEST (next to the original Moonraker component) ----
mkdir -p "$DEST" || die "cannot create $DEST"
if [ "$HERE" != "$DEST" ]; then
  cp -f "$HERE/oc_cancel_now.py" "$HERE/opencreator_cancel.py" "$HERE/oc_cancel_now_install.sh" "$DEST/" || die "copy failed"
fi
say "files in $DEST"

# --- 2. links (overwritten if present) ------------------------------------
ln -sf "$DEST/oc_cancel_now.py" "$KLIPPER_EXTRAS/oc_cancel_now.py" || die "link 1 failed"
say "link: $KLIPPER_EXTRAS/oc_cancel_now.py"
# a real file (not a link) already there: keep a backup once
T="$MOONRAKER_COMPONENTS/opencreator_cancel.py"
if [ -f "$T" ] && [ ! -L "$T" ] && [ ! -e "$T.orig" ]; then cp "$T" "$T.orig"; say "backup: $T.orig"; fi
ln -sf "$DEST/opencreator_cancel.py" "$T" || die "link 2 failed"
say "link: $T"
rm -f "$MOONRAKER_COMPONENTS/__pycache__/opencreator_cancel.cpython-"*.pyc
rm -f "$KLIPPER_EXTRAS/__pycache__/oc_cancel_now.cpython-"*.pyc

# keep the Klipper git repo clean for Moonraker's update manager
KDIR=$(dirname "$(dirname "$KLIPPER_EXTRAS")")
if [ -d "$KDIR/.git" ] && command -v git >/dev/null 2>&1; then
  EX=$(git -C "$KDIR" rev-parse --git-path info/exclude 2>/dev/null)
  case "$EX" in /*) ;; *) EX="$KDIR/$EX" ;; esac
  if [ -n "$EX" ] && ! grep -qs '^klippy/extras/oc_cancel_now.py$' "$EX"; then
    mkdir -p "$(dirname "$EX")" && echo 'klippy/extras/oc_cancel_now.py' >> "$EX" && say "git: link hidden from $KDIR status"
  fi
fi

# --- 3. Klipper section [oc_cancel_now] -----------------------------------
if grep -rqs '^\[oc_cancel_now\]' "$KLIPPER_CFG_DIR" --include='*.cfg'; then
  say "Klipper: [oc_cancel_now] already present, left as is"
else
  K=
  for f in printer.base.cfg printer.my.macro.cfg; do
    [ -f "$KLIPPER_CFG_DIR/$f" ] && { K="$KLIPPER_CFG_DIR/$f"; break; }
  done
  [ -n "$K" ] || die "no printer.base.cfg or printer.my.macro.cfg in $KLIPPER_CFG_DIR; add [oc_cancel_now] to your Klipper config by hand"
  printf '\n[oc_cancel_now]\n' >> "$K" || die "cannot write $K"
  say "Klipper: added [oc_cancel_now] to $K"
fi

# --- 4. Moonraker section [opencreator_cancel] ----------------------------
M=${MOONRAKER_CONF:-}
if [ -z "$M" ]; then
  M=$(ps 2>/dev/null | grep '[m]oonraker' | sed -n 's/.* -c \([^ ]*\).*/\1/p' | head -n1)
fi
if [ -z "$M" ] || [ ! -f "$M" ]; then
  for f in "$KLIPPER_CFG_DIR/moonraker.conf" "$HOME/printer_data/config/moonraker.conf" /usr/data/config/moonraker.conf; do
    [ -f "$f" ] && { M="$f"; break; }
  done
fi
[ -f "$M" ] || die "moonraker.conf not found; add [opencreator_cancel] by hand (or run MOONRAKER_CONF=/path sh oc_cancel_now_install.sh)"
MD=$(dirname "$M")
if grep -rqs '^\[opencreator_cancel\]' "$MD" --include='*.conf'; then
  say "Moonraker: [opencreator_cancel] already present, left as is"
else
  printf '\n[opencreator_cancel]\n' >> "$M" || die "cannot write $M"
  say "Moonraker: added [opencreator_cancel] to $M"
fi

if [ "$MODE" = tunneled ]; then
  say "DONE. Now run: sudo systemctl restart moonraker klipper"
else
  say "DONE. Now restart Klipper and Moonraker (or reboot the printer)."
fi
