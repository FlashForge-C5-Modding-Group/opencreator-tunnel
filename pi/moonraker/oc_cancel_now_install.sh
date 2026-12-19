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
MY_CFG="$KLIPPER_CFG_DIR/my-printer.cfg"
PRINTER_CFG="$KLIPPER_CFG_DIR/printer.cfg"

[ -f "$PRINTER_CFG" ] || die "printer.cfg not found: $PRINTER_CFG"
touch "$MY_CFG" || die "cannot create $MY_CFG"

python3 - "$KLIPPER_CFG_DIR" <<'PYCONFIG'
from pathlib import Path
import re
import sys

config = Path(sys.argv[1])
target = config / "my-printer.cfg"
printer = config / "printer.cfg"
legacy_files = [
    config / "printer.base.cfg",
    config / "printer.my.macro.cfg",
]

header = re.compile(r"^\s*\[oc_cancel_now\]\s*(?:#.*)?$", re.I)
section_header = re.compile(r"^\s*\[[^]]+\]")

def split_sections(text):
    lines = text.splitlines(keepends=True)
    blocks = []
    current = []
    for line in lines:
        if section_header.match(line):
            if current:
                blocks.append(current)
            current = [line]
        elif current:
            current.append(line)
        else:
            blocks.append([line])
    if current:
        blocks.append(current)
    return blocks

def is_owned(block):
    return bool(block and header.match(block[0].rstrip("\r\n")))

target_blocks = split_sections(target.read_text())
owned_target = [b for b in target_blocks if is_owned(b)]

legacy_blocks = []
for path in legacy_files:
    if path.exists():
        for block in split_sections(path.read_text()):
            if is_owned(block):
                legacy_blocks.append(block)

if not owned_target:
    if legacy_blocks:
        target_blocks.append(legacy_blocks[0])
    else:
        target_blocks.append(["\n", "[oc_cancel_now]\n"])
    target.write_text("".join(
        line for block in target_blocks for line in block
    ))

for path in legacy_files:
    if path.exists():
        blocks = split_sections(path.read_text())
        cleaned = [b for b in blocks if not is_owned(b)]
        path.write_text("".join(
            line for block in cleaned for line in block
        ))

lines = printer.read_text().splitlines(keepends=True)
include = "[include my-printer.cfg]"
lines = [line for line in lines if line.strip() != include]

save_index = next(
    (i for i, line in enumerate(lines) if "SAVE_CONFIG" in line),
    None,
)
entry = include + "\n"

if save_index is None:
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(entry)
else:
    lines.insert(save_index, entry)

printer.write_text("".join(lines))
print("[OK] [oc_cancel_now] migrated to my-printer.cfg")
print("[OK] Legacy sections removed")
print("[OK] Shared include ensured in printer.cfg")
PYCONFIG
[ "$?" -eq 0 ] || die "Klipper config migration failed"
say "Klipper: configuration migrated to my-printer.cfg"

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
