#!/usr/bin/env python3
"""OpenCreator Updater for a tunnel SBC: merges pi/config template updates into
printer_data/config, then pulls Klipper. The work is in opencreator_updater.py,
shared with the printer SoC (opencreator-fs keeps the original); see README.md
("OpenCreator Updater")."""
import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import opencreator_updater  # noqa: E402

PI = pathlib.Path(__file__).resolve().parents[1]
SETUP = PI / "plugin-manager" / "install.sh"


def setup_plugins():
    """Give SBCs installed before plugins worked here oc-plugin and its services, and keep
    them current. Never stops the update."""
    env = dict(os.environ)
    config = env.get("OC_UPDATER_CONFIG_DIR")
    if config:
        env.setdefault("OC_CONFIG_DIR", config)
    if env.get("OC_UPDATER_KLIPPER_DIR"):
        env.setdefault("OC_KLIPPER_DIR", env["OC_UPDATER_KLIPPER_DIR"])
    try:
        subprocess.run(["sh", str(SETUP), "--auto"], env=env, stdin=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        print("opencreator updater: plugins not set up: %s" % e, file=sys.stderr)


def sort_macros():
    """OpenCreator's macros in categories in Fluidd and Mainsail, also the ones an update adds."""
    try:
        subprocess.run([sys.executable, str(PI / "fluidd" / "fluidd_macros.py"),
                        "http://127.0.0.1:7125/server/database/item", str(PI / "fluidd" / "macros.json")],
                       stdin=subprocess.DEVNULL, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        print("opencreator updater: macros not sorted: %s" % e, file=sys.stderr)


if __name__ == "__main__":
    # with arguments it's a test run or a forced config, not the update itself
    if not sys.argv[1:]:
        setup_plugins()
    code = opencreator_updater.main(["pi"] + sys.argv[1:])
    if not sys.argv[1:]:
        sort_macros()
    sys.exit(code)
