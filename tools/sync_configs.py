#!/usr/bin/env python3
"""Regenerate the tunnel configs from opencreator-fs.

opencreator-fs (the printer SoC install) is the source of truth for every
shared config template. This script derives opencreator-tunnel's pi/config
from it, applying only the differences a tunnel SBC needs: local paths,
gadget serial ports, the remote beeper, the host temperature sensor, the
first-time setup wording (an SBC can't read the printer's calibration files),
and dropping SoC-only files. It also syncs the updater, the plugin manager,
Moonraker helpers and Fluidd macro layout that the configs call.

Run it from an opencreator-tunnel checkout next to opencreator-fs:

    python3 tools/sync_configs.py
    python3 tools/sync_configs.py --check    # exit 1 if anything differs

tests/test_config_sync.py runs --check, so the two repos can't drift without
a test failing. The GitHub Actions workflow in .github/workflows/sync-configs.yml
runs this hourly against opencreator-fs and commits the result.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OVERLAY = Path(__file__).resolve().parent / "config_overlay"
DEFAULT_FS = REPO.parent / "opencreator-fs"
TUNNEL_CONFIG = REPO / "pi" / "config"

# Files and folders in opencreator-fs's config tree that only make sense on
# the printer's own Linux board.
EXCLUDED_FILES = {
    "moonraker.conf",             # the SBC installer writes its own
    "camera.conf",                # printer camera streamer
    "grumpyscreen.cfg",           # printer touchscreen settings
    "updates.conf",               # the SoC updater's mode file
    "printer.dryer.cfg",          # VDS dryer on the SoC's /dev/ttyS3
}
EXCLUDED_PREFIXES = (".theme/",)
# Files in opencreator-tunnel/pi/config that are not templates from
# opencreator-fs and must never be removed as stale.
TUNNEL_ONLY_PREFIXES = ("firmwareRes/",)

# Extra files the tunnel configs invoke or ship: fs path -> tunnel path.
EXTRA_FILES = (
    ("fs/usr/data/opencreator/startup/opencreator_updater.py",
     "pi/opencreator-updater/opencreator_updater.py"),
    ("fs/usr/data/opencreator/moonraker/shaper_graph.py",
     "pi/moonraker/shaper_graph.py"),
    ("fs/usr/data/opencreator/moonraker/vfa_graph.py",
     "pi/moonraker/vfa_graph.py"),
    ("fs/usr/data/opencreator/moonraker/opencreator_3mf.py",
     "pi/moonraker/opencreator_3mf.py"),
    ("fs/usr/data/opencreator/moonraker/opencreator_history.py",
     "pi/moonraker/opencreator_history.py"),
    ("fs/usr/data/opencreator/moonraker/opencreator_cancel.py",
     "pi/moonraker/opencreator_cancel.py"),
    ("fs/usr/data/opencreator/fluidd/macros.json",
     "pi/fluidd/macros.json"),
    ("fs/usr/data/opencreator/fluidd/fluidd_macros.py",
     "pi/fluidd/fluidd_macros.py"),
    ("fs/usr/data/opencreator/plugin-manager/oc-plugin",
     "pi/plugin-manager/oc-plugin"),
    ("fs/usr/data/opencreator/plugin-manager/oc_plugin.py",
     "pi/plugin-manager/oc_plugin.py"),
    ("fs/usr/data/opencreator/plugin-manager/oc_plugin_menu.py",
     "pi/plugin-manager/oc_plugin_menu.py"),
    ("fs/usr/data/opencreator/plugin-manager/oc_link.py",
     "pi/plugin-manager/oc_link.py"),
    ("fs/usr/data/opencreator/plugin-manager/oc_serve.py",
     "pi/plugin-manager/oc_serve.py"),
    ("fs/usr/data/opencreator/plugin-manager/oc_config.py",
     "pi/plugin-manager/oc_config.py"),
    ("fs/usr/data/opencreator/plugin-manager/oc_commands.py",
     "pi/plugin-manager/oc_commands.py"),
    ("fs/usr/data/opencreator/plugin-manager/oc_pair.py",
     "pi/plugin-manager/oc_pair.py"),
    ("fs/usr/data/opencreator/plugin-manager/catalog.json",
     "pi/plugin-manager/catalog.json"),
)

# Mechanical path changes: the printer's paths -> the SBC's paths.
PATH_REPLACEMENTS = (
    ("/usr/data/opencreator/klipper/config", "~/printer_data/config"),
    ("/usr/data/firmwareRes/config/", "~/printer_data/config/firmwareRes/"),
    ("/usr/data/power_loss_recovery.json", "~/printer_data/power_loss_recovery.json"),
    ("/usr/data/gcodes", "~/printer_data/gcodes"),
    ("/usr/data/opencreator/klipper/klippy-env/bin/python", "$HOME/klippy-env/bin/python"),
    ("/usr/data/opencreator/moonraker/", "$HOME/opencreator-tunnel/pi/moonraker/"),
)

# The printer's four MCU UARTs are the gadget's ttyGS0-3 on the SBC.
SERIAL_REPLACEMENTS = (
    ("serial: /dev/ttyS5\n", "serial: /dev/ttyGS2\n"),   # eboard
    ("serial: /dev/ttyS2\n", "serial: /dev/ttyGS0\n"),   # mainBoardGD
    ("serial: /dev/ttyS4\n", "serial: /dev/ttyGS1\n"),   # eheaterboard
    ("serial: /dev/ttyS7\n", "serial: /dev/ttyGS3\n"),   # levelboard
)


class SyncError(Exception):
    pass


def read_text(path: Path) -> str:
    with open(path, encoding="utf-8", newline=None) as f:
        return f.read().replace("\r\n", "\n").replace("\r", "\n")


def overlay(name: str) -> str:
    return read_text(OVERLAY / name)


def swap(text: str, old: str, new: str, where: str) -> str:
    count = text.count(old)
    if count != 1:
        raise SyncError("%s: expected %r once, found %d" % (where, old[:80], count))
    return text.replace(old, new, 1)


def replace_section(text: str, header: str, new: str, where: str,
                    must_contain: str = "") -> str:
    pattern = re.compile(r"^" + re.escape(header) + r"[ \t]*\n", re.M)
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        raise SyncError("%s: expected section %s once, found %d"
                        % (where, header, len(matches)))
    start = matches[0].start()
    rest = text[matches[0].end():]
    nxt = re.search(r"^\[", rest, re.M)
    end = matches[0].end() + nxt.start() if nxt else len(text)
    chunk = text[start:end]
    if must_contain and must_contain not in chunk:
        raise SyncError("%s: section %s no longer contains %r"
                        % (where, header, must_contain))
    return text[:start] + new + text[end:]


def drop_before(text: str, start_anchor: str, keep_header: str, where: str) -> str:
    if text.count(start_anchor) != 1 or text.count(keep_header) != 1:
        raise SyncError("%s: update block anchors not found once" % where)
    start = text.index(start_anchor)
    end = text.index(keep_header)
    if end < start or "oc_update" not in text[start:end]:
        raise SyncError("%s: unexpected update block layout" % where)
    return text[:start] + text[end:]


def transform(rel: str, text: str) -> str:
    where = rel
    for old, new in PATH_REPLACEMENTS:
        text = text.replace(old, new)

    if rel == "printer.base.cfg":
        for old, new in SERIAL_REPLACEMENTS:
            text = swap(text, old, new, where)
        text = replace_section(
            text, "[creator5_beeper]",
            overlay("printer.base.cfg.creator5_beeper.txt"), where,
            must_contain="channel: pc12")
        text = replace_section(text, "[c5_mcu_flash]", "", where,
                               must_contain="C5_MCU_BOOTLOADER")
    elif rel == "printer.macro.cfg":
        text = drop_before(
            text,
            "# Install the OpenCreator update Moonraker downloaded, while idle.",
            "[gcode_macro DOCK_EXISTING_TOOL]", where)
        text = swap(text, "shaper_graph.py --out-dir",
                    "shaper_graph.py --klippy $HOME/klipper/klippy --out-dir",
                    where)
    elif rel == "printer.misc.cfg":
        text = replace_section(
            text, "[gcode_macro _OC_FIRST_SETUP]",
            overlay("printer.misc.cfg.first_setup.txt"), where,
            must_contain="previous settings have been imported")
    elif rel == "printer.override.cfg":
        text = text.rstrip("\n") + "\n" + overlay(
            "printer.override.cfg.host_sensor.txt")
    elif rel == "printer.motor.cfg":
        anchor = "    # UPDATE_DELAYED_GCODE ID=LOW_VREF DURATION=0.5\n"
        if anchor + "    M400\n" not in text:
            text = swap(text, anchor, anchor + "    M400\n", where)
    return text


def is_excluded(rel: str) -> bool:
    return rel in EXCLUDED_FILES or rel.startswith(EXCLUDED_PREFIXES)


def collect(fs: Path) -> dict:
    """Tunnel repo relative path -> bytes the file should contain."""
    fs_config = fs / "fs" / "usr" / "data" / "config"
    if not fs_config.is_dir():
        raise SyncError("no config folder at %s" % fs_config)
    out = {}
    for path in sorted(fs_config.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(fs_config).as_posix()
        if is_excluded(rel):
            continue
        out["pi/config/" + rel] = transform(rel, read_text(path)).encode("utf-8")
    for fs_rel, tunnel_rel in EXTRA_FILES:
        src = fs / fs_rel
        if not src.is_file():
            raise SyncError("missing %s" % src)
        out[tunnel_rel] = read_text(src).encode("utf-8")
    return out


def managed_config_files(config_dir: Path):
    for path in sorted(config_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(config_dir).as_posix()
        if rel.startswith(TUNNEL_ONLY_PREFIXES):
            continue
        yield rel, path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("fs", nargs="?", type=Path, default=DEFAULT_FS,
                    help="path to an opencreator-fs checkout (default: %s)" % DEFAULT_FS)
    ap.add_argument("--check", action="store_true",
                    help="report differences and exit 1 instead of writing")
    a = ap.parse_args(argv)
    try:
        desired = collect(a.fs.resolve())
    except (SyncError, OSError) as e:
        print("sync_configs: %s" % e, file=sys.stderr)
        return 2

    changed, missing, stale = [], [], []
    for rel, data in desired.items():
        path = REPO / rel
        if not path.is_file():
            missing.append(rel)
        elif path.read_bytes() != data:
            changed.append(rel)
    config_dir = REPO / "pi" / "config"
    for rel, path in managed_config_files(config_dir):
        if "pi/config/" + rel not in desired:
            stale.append("pi/config/" + rel)

    if a.check:
        for rel in missing:
            print("missing: %s" % rel)
        for rel in changed:
            print("differs: %s" % rel)
        for rel in stale:
            print("stale: %s" % rel)
        if missing or changed or stale:
            print("sync_configs: %d missing, %d differ, %d stale; run "
                  "python3 tools/sync_configs.py" % (len(missing), len(changed), len(stale)))
            return 1
        print("sync_configs: %d files in sync" % len(desired))
        return 0

    for rel in missing + changed:
        path = REPO / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(desired[rel])
    for rel in stale:
        (REPO / rel).unlink()
    for rel in changed + missing:
        print("wrote %s" % rel)
    for rel in stale:
        print("removed %s" % rel)
    print("sync_configs: %d written, %d removed, %d already current"
          % (len(missing) + len(changed), len(stale),
             len(desired) - len(missing) - len(changed)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
