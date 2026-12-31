# What makes a printer and its SBC one machine, once they are linked (oc_link.py runs all of it):
#   - the printer's touchscreen shows the machine Klipper runs on
#   - the printer's camera is in the SBC's web page
#   - an update of the SBC updates the printer too
#   - Klipper can move from one to the other (oc-switchhost, the switchhost macro)
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import json
import os
import re
import signal
import subprocess
import threading
import time

import oc_config

ROOT = os.environ.get("OC_ROOT", "")            # for the tests: in front of the printer's own paths
TUNNELED = ROOT + "/usr/data/opencreator/tunneled/tunneled.sh"
OC_TUNNELED = ROOT + "/usr/data/opencreator/tunneled/oc-tunneled"
INSTALL_STATE = ROOT + "/usr/data/opencreator/install.json"
SCREEN_DIRS = ROOT + "/usr/data"
STOCK_TOTALS = ROOT + "/usr/data/firmwareRes/config/total.json"
CAMERA_PORT = 8080
UPDATE_TIMEOUT = 1800
TRY_AGAIN = 6 * 3600        # an update of the printer that didn't work


class PairError(Exception):
    pass


def _state(p, name):
    try:
        with open(os.path.join(p.plugins, name)) as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(p, name, state):
    oc_config._write(os.path.join(p.plugins, name), json.dumps(state))


# ---- the printer's touchscreen -------------------------------------------------------

def _set_host(text, old, new):
    """The [moonraker] host of a screen's config, when it is one of old."""
    section, out, changed = "", [], False
    for line in text.splitlines(True):
        head = re.match(r"\[([^\]]+)\]", line)
        section = head.group(1).strip() if head else section
        found = re.match(r"(\s*host\s*[:=][ \t]*)([^\s#]*)(.*)$", line, re.S) if section == "moonraker" else None
        if found and found.group(2) in old and found.group(2) != new:
            line, changed = found.group(1) + new + found.group(3), True
        out.append(line)
    return "".join(out), changed


def _restart_screens():
    """Their startup loops start them again."""
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if os.path.basename(os.readlink("/proc/%s/exe" % pid)) in ("happyscreen", "grumpyscreen"):
                os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass


def point_screens(p, address, restart=True):
    """HappyScreen and GrumpyScreen to the Moonraker at address. An address the owner typed stays."""
    last = _state(p, ".screen-host.json").get("host")
    ours = {"127.0.0.1", "localhost", "", last} if address != "127.0.0.1" else {last}
    changed = False
    for name in ("happyscreen", "grumpyscreen"):
        for path in (os.path.join(SCREEN_DIRS, name, name + ".cfg"), os.path.join(p.config, name + ".cfg")):
            try:
                text, new = _set_host(oc_config._read(path), ours, address)
            except OSError:
                continue
            if new:
                oc_config._write(path, text)
                changed = True
    if changed or (address != last and address != "127.0.0.1"):
        _save(p, ".screen-host.json", {"host": address})
    if changed and restart:
        print("touchscreen set to %s" % address)
        _restart_screens()
    return changed


# ---- the printer's camera -----------------------------------------------------------

def _post(p, path, data, timeout=10):
    import urllib.request
    req = urllib.request.Request(p.url + path, json.dumps(data).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["result"]


def _camera_answers(address):
    import urllib.request
    try:
        with urllib.request.urlopen("http://%s:%d/?action=snapshot" % (address, CAMERA_PORT), timeout=8) as r:
            return r.read(2) == b"\xff\xd8"
    except (OSError, ValueError):
        return False


def add_camera(p, oc, address):
    """The printer's camera in the SBC's web page. Added once: one the owner removed or changed stays so."""
    known = _state(p, ".printer-camera.json")
    stream = "http://%s:%d/?action=stream" % (address, CAMERA_PORT)
    if known.get("stream") == stream or known.get("done"):
        return
    cameras = oc._api(p, "/server/webcams/list")["result"]["webcams"]
    camera = {"stream_url": stream, "snapshot_url": stream.replace("stream", "snapshot")}
    if known.get("uid"):
        mine = next((c for c in cameras if c.get("uid") == known["uid"]), None)
        if mine is None or mine.get("stream_url") != known["stream"]:
            _save(p, ".printer-camera.json", {"done": True})
            return
        _post(p, "/server/webcams/item", dict(camera, uid=known["uid"]))     # the printer has a new address
        _save(p, ".printer-camera.json", {"uid": known["uid"], "stream": stream})
        return
    if any("%s:%d" % (address, CAMERA_PORT) in str(c.get("stream_url")) for c in cameras):
        _save(p, ".printer-camera.json", {"done": True})
        return
    if not _camera_answers(address):
        return
    names = {c.get("name") for c in cameras}
    name = next(n for n in ["Printer"] + ["Printer %d" % i for i in range(2, 99)] if n not in names)
    added = _post(p, "/server/webcams/item", dict(camera, name=name, service="uv4l-mjpeg", aspect_ratio="16:9",
                                                   target_fps=30, target_fps_idle=5))["webcam"]
    _save(p, ".printer-camera.json", {"uid": added.get("uid"), "stream": stream})
    print("added the printer's camera to the web page")


# ---- updating the printer with the SBC ------------------------------------------------

class PrinterUpdate:
    """On the printer: oc-tunneled, one at a time, in the background."""

    def __init__(self, p, running):
        self.p, self.running = p, running       # the link's server doesn't restart while it holds this lock

    def start(self, commit):
        if not os.path.isfile(OC_TUNNELED):
            return 404, {"error": "not found"}
        if not self.running.acquire(False):
            return 409, {"error": "another command from the other machine is still running there"}
        _save(self.p, ".update.json", {})
        threading.Thread(target=self._run, args=(commit,), daemon=True).start()
        return 200, {"running": True}

    def _run(self, commit):
        code, output = 1, ""
        try:
            # After everything else on the printer's slow processor, the tunnel first of all
            r = subprocess.run(["nice", "-n", "19", "sh", OC_TUNNELED], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, universal_newlines=True, timeout=UPDATE_TIMEOUT)
            code, output = r.returncode, r.stdout
        except (OSError, subprocess.SubprocessError) as e:
            output = str(e)
        finally:
            _save(self.p, ".update.json", {
                "for": commit, "code": code, "output": output[-4000:],
                "power": "switch the printer off and on" in output,
                "reboot": "reboot the printer" in output})
            self.running.release()

    def state(self):
        return dict(_state(self.p, ".update.json"), running=self.running.locked())


def own_commit():
    """The commit of the opencreator-tunnel checkout this file is in, on the SBC."""
    try:
        return subprocess.run(["git", "-C", os.path.dirname(os.path.abspath(__file__)), "rev-parse", "HEAD"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True,
                              timeout=20).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def update_printer(p, oc, call, commit):
    """On the SBC, every minute: has the printer had what this SBC was updated to?"""
    state = _state(p, ".printer-update.json")
    if not commit or state.get("done") == commit:
        return
    if state.get("failed") == commit and time.time() < state.get("again", 0):
        return
    there = call("GET", "/link/update")
    if there.get("running"):
        return
    if state.get("asked") != commit or there.get("for") != commit:
        if oc.print_state(p) in ("printing", "paused"):
            return
        call("POST", "/link/update", {"for": commit})
        _save(p, ".printer-update.json", {"asked": commit})
        return
    if there.get("code"):
        why = [line for line in there.get("output", "").splitlines() if line.strip()][-1:] or ["no reason given"]
        _save(p, ".printer-update.json", {"failed": commit, "again": time.time() + TRY_AGAIN})
        oc.say(p, "The printer itself couldn't be updated: %s" % why[0].replace('"', "'"))
        return
    _save(p, ".printer-update.json", {"done": commit})
    if there.get("power"):
        oc.say(p, "The printer was updated too. Its boards have new firmware waiting: switch the printer off and on "
                  "when nothing is printing.")
    elif there.get("reboot"):
        oc.say(p, "The printer was updated too. Restart it when nothing is printing to finish the update.")


def restart_needed():
    """On the printer: "power" when its boards have firmware waiting, "reboot" after an update of
    its own files, or None."""
    if os.path.exists(ROOT + "/usr/data/opencreator/mcu-flash-pending/flash.sh"):
        return "power"
    try:
        with open(ROOT + "/usr/data/opencreator/plugins/.restart.json") as f, \
                open("/proc/sys/kernel/random/boot_id") as boot:
            state = json.load(f)
            return "reboot" if "reboot" in state and state["boot"] == boot.read().strip() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def stock_totals():
    """What FlashForge's firmware printed on this printer: [minutes, mm of filament], or None."""
    try:
        totals = json.JSONDecoder().raw_decode(oc_config._read(STOCK_TOTALS).lstrip())[0]     # a comment follows
        return [int(totals["printTotalTime"]), int(totals["printTotalFilament"])]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def note_printer(p, there):
    """On the SBC: what the printer said, for the warning in the web page (oc_plugin_menu.py)."""
    need = {"need": there.get("restart")}
    if _state(p, ".printer-restart.json") != need:
        _save(p, ".printer-restart.json", need)


# ---- moving Klipper --------------------------------------------------------------------

def _need(paths):
    return [path for path in paths if not os.path.exists(ROOT + path)]


def why_not_printer():
    """Why Klipper can't run on the printer itself, or None."""
    missing = _need(("/usr/data/opencreator/klipper/klipper/klippy/klippy.py",
                     "/usr/data/opencreator/klipper/klippy-env/bin/python",
                     "/usr/data/opencreator/klipper/config/printer.cfg",
                     "/usr/prog/moonraker/moonraker-env/bin/python"))
    if missing:
        return ("the printer has no Klipper of its own yet. Install OpenCreator once with \"On printer SoC\"; "
                "after that this works both ways")
    return None


def gadget():
    """The serial number of the SBC on the printer's USB port, None when it isn't there."""
    root = os.environ.get("OC_USB_DEVICES", "/sys/bus/usb/devices")
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return None
    for name in names:
        try:
            ids = [oc_config._read(os.path.join(root, name, f)).strip() for f in ("idVendor", "idProduct", "manufacturer")]
            if ids == ["1d6b", "0104", "c5-tunnel"]:
                return oc_config._read(os.path.join(root, name, "serial")).strip()
        except OSError:
            continue
    return None


def has_bridge():
    return not _need(("/usr/prog/c5-tunnel-socat/c5_socat.py", "/usr/prog/c5-tunnel-socat/identify_monitor"))


def why_not_sbc(status):
    """Why Klipper can't run on the SBC, or None. status() asks the SBC over the link."""
    if not has_bridge():
        return "the printer has no tunnel yet. Install OpenCreator once with \"Tunneled\"; after that this works both ways"
    if gadget() is None:
        return "the SBC isn't on the printer's USB port. Is it on, and is the cable in?"
    try:
        status()
    except Exception as e:
        return "the SBC doesn't answer: %s" % e
    return None


def _record_mode(mode):
    try:
        text = oc_config._read(INSTALL_STATE)
        oc_config._write(INSTALL_STATE, re.sub(r'("mode"\s*:\s*)"[^"]*"', r'\1"%s"' % mode, text))
    except OSError:
        pass


def reboot():
    subprocess.Popen(["sh", "-c", "sleep 3; sync; /sbin/reboot"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def move(p, where, address=None):
    """On the printer: what starts at the next boot, then that boot. tunneled.sh being executable is the
    switch, so only one of the two ever has the boards."""
    if where == "sbc":
        _save(p, ".settings-newer.json", {"newer": True})       # the SBC takes them over first
        if address:
            point_screens(p, address, restart=False)
        os.chmod(TUNNELED, 0o755)
        _record_mode("tunnel")
    else:
        point_screens(p, "127.0.0.1", restart=False)
        os.chmod(TUNNELED, 0o644)
        _record_mode("soc")
    os.sync()
    reboot()


def leaving(p):
    """The printer runs Klipper itself, or will after the restart that is coming: the SBC keeps its hands off."""
    return not p.tunneled or os.path.exists(TUNNELED) and not os.access(TUNNELED, os.X_OK)


def settings_newer(p):
    return bool(_state(p, ".settings-newer.json").get("newer"))


def settings_taken(p):
    _save(p, ".settings-newer.json", {})


def service(p, oc, what):
    """start or stop Klipper on the SBC."""
    try:
        oc._api(p, "/machine/services/%s?service=klipper" % what, "POST")
        return True
    except Exception as e:
        print("couldn't %s Klipper here: %s" % (what, e))
        return False


def klipper_away(p):
    return _state(p, ".klipper.json").get("on") == "printer"


def away(p, on):
    _save(p, ".klipper.json", {"on": "printer"} if on else {})


def come_back(p, oc, call, there):
    """On the SBC, once the printer is a tunnel again: its settings first, then Klipper. False while that waits."""
    newer = there.get("settings_newer")
    if not newer and not klipper_away(p):
        return True
    if oc.print_state(p) in ("printing", "paused"):
        return False
    if newer:
        got = oc_config.apply(p, call("GET", "/link/config"), True)
        call("POST", "/link/settings-taken")
        print("took over the printer's settings: %s" % (", ".join(got.get("changed", [])) or "the same already"))
    if not service(p, oc, "restart"):       # stopped or not
        return False
    away(p, False)
    return True
