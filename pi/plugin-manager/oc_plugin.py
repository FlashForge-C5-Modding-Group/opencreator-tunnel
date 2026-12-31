#!/usr/bin/env python3
# OpenCreator plugin manager; documented on the OpenCreator docs site, Plugins page.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# The link's server (oc_serve.py) keeps this module loaded: what only a command needs is imported there.
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import socket
import time
import urllib.parse

# Some routers drop a DNS reply when the IPv4 and IPv6 lookups come together ("Could not resolve
# host"): ask one after the other. git and everything else started from here gets it too.
os.environ.setdefault("RES_OPTIONS", "single-request-reopen timeout:2 attempts:5")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import oc_config  # noqa: E402
import oc_link  # noqa: E402
import oc_pair  # noqa: E402

MANIFEST = "opencreator-plugin.json"
SCREEN_MANIFEST = "plugin.json"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")
# Capitals too: a module is named like its config section, and AFC finds its units by "AFC_"
MODULE_RE = re.compile(r"^[A-Za-z0-9_]+\.py$")
KLIPPER_INCLUDE = "[include plugins/*.cfg]"
MOONRAKER_INCLUDE = "[include plugins/moonraker/*.conf]"
KEEP = "00-oc-plugins.conf"
CATALOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "catalog.json")
CATALOG_URL = "https://github.com/FlashForge-C5-Modding-Group/plugin-catalog"
CATALOG_MANIFEST = "opencreator-plugin.json"
CATALOG_GROUPS = ("official", "unofficial")
MODELS = {"Creator5": "Creator 5", "Creator5Pro": "Creator 5 Pro"}
MODES = {"soc": "SoC", "sbc": "SBC"}
MEMINFO = "/proc/meminfo"
# A 256 MB unit reports about 229,000 kB and a 512 MB one about 484,000 kB; anything under
# 384 MB is treated as the 256 MB class, as the installer does
MEMORY_256, MEMORY_512 = 256, 512
MEMORY_SPLIT_MB = 384
# executable while the printer is a tunnel bridge for an SBC (OpenCreator's tunnel mode),
# which makes it an SBC install whose Klipper and Moonraker are on the SBC
TUNNELED = "/usr/data/opencreator/tunneled/tunneled.sh"
MOONRAKER_PORT = 7125
STOCK_SCRIPTS = ("/usr/prog/app_startup.sh", "/usr/prog/PROGRAM/runFirmwareExe.sh")
# Startup item logs are rotated past this size (on the printer they're in /tmp, which is RAM)
LOG_MAX = 512 * 1024
# The OC_PLUGINS dialog's macros and the module behind them, written into the Klipper plugins
# folder at every sync. Plugin ids can't start with "_", so no plugin's own config can take this name.
MENU = "_oc-plugins.cfg"
MENU_MODULE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "oc_plugin_menu.py")
MENU_CONFIG = """
[oc_plugin_menu]
path: %s

[gcode_macro OC_PLUGINS]
description: Show the installed OpenCreator plugins
gcode:
  _OC_PLUGIN_LIST

[gcode_macro OC_PLUGIN_MARKET]
description: Show every plugin in the OpenCreator plugin catalog
gcode:
  _OC_PLUGIN_MARKET_LIST

[gcode_macro OC_PLUGIN_INSTALL]
description: Install a plugin from the OpenCreator catalog, by its ID; without one, show the catalog
gcode:
  _OC_PLUGIN_INSTALL ID="{params.ID|default('')}" CONFIRM={params.CONFIRM|default(0)|int}

[gcode_macro OC_PLUGIN_UPDATE]
description: Update an OpenCreator plugin, by its ID; without one, all of them
gcode:
  _OC_PLUGIN_UPDATE ID="{params.ID|default('')}"

[gcode_macro OC_PLUGIN_REMOVE]
description: Remove an OpenCreator plugin, by its ID; without one, show the installed ones
gcode:
  _OC_PLUGIN_REMOVE ID="{params.ID|default('')}" CONFIRM={params.CONFIRM|default(0)|int}

[gcode_macro switchscreen]
description: Switch the touchscreen: screen=happy, helix or grumpy; without one, ask
gcode:
  _OC_SWITCHSCREEN SCREEN="{params.SCREEN|default('')}"
"""
MENU_SBC = """
[gcode_macro OC_CONFIG_SYNC]
description: Keep the printer's own settings the same as this SBC's: TO=PRINTER, FROM=PRINTER, AUTO=0 or 1
gcode:
  _OC_CONFIG_SYNC TO="{params.TO|default('')}" FROM="{params.FROM|default('')}" AUTO="{params.AUTO|default('')}" CONFIRM={params.CONFIRM|default(0)|int}
"""
MENU_HOST = """
[gcode_macro switchhost]
description: Move Klipper: host=printer or sbc; without one, ask
gcode:
  _OC_SWITCHHOST HOST="{params.HOST|default('')}" CONFIRM={params.CONFIRM|default(0)|int}
"""
# Plugins for what OpenCreator does itself since. They still work next to it.
BUILT_IN = {
    "opencreator-mdns": "a name like opencreator.local ([zeroconf] in moonraker.conf)",
    "display-manager": "the switchscreen macro",
    "opencreator-macro-importer": "sorted macros in Fluidd and Mainsail",
    "oc-cfg-sync": "the OC_CONFIG_SYNC macro",
}


class PluginError(Exception):
    pass


def _first_line(path):
    try:
        with open(path) as f:
            return f.readline().strip()
    except OSError:
        return ""


class Paths:
    def __init__(self):
        tunneled = os.access(TUNNELED, os.X_OK)
        soc = tunneled or os.path.isdir("/usr/data/opencreator/klipper/config")
        home = os.path.expanduser("~")
        env = os.environ.get
        self.plugins = env("OC_PLUGINS_DIR") or (
            "/usr/data/opencreator/plugins" if soc else os.path.join(home, "opencreator-plugins"))
        self.klipper = env("OC_KLIPPER_DIR") or (
            "/usr/data/opencreator/klipper/klipper" if soc else os.path.join(home, "klipper"))
        self.config = env("OC_CONFIG_DIR") or (
            "/usr/data/opencreator/klipper/config" if soc else os.path.join(home, "printer_data", "config"))
        self.moonraker = env("OC_MOONRAKER_DIR") or (
            "/usr/prog/moonraker/moonraker" if soc else os.path.join(home, "moonraker"))
        # Kalico loads third-party modules from klippy/plugins (git-ignored, and it refuses names that
        # clash with its own extras); mainline Klipper only has klippy/extras.
        self.builtin = os.path.join(self.klipper, "klippy", "extras")
        kalico = os.path.join(self.klipper, "klippy", "plugins")
        self.extras = kalico if os.path.isdir(kalico) else self.builtin
        self.components = os.path.join(self.moonraker, "moonraker", "components")
        # HappyScreen looks for its plugins next to its program, and notices new ones by itself
        self.screen = env("OC_HAPPYSCREEN_DIR") or (
            "/usr/data/happyscreen" if soc else os.path.join(home, "happyscreen"))
        self.screen_plugins = os.path.join(self.screen, "plugins")
        self.klipper_cfg = os.path.join(self.config, "plugins")
        self.moonraker_cfg = os.path.join(self.config, "plugins", "moonraker")
        self.state = os.path.join(self.plugins, "state.json")
        # a plugin's own files that survive updates and reinstalls, and the startup items' pid files
        self.data = os.path.join(self.plugins, ".data")
        self.run = os.path.join(self.plugins, ".run")
        self.logs = env("OC_PLUGIN_LOGS") or ("/tmp" if soc else os.path.join(self.plugins, ".logs"))
        self.tunneled = env("OC_TUNNELED", "1" if tunneled else "") == "1"
        self.mode = env("OC_INSTALL_MODE") or ("sbc" if tunneled or not soc else "soc")
        # the machine oc-plugin runs on: the printer's own board (SoC or tunneled) or the SBC
        self.host = env("OC_HOST") or ("printer" if soc or self.tunneled else "sbc")
        # tunneled: Moonraker is on the SBC; its address is found with `oc-plugin moonraker --find`
        self.url_file = os.path.join(self.plugins, ".moonraker-url")
        self.url = env("OC_MOONRAKER_URL") or (self.tunneled and _first_line(self.url_file)) or \
            "http://127.0.0.1:%d" % MOONRAKER_PORT
        self.model = env("OC_PRINTER_MODEL")
        self.catalog = env("OC_PLUGIN_CATALOG") or CATALOG_URL
        self.catalog_cache = os.path.join(self.plugins, ".catalog.json")
        self.menu = os.path.join(self.plugins, ".menu.json")
        self.later = None                       # in a job: the services that should restart after it


# ---- manifests ---------------------------------------------------------------

def _inside(root, rel, what):
    if not isinstance(rel, str) or not rel or os.path.isabs(rel):
        raise PluginError("%s must be a relative path" % what)
    full = os.path.realpath(os.path.join(root, rel))
    if os.path.commonpath([full, os.path.realpath(root)]) != os.path.realpath(root):
        raise PluginError("%s %r points outside the plugin" % (what, rel))
    if not os.path.isfile(full):
        raise PluginError("%s %r does not exist" % (what, rel))
    return full


def zmod_config(root):
    """A ZMOD plugin's config: <name>.cfg, or en/<name>.cfg if it's translated."""
    pid = os.path.basename(os.path.normpath(root)).lower()
    for sub in ("", "en"):
        folder = os.path.join(root, sub)
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if name.lower() == pid + ".cfg" and os.path.isfile(os.path.join(folder, name)):
                return os.path.join(sub, name) if sub else name
    return None


def zmod_manifest(root):
    """ZMOD plugins have no manifest: a repo named after the plugin, with its .cfg. Only the
    config is used; their install/uninstall/update scripts expect ZMOD and are not run."""
    rel = zmod_config(root)
    if rel is None:
        return None
    pid = os.path.basename(os.path.normpath(root)).lower()
    info = git_info(root)
    return {"id": pid, "name": pid, "version": "git " + info["commit"] if info else "zmod",
            "description": "ZMOD plugin: its Klipper config only", "zmod": True, "klipper_config": rel}


def load_manifest(root):
    path = os.path.join(root, MANIFEST)
    try:
        with open(path) as f:
            m = json.load(f)
    except FileNotFoundError:
        m = zmod_manifest(root)
        if m is None:
            raise PluginError("no %s (or ZMOD %s.cfg) in %s"
                              % (MANIFEST, os.path.basename(os.path.normpath(root)), root))
    except ValueError as e:
        raise PluginError("%s is not valid JSON: %s" % (MANIFEST, e))
    if not isinstance(m, dict):
        raise PluginError("%s must be a JSON object" % MANIFEST)
    pid = m.get("id")
    if not isinstance(pid, str) or not ID_RE.match(pid):
        raise PluginError("id must be 2-41 lowercase letters, digits, - or _")
    for key in ("name", "version"):
        if not isinstance(m.get(key), str) or not m[key]:
            raise PluginError("%s is required" % key)
    for key in ("klippy_extras", "moonraker_components"):
        files = m.setdefault(key, [])
        if not isinstance(files, list):
            raise PluginError("%s must be a list" % key)
        for rel in files:
            _inside(root, rel, key)
            if not MODULE_RE.match(os.path.basename(rel)):
                raise PluginError("%s %r: module names are letters, digits and _ ending in .py"
                                  % (key, rel))
    for key in ("klipper_config", "moonraker_config"):
        if m.get(key) is not None:
            _inside(root, m[key], key)
    if m.get("happyscreen") is not None:
        if not isinstance(m["happyscreen"], str):
            raise PluginError("happyscreen must be a folder")
        _inside(root, os.path.join(m["happyscreen"], SCREEN_MANIFEST), "happyscreen")
    services = m.setdefault("restart", [])
    if not isinstance(services, list) or not set(services) <= {"klipper", "moonraker"}:
        raise PluginError("restart must list klipper and/or moonraker")
    items = m.setdefault("startup", [])
    if not isinstance(items, list):
        raise PluginError("startup must be a list")
    names = set()
    for item in items:
        if not isinstance(item, dict):
            raise PluginError("each startup item must be an object")
        name = item.get("name")
        if not isinstance(name, str) or not ID_RE.match(name) or name in names:
            raise PluginError("startup item names are unique, 2-41 lowercase letters, digits, - or _")
        names.add(name)
        _inside(root, item.get("exec"), "startup %s exec" % name)
        item.setdefault("type", "service")
        if item["type"] not in ("service", "once"):
            raise PluginError("startup %s: type is service or once" % name)
        args = item.setdefault("args", [])
        if not isinstance(args, list) or not all(isinstance(x, str) for x in args):
            raise PluginError("startup %s: args must be a list of strings" % name)
        delay = item.setdefault("delay", 0)
        if not isinstance(delay, int) or not 0 <= delay <= 600:
            raise PluginError("startup %s: delay is 0-600 seconds" % name)
    scripts = m.setdefault("scripts", {})
    if not isinstance(scripts, dict) or not set(scripts) <= {"install", "update", "uninstall"}:
        raise PluginError("scripts can have install, update and uninstall")
    for which, rel in scripts.items():
        _inside(root, rel, "scripts %s" % which)
    port = m.get("link_port")
    if port is not None and (not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535):
        raise PluginError("link_port is a port number, 1024-65535")
    if m.get("install_on") not in (None, "printer"):
        raise PluginError("install_on can only be printer")
    check_requires(m.setdefault("requires", {}))
    return m


# ---- compatibility -------------------------------------------------------------

def check_requires(req, what="requires"):
    if not isinstance(req, dict) or not set(req) <= {"models", "modes", "memory_mb"}:
        raise PluginError("%s can have models, modes and memory_mb" % what)
    if "memory_mb" in req and req["memory_mb"] not in (MEMORY_256, MEMORY_512):
        raise PluginError("%s memory_mb must be %d or %d" % (what, MEMORY_256, MEMORY_512))
    for key, allowed in (("models", MODELS), ("modes", MODES)):
        vals = req.get(key, [])
        if not isinstance(vals, list) or (key in req and not vals) or not set(vals) <= set(allowed):
            raise PluginError("%s %s must be a list of %s" % (what, key, ", ".join(allowed)))


def printer_model(p):
    """Creator5, Creator5Pro or None: from the stock boot script, as the installer reads it,
    else from printer.model.cfg (SBC installs)."""
    if p.model:
        return p.model if p.model in MODELS else None
    for path in STOCK_SCRIPTS:
        try:
            with open(path) as f:
                found = re.search(r"^\s*MACHINE=([A-Za-z0-9]+)", f.read(), re.M)
        except OSError:
            continue
        if found and found.group(1) in MODELS:
            return found.group(1)
    try:
        with open(os.path.join(p.config, "printer.model.cfg")) as f:
            text = f.read()
    except OSError:
        return None
    if "unknown" in text:
        return None
    return "Creator5Pro" if "Creator 5 Pro" in text else "Creator5" if "Creator 5" in text else None


def printer_memory_mb():
    """256, 512 or None: the RAM class of the machine oc-plugin runs on."""
    try:
        with open(MEMINFO) as f:
            found = re.search(r"^MemTotal:\s+(\d+) kB", f.read(), re.M)
    except OSError:
        return None
    if not found:
        return None
    return MEMORY_256 if int(found.group(1)) / 1024 < MEMORY_SPLIT_MB else MEMORY_512


def compat_problems(p, req, warn=True):
    """Why a plugin with these requires can't run here; an unknown model only warns."""
    out = []
    models = req.get("models")
    if models:
        model = printer_model(p)
        names = " or ".join(MODELS[x] for x in models)
        if model is None:
            if warn:
                print("warning: couldn't tell the printer model; made for the %s" % names)
        elif model not in models:
            out.append("made for the %s, not the %s" % (names, MODELS[model]))
    modes = req.get("modes")
    if modes and p.mode not in modes:
        out.append("made for %s installs, not %s" % (" or ".join(MODES[x] for x in modes), MODES[p.mode]))
    needs = req.get("memory_mb")
    if needs:
        here = printer_memory_mb()
        if here is None:
            if warn:
                print("warning: couldn't read the printer's memory; needs a %d MB printer" % needs)
        elif here < needs:
            out.append("needs a %d MB printer, this one has %d MB" % (needs, here))
    return out


def wrong_host(p, item):
    """A plugin (manifest or catalog entry) for the printer's own board, while this is the SBC.
    install_on isn't part of requires: older oc-plugins refuse a catalog with unknown keys there."""
    return item.get("install_on") == "printer" and p.host == "sbc"


def problems_here(p, item, warn=True):
    """compat_problems for a manifest or catalog entry, plus being on the wrong machine."""
    out = compat_problems(p, item["requires"], warn)
    if wrong_host(p, item):
        out.append("it runs on the printer itself; install it there over SSH, not on the SBC")
    return out


def runs_on(req):
    return req.get("modes") or ["soc", "sbc"]


def runs_on_text(item):
    """SoC, SBC, where to install it, and when the plugin asks for more RAM, which printers that means."""
    req = item["requires"]
    text = ", ".join(MODES[x] for x in runs_on(req))
    if item.get("install_on") == "printer" and "sbc" in runs_on(req):
        text += " (installed on the printer)"
    if req.get("memory_mb") == MEMORY_512:
        text += " on 512 MB printers only"
    return text


# ---- tunneled: finding the SBC's Moonraker ----------------------------------------

def _get_json(url, timeout):
    import urllib.request
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def is_tunnel_moonraker(url, timeout=3):
    """A Moonraker on an OpenCreator tunnel SBC: it has the SBC updater's update_manager
    entry, or its Klipper's MCUs are on the USB gadget's /dev/ttyGS ports."""
    try:
        if "update_manager opencreator-updater" in _get_json(url + "/server/config", timeout)["result"]["config"]:
            return True
    except Exception:
        return False
    try:
        settings = _get_json(url + "/printer/objects/query?configfile=settings",
                             timeout)["result"]["status"]["configfile"]["settings"]
    except Exception:
        return False
    return any(isinstance(v, dict) and str(v.get("serial", "")).startswith("/dev/ttyGS")
               for k, v in settings.items() if k.split()[0] == "mcu")


def local_networks():
    """The printer's own IPv4 addresses, loopback left out."""
    try:
        text = subprocess.run(["ip", "-4", "-o", "addr", "show"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, universal_newlines=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        text = ""
    return [ip for ip in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)/", text) if not ip.startswith("127.")]


def candidates(own, arp="/proc/net/arp"):
    """Addresses to try: known neighbours first, then the rest of each address's /24."""
    nets = {ip.rsplit(".", 1)[0] for ip in own}
    seen, out = set(own), []
    try:
        with open(arp) as f:
            next(f, None)
            for line in f:
                ip = line.split()[0]
                if ip not in seen and ip.rsplit(".", 1)[0] in nets:
                    seen.add(ip)
                    out.append(ip)
    except (OSError, IndexError):
        pass
    for base in sorted(nets):
        for n in range(1, 255):
            ip = "%s.%d" % (base, n)
            if ip not in seen:
                seen.add(ip)
                out.append(ip)
    return out


def _port_open(ip, port=MOONRAKER_PORT, timeout=0.5):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def sbc_name(url):
    """The SBC's hostname, from Klipper (empty while Klipper isn't running)."""
    try:
        return _get_json(url + "/printer/info", 3)["result"].get("hostname", "")
    except Exception:
        return ""


def find_tunnels(own=None):
    """[(url, hostname)] of every OpenCreator tunnel SBC on the printer's own networks."""
    from concurrent.futures import ThreadPoolExecutor
    ips = candidates(local_networks() if own is None else own)
    with ThreadPoolExecutor(64) as pool:
        found = [ip for ip, ok in zip(ips, pool.map(_port_open, ips)) if ok]
    urls = ["http://%s:%d" % (ip, MOONRAKER_PORT) for ip in found]
    return [(u, sbc_name(u)) for u in urls if is_tunnel_moonraker(u)]


def choose(tunnels, ask=None):
    ask = ask or input
    print("Found %d tunnel SBCs:" % len(tunnels))
    for n, (url, name) in enumerate(tunnels, 1):
        print("  %d) %s%s" % (n, url, "  (%s)" % name if name else ""))
    while True:
        try:
            pick = ask("Which one is this printer's? [1-%d] " % len(tunnels)).strip()
        except EOFError:
            return None
        if pick.isdigit() and 1 <= int(pick) <= len(tunnels):
            return tunnels[int(pick) - 1][0]


def save_url(p, url):
    os.makedirs(p.plugins, exist_ok=True)
    _write(p.url_file, url + "\n")
    p.url = url


# ---- catalog ---------------------------------------------------------------------

def _check_catalog_entry(e, where="plugin catalog entry"):
    if not (isinstance(e, dict) and isinstance(e.get("id"), str) and ID_RE.match(e["id"])
            and isinstance(e.get("url"), str) and e["url"]):
        raise PluginError("%s %r needs an id and a url"
                          % (where, e.get("id") if isinstance(e, dict) else e))
    check_requires(e.setdefault("requires", {}), "catalog %s requires" % e["id"])
    if not isinstance(e.setdefault("official", False), bool):
        raise PluginError("catalog %s: official is true or false" % e["id"])
    return e


def _parse_catalog(text):
    try:
        c = json.loads(text)
    except ValueError as e:
        raise PluginError("the plugin catalog is not valid JSON: %s" % e)
    entries = c.get("plugins") if isinstance(c, dict) else None
    if not isinstance(entries, list):
        raise PluginError("the plugin catalog has no plugins list")
    for e in entries:
        _check_catalog_entry(e)
    return entries


def _read_catalog(path):
    try:
        with open(path) as f:
            return _parse_catalog(f.read())
    except FileNotFoundError:
        raise PluginError("no plugin catalog at %s" % path)


def _folder_entry(group, folder, e, where):
    if not (isinstance(e, dict) and isinstance(e.get("id"), str) and ID_RE.match(e["id"])):
        raise PluginError("%s: id must be 2-41 lowercase letters, digits, - or _" % where)
    if e["id"] != folder:
        raise PluginError("%s: folder %r does not match id %r" % (where, folder, e["id"]))
    e["official"] = group == "official"
    return _check_catalog_entry(e, where)


def _read_catalog_dir(root):
    groups = [g for g in CATALOG_GROUPS if os.path.isdir(os.path.join(root, g))]
    if not groups:
        raise PluginError("%s has no official or unofficial folder" % root)
    entries = []
    for group in groups:
        base = os.path.join(root, group)
        for folder in sorted(os.listdir(base)):
            path = os.path.join(base, folder)
            if folder.startswith(".") or not os.path.isdir(path):
                continue
            manifest = os.path.join(path, CATALOG_MANIFEST)
            try:
                with open(manifest) as f:
                    e = json.load(f)
            except FileNotFoundError:
                raise PluginError("%s has no %s" % (path, CATALOG_MANIFEST))
            except ValueError as exc:
                raise PluginError("%s is not valid JSON: %s" % (manifest, exc))
            entries.append(_folder_entry(group, folder, e, manifest))
    entries.sort(key=lambda e: (not e["official"], e["id"]))
    return entries


def _catalog_text(entries):
    return json.dumps({"plugins": entries}, indent=2) + "\n"


def _fetch_repo_catalog(url):
    import io
    import tarfile
    import urllib.request
    m = re.match(r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", url)
    if not m:
        raise PluginError("plugin catalog URL must be a GitHub repository or a .json file: %s" % url)
    owner, repo = m.groups()
    tar_url = "https://codeload.github.com/%s/%s/tar.gz/refs/heads/main" % (owner, repo)
    with urllib.request.urlopen(tar_url, timeout=15) as r:
        data = r.read()
    entries = []
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                parts = member.name.split("/", 1)
                if len(parts) != 2:
                    continue
                path = re.match(r"^(official|unofficial)/([^/]+)/%s$" % re.escape(CATALOG_MANIFEST),
                                parts[1])
                if not path:
                    continue
                group, folder = path.groups()
                f = tar.extractfile(member)
                if f is None:
                    continue
                raw = f.read()
                try:
                    e = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise PluginError("%s is not valid JSON: %s" % (member.name, exc))
                entries.append(_folder_entry(group, folder, e, member.name))
    except tarfile.TarError as exc:
        raise PluginError("the plugin catalog download is not a valid archive: %s" % exc)
    entries.sort(key=lambda e: (not e["official"], e["id"]))
    return entries


def load_catalog(p):
    import urllib.request
    if not re.match(r"https?://", p.catalog):
        if os.path.isdir(p.catalog):
            return _read_catalog_dir(p.catalog)
        return _read_catalog(p.catalog)
    try:
        if p.catalog.endswith(".json"):
            with urllib.request.urlopen(p.catalog, timeout=10) as r:
                text = r.read().decode("utf-8")
            entries = _parse_catalog(text)
        else:
            entries = _fetch_repo_catalog(p.catalog)
            text = _catalog_text(entries)
    except (OSError, ValueError, PluginError) as e:
        # offline or a bad download: the last good download, else the copy shipped with OpenCreator
        fallback = p.catalog_cache if os.path.isfile(p.catalog_cache) else CATALOG
        print("note: couldn't get the plugin catalog (%s); using %s" % (e, fallback), file=sys.stderr)
        return _read_catalog(fallback)
    try:
        _write(p.catalog_cache, text)
    except OSError:
        pass
    return entries


def catalog_entry(p, name):
    for e in load_catalog(p):
        if e["id"] == name:
            return e
    raise PluginError("%s isn't in the plugin catalog (oc-plugin search lists it)" % name)


# ---- state -------------------------------------------------------------------

def read_state(p):
    try:
        with open(p.state) as f:
            s = json.load(f)
    except (FileNotFoundError, ValueError):
        s = {}
    s.setdefault("disabled", [])
    return s


def write_state(p, s):
    _write(p.state, json.dumps(s, indent=2, sort_keys=True) + "\n")


def _write(path, text):
    import tempfile
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".oc-")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def installed(p):
    out = []
    if not os.path.isdir(p.plugins):
        return out
    for name in sorted(os.listdir(p.plugins)):
        root = os.path.join(p.plugins, name)
        if name.startswith("."):
            continue
        if os.path.isfile(os.path.join(root, MANIFEST)) or zmod_config(root):
            out.append(root)
    return out


# ---- git ---------------------------------------------------------------------

def git(*args, cwd=None):
    env = dict(os.environ)
    env["PATH"] = env.get("PATH", "") + ":/opt/bin"
    env["GIT_TERMINAL_PROMPT"] = "0"
    r = subprocess.run(["git"] + list(args), cwd=cwd, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    if r.returncode:
        raise PluginError("git %s failed: %s" % (args[0], r.stdout.strip()))
    return r.stdout.strip()


def git_info(root):
    if not os.path.isdir(os.path.join(root, ".git")):
        return None
    try:
        return {"origin": git("remote", "get-url", "origin", cwd=root),
                "branch": git("rev-parse", "--abbrev-ref", "HEAD", cwd=root),
                "commit": git("rev-parse", "--short", "HEAD", cwd=root)}
    except PluginError:
        return None


# ---- linking -----------------------------------------------------------------

def _owned(link, p):
    """A symlink this manager made: it points into the plugins folder."""
    if not os.path.islink(link):
        return False
    target = os.path.realpath(link)
    plugins = os.path.realpath(p.plugins)
    return os.path.commonpath([target, plugins]) == plugins


def _link(target, link, p):
    if os.path.lexists(link) and not _owned(link, p):
        raise PluginError("%s already exists and is not a plugin link; not replacing it" % link)
    if os.path.islink(link) and os.readlink(link) == target:
        return
    tmp = link + ".oc-new"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    os.symlink(target, tmp)
    os.replace(tmp, link)


def _prune(folder, wanted, p):
    if not os.path.isdir(folder):
        return
    for name in os.listdir(folder):
        link = os.path.join(folder, name)
        if link not in wanted and _owned(link, p):
            os.unlink(link)


def _ensure_include(path, line):
    """Add LINE to a config that doesn't include it yet (before Klipper's SAVE_CONFIG block)."""
    if not os.path.isfile(path):
        return False
    with open(path) as f:
        text = f.read()
    if any(l.strip() == line for l in text.splitlines()):
        return False
    mark = text.find("#*# <")
    if mark < 0:
        text = text.rstrip("\n") + "\n\n" + line + "\n"
    else:
        text = text[:mark].rstrip("\n") + "\n\n" + line + "\n\n" + text[mark:]
    _write(path, text)
    return True


def update_manager_section(root, m):
    info = git_info(root)
    if not info or info["branch"] == "HEAD":
        return ""
    services = ["klipper"] + (["moonraker"] if m["moonraker_components"] else [])
    return ("[update_manager oc-plugin-%s]\ntype: git_repo\npath: %s\norigin: %s\n"
            "primary_branch: %s\nmanaged_services: %s\nis_system_service: False\n"
            % (m["id"], root, info["origin"], info["branch"], " ".join(services)))


# ---- OC_PLUGINS dialog ---------------------------------------------------------

def _prompt_text(value):
    """Text safe inside RESPOND MSG="..." and an action:prompt button."""
    return " ".join(str(value).replace('"', "'").replace("|", "/").split())


def _parts(m):
    out = []
    names = [os.path.splitext(os.path.basename(r))[0] for r in m["klippy_extras"]]
    if names:
        out.append("Klipper module %s" % ", ".join(names))
    if m.get("klipper_config"):
        out.append("Klipper config")
    names = [os.path.splitext(os.path.basename(r))[0] for r in m["moonraker_components"]]
    if names:
        out.append("Moonraker component %s" % ", ".join(names))
    if m.get("moonraker_config"):
        out.append("Moonraker config")
    if m.get("happyscreen"):
        out.append("HappyScreen plugin")
    for item in m.get("startup", []):
        out.append("%s %s" % ("service" if item["type"] == "service" else "boot task", item["name"]))
    if m.get("scripts"):
        out.append("%s script" % "/".join(sorted(m["scripts"])))
    return out


# Buttons of the dialogs; what they run is in oc_plugin_menu.py
BUTTONS = {"install": "Install|_OC_PLUGIN_INSTALL ID=%s CONFIRM=1|primary",
           "install_unofficial": "Install|_OC_PLUGIN_INSTALL ID=%s CONFIRM=1|warning",
           "update": "Update|_OC_PLUGIN_UPDATE ID=%s|primary",
           "enable": "Turn on|OC_PLUGIN_ENABLE ID=%s|primary",
           "disable": "Turn off|OC_PLUGIN_DISABLE ID=%s",
           "remove": "Remove|_OC_PLUGIN_REMOVE ID=%s|error"}


def _buttons(pid, *actions):
    return [BUTTONS[action] % pid for action in actions]


def _same_address(url):
    url = url.lower().rstrip("/")
    return url[:-4] if url.endswith(".git") else url


def plugin_summaries(p):
    """Each installed plugin as the OC_PLUGINS dialog shows it."""
    disabled = set(read_state(p)["disabled"])
    official = {(e["id"], _same_address(e["url"])) for e in _local_catalog(p) if e["official"]}
    out = []
    for root in installed(p):
        folder = os.path.basename(root)
        try:
            m = load_manifest(root)
        except PluginError as e:
            out.append({"id": folder.lower(), "label": "%s (broken)" % folder, "color": "error",
                        "title": folder, "lines": ["This plugin's manifest is broken: %s" % e,
                                                   "Update or remove it, or fix it over SSH."],
                        "buttons": _buttons(folder, "update", "remove") if ID_RE.match(folder) else []})
            continue
        enabled = m["id"] not in disabled
        info = git_info(root)
        # by its address too: any plugin can call itself like an official one
        ours = info and (m["id"], _same_address(info["origin"])) in official
        lines = ["%s plugin, version %s, %s" % ("Official" if ours else "Unofficial", m["version"],
                                                "enabled" if enabled else "disabled")]
        if m.get("author"):
            lines.append("By %s" % m["author"])
        if m.get("description"):
            lines.append(m["description"])
        parts = _parts(m)
        if parts:
            lines.append("Adds: %s" % "; ".join(parts))
        if info:
            lines.append("From %s (%s@%s)" % (info["origin"], info["branch"], info["commit"]))
        else:
            lines.append("Installed from a local folder")
        if m.get("homepage") and (not info or m["homepage"] not in info["origin"]):
            lines.append(m["homepage"])
        if m["id"] in BUILT_IN:
            lines.append("Not needed any more: OpenCreator has %s built in. You can remove it." % BUILT_IN[m["id"]])
        lines.append("ID: %s" % m["id"])
        actions = (["update"] if info else []) + ["disable" if enabled else "enable", "remove"]
        out.append({"id": m["id"], "label": "%s %s%s%s" % (m["name"], m["version"], "" if ours else " (unofficial)",
                                                            "" if enabled else " (disabled)"),
                    "color": "" if not enabled else "primary" if ours else "warning", "title": m["name"], "lines": lines,
                    "buttons": _buttons(m["id"], *actions)})
    for s in out:
        s["label"], s["title"] = _prompt_text(s["label"]), _prompt_text(s["title"])
        s["lines"] = [_prompt_text(l) for l in s["lines"]]
    return out


def _local_catalog(p):
    """The last fetched catalog, else the bundled one; never the network (sync runs as Klipper starts)."""
    for path in (p.catalog_cache, CATALOG):
        try:
            return _read_catalog(path)
        except PluginError:
            continue
    return []


def market_summaries(p):
    """Each catalog plugin as the OC_PLUGIN_MARKET dialog shows it: official first, then by name."""
    have = set()
    for root in installed(p):
        try:
            have.add(load_manifest(root)["id"])
        except PluginError:
            have.add(os.path.basename(root).lower())
    out = []
    for e in sorted(_local_catalog(p), key=lambda e: (not e["official"], e.get("name", e["id"]).lower())):
        name = e.get("name", e["id"])
        problems = problems_here(p, e, warn=False)
        lines = ["Official plugin" if e["official"] else
                 "Unofficial: not made or checked by OpenCreator. Unofficial plugins can be dangerous and can prevent printing"]
        if e.get("author"):
            lines.append("By %s" % e["author"])
        if e.get("description"):
            lines.append(e["description"])
        lines.append("Runs on: %s" % runs_on_text(e))
        if e.get("note"):
            lines.append(e["note"])
        lines.append(e["url"])
        actions, on, install = [], None, "install" if e["official"] else "install_unofficial"
        if e["id"] in have:
            label, color = "%s (installed)" % name, ""
            lines.append("Installed.")
            actions = ["update"]
        elif wrong_host(p, e) and len(problems) == 1:
            label, color = "%s (on the printer)" % name, "error"
            if (oc_link.load(p) or {}).get("address"):
                lines.append("Runs on the printer itself, not on the SBC: it's installed there.")
                actions, on, color = [install], "printer", "primary" if e["official"] else "warning"
            else:
                lines.append("Runs on the printer itself. Install it over SSH on the printer, not on the SBC: "
                             "oc-plugin install %s" % e["id"])
        elif problems:
            label, color = "%s (incompatible)" % name, "error"
            lines.append("Doesn't run on this printer: %s" % "; ".join(problems))
        else:
            label, color = name, "primary" if e["official"] else "warning"
            actions = [install]
        lines.append("ID: %s" % e["id"])
        out.append({"id": e["id"].lower(), "label": _prompt_text(label), "color": color,
                    "title": _prompt_text(name), "lines": [_prompt_text(l) for l in lines],
                    "buttons": _buttons(e["id"], *actions), "ask": not e["official"], "on": on})
    return out


def _link_menu(p):
    """Whether Klipper has the dialogs' module. Without it their config would keep Klipper from starting."""
    link = os.path.join(p.extras, os.path.basename(MENU_MODULE))
    if not os.path.isfile(MENU_MODULE) or not os.path.isdir(p.extras):
        return False
    if os.path.islink(link):
        if os.path.realpath(link) == os.path.realpath(MENU_MODULE):
            return True
        os.unlink(link)
    elif os.path.exists(link):
        return False
    os.symlink(MENU_MODULE, link)
    return True


def write_menu(p):
    """What the OC_PLUGINS and OC_PLUGIN_MARKET dialogs show, and their config."""
    if p.tunneled:
        return                                  # Klipper is on the SBC
    # The folders: Klipper wasn't started with them, and the dialogs' jobs need the same ones as here
    _write(p.menu, json.dumps({"plugins": plugin_summaries(p), "market": market_summaries(p), "folders": {
        "OC_PLUGINS_DIR": p.plugins, "OC_KLIPPER_DIR": p.klipper, "OC_CONFIG_DIR": p.config,
        "OC_MOONRAKER_DIR": p.moonraker}}))
    _write(os.path.join(p.klipper_cfg, MENU),
           "# Written by oc-plugin at every sync; edits are replaced. OC_PLUGINS shows the plugins,"
           " OC_PLUGIN_MARKET the catalog.\n" + (_menu_config(p) if _link_menu(p) else ""))


def _menu_config(p):
    tunnel = p.host == "sbc" and oc_config.read_status(p).get("tunnel")
    both = tunnel or p.host == "printer" and oc_link.load(p) and oc_pair.has_bridge()
    return MENU_CONFIG % p.menu + (MENU_SBC if tunnel else "") + (MENU_HOST if both else "")


def sync(p, klipper=True, moonraker=True):
    """Make the links and config includes match the enabled plugins. Safe to run any time."""
    screen = klipper                            # with one of the two: both run at the same time at boot
    if p.tunneled:
        klipper = moonraker = False             # they are on the SBC, the touchscreen is here
    disabled = set(read_state(p)["disabled"])
    extras, components, kcfg, mcfg, screens = set(), set(), set(), set(), set()
    problems = []
    for root in installed(p):
        try:
            m = load_manifest(root)
        except PluginError as e:
            problems.append("%s: %s" % (os.path.basename(root), e))
            continue
        if m["id"] in disabled:
            continue
        try:
            if screen and m.get("happyscreen") and os.path.isdir(p.screen):
                os.makedirs(p.screen_plugins, exist_ok=True)
                link = os.path.join(p.screen_plugins, m["id"])
                _link(os.path.normpath(os.path.join(root, m["happyscreen"])), link, p)
                screens.add(link)
            if klipper:
                if os.path.isdir(p.extras):
                    for rel in m["klippy_extras"]:
                        name = os.path.basename(rel)
                        if p.extras != p.builtin and os.path.lexists(os.path.join(p.builtin, name)):
                            raise PluginError("Klippy already has a module called %s" % name)
                        link = os.path.join(p.extras, name)
                        _link(os.path.join(root, rel), link, p)
                        extras.add(link)
                if m.get("klipper_config"):
                    link = os.path.join(p.klipper_cfg, m["id"] + ".cfg")
                    os.makedirs(p.klipper_cfg, exist_ok=True)
                    _link(os.path.join(root, m["klipper_config"]), link, p)
                    kcfg.add(link)
            if moonraker:
                if os.path.isdir(p.components):
                    for rel in m["moonraker_components"]:
                        link = os.path.join(p.components, os.path.basename(rel))
                        _link(os.path.join(root, rel), link, p)
                        components.add(link)
                text = ""
                if m.get("moonraker_config"):
                    with open(os.path.join(root, m["moonraker_config"])) as f:
                        text = f.read().rstrip("\n") + "\n\n"
                text += update_manager_section(root, m)
                if text:
                    path = os.path.join(p.moonraker_cfg, m["id"] + ".conf")
                    _write(path, "# Written by oc-plugin from %s; edits are replaced.\n%s" % (root, text))
                    mcfg.add(path)
        except PluginError as e:
            problems.append("%s: %s" % (m["id"], e))
    if screen:
        _prune(p.screen_plugins, screens, p)
    if klipper:
        _prune(p.extras, extras, p)
        _prune(p.klipper_cfg, kcfg, p)
        write_menu(p)
        _ensure_include(os.path.join(p.config, "printer.cfg"), KLIPPER_INCLUDE)
    if moonraker:
        _prune(p.components, components, p)
        if os.path.isdir(p.moonraker_cfg):
            for name in os.listdir(p.moonraker_cfg):
                path = os.path.join(p.moonraker_cfg, name)
                if name.endswith(".conf") and name != KEEP and path not in mcfg:
                    os.unlink(path)
        # Moonraker refuses an include that matches no files (Klipper doesn't)
        keep = os.path.join(p.moonraker_cfg, KEEP)
        if not os.path.isfile(keep):
            _write(keep, "# Keeps [include plugins/moonraker/*.conf] matching while no plugin has Moonraker config.\n")
        _ensure_include(os.path.join(p.config, "moonraker.conf"), MOONRAKER_INCLUDE)
    return problems


# ---- install scripts and startup items -------------------------------------------
#
# Both run with the plugin folder as the working directory and these in the environment:
#   OC_PLUGIN_ID, OC_PLUGIN_DIR, OC_PLUGIN_DATA (kept across updates and reinstalls),
#   OC_CONFIG_DIR, OC_KLIPPER_DIR, OC_MOONRAKER_URL, and /opt/bin on the PATH.

def plugin_env(p, m, root):
    env = dict(os.environ)
    data = os.path.join(p.data, m["id"])
    os.makedirs(data, exist_ok=True)
    env.update(OC_PLUGIN_ID=m["id"], OC_PLUGIN_DIR=root, OC_PLUGIN_DATA=data, OC_CONFIG_DIR=p.config,
               OC_KLIPPER_DIR=p.klipper, OC_MOONRAKER_URL=p.url, OC_INSTALL_MODE=p.mode,
               OC_TUNNELED="1" if p.tunneled else "", OC_HOST=p.host,
               OC_PEER_URL="http://127.0.0.1:%d/peer" % oc_link.PORT if oc_link.load(p) else "",
               PATH=env.get("PATH", "/usr/bin:/bin") + ":/opt/bin")
    return env


def _command(root, rel, args=()):
    path = os.path.join(root, rel)
    return (["sh", path] if path.endswith(".sh") or not os.access(path, os.X_OK) else [path]) + list(args)


def run_script(p, m, root, which, required=True):
    """Run the plugin's install / update / uninstall script. True when there is none or it worked."""
    rel = m.get("scripts", {}).get(which)
    if not rel:
        return True
    print("Running %s script" % which)
    try:
        r = subprocess.run(_command(root, rel), cwd=root, env=plugin_env(p, m, root), timeout=900,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    except subprocess.TimeoutExpired:
        msg = "%s script took longer than 15 minutes" % which
    else:
        for line in r.stdout.splitlines():
            print("  " + line)
        if r.returncode == 0:
            return True
        msg = "%s script failed (exit %d)" % (which, r.returncode)
    if required:
        raise PluginError(msg)
    print("warning: " + msg)
    return False


def _pidfile(p, pid, name):
    return os.path.join(p.run, "%s.%s.pid" % (pid, name))


def _marker(pid, name):
    return "oc-plugin:%s:%s" % (pid, name)


def item_pid(p, pid, name):
    """The running item's process (group) id, or None. Checks the process is still ours, not a reused pid."""
    try:
        with open(_pidfile(p, pid, name)) as f:
            proc = int(f.read().strip())
        with open("/proc/%d/cmdline" % proc, "rb") as f:
            if _marker(pid, name).encode() in f.read():
                return proc
    except (OSError, ValueError):
        pass
    return None


# The shell that runs a startup item: a service is started again 5 s after it exits (up to a minute
# apart if it keeps failing quickly); a boot task runs once. $0 carries the marker item_pid() looks for.
RUNNER = r"""
sleep "$OC_ITEM_DELAY"
wait=5
while true; do
    size=$(wc -c < "$OC_ITEM_LOG" 2>/dev/null)
    if [ $((${size:-0} + 0)) -gt "$OC_LOG_MAX" ]; then
        cp "$OC_ITEM_LOG" "$OC_ITEM_LOG.1" && : > "$OC_ITEM_LOG"
    fi
    echo "=== $(date) starting: $*"
    start=$(date +%s)
    "$@"
    code=$?
    [ "$OC_ITEM_TYPE" = once ] && { echo "=== $(date) done (exit $code)"; exit "$code"; }
    [ $(( $(date +%s) - start )) -gt 60 ] && wait=5
    echo "=== $(date) exited ($code), starting again in $wait s"
    sleep $wait
    [ $wait -lt 60 ] && wait=$((wait * 2))
done
"""


def log_path(p, pid, name):
    return os.path.join(p.logs, "oc-plugin-%s-%s.log" % (pid, name))


def rotate_log(path):
    """Keep one previous log (.1) once the current one passes LOG_MAX."""
    try:
        if os.path.getsize(path) > LOG_MAX:
            os.replace(path, path + ".1")
    except OSError:
        pass


def start_items(p, m, root, only=None):
    for item in m.get("startup", []):
        if only and item["name"] != only:
            continue
        if item_pid(p, m["id"], item["name"]):
            continue
        os.makedirs(p.run, exist_ok=True)
        os.makedirs(p.logs, exist_ok=True)
        path = log_path(p, m["id"], item["name"])
        rotate_log(path)
        env = plugin_env(p, m, root)
        env.update(OC_ITEM_TYPE=item["type"], OC_ITEM_DELAY=str(item["delay"]),
                   OC_ITEM_LOG=path, OC_LOG_MAX=str(LOG_MAX))
        log = open(path, "ab")
        proc = subprocess.Popen(["sh", "-c", RUNNER, _marker(m["id"], item["name"])] + _command(root, item["exec"], item["args"]),
                                cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)
        log.close()
        _write(_pidfile(p, m["id"], item["name"]), "%d\n" % proc.pid)
        print("Started %s %s" % (m["id"], item["name"]))


def _outlive(p, pid, name, group):
    """When the item that is about to be stopped is what started this command, a plugin that updates
    itself: leave its process group, and its output, which nobody reads any more, for the item's log."""
    if os.getpgrp() != group:
        return
    sys.stdout.flush()
    os.setsid()
    with open(log_path(p, pid, name), "ab") as log:
        for fd in (1, 2):
            os.dup2(log.fileno(), fd)


def stop_items(p, pid, only=None):
    if not os.path.isdir(p.run):
        return
    for fname in sorted(os.listdir(p.run)):
        if not (fname.startswith(pid + ".") and fname.endswith(".pid")):
            continue
        name = fname[len(pid) + 1:-4]
        if only and name != only:
            continue
        proc = item_pid(p, pid, name)
        if proc:
            _outlive(p, pid, name, proc)
            for sig, wait in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 2.0)):
                try:
                    os.killpg(proc, sig)
                except OSError:
                    break
                end = time.time() + wait
                while time.time() < end and item_pid(p, pid, name):
                    time.sleep(0.2)
                if not item_pid(p, pid, name):
                    break
            print("Stopped %s %s" % (pid, name))
        try:
            os.unlink(os.path.join(p.run, fname))
        except OSError:
            pass


# ---- the link with the other machine (oc_link.py) ----------------------------------

# Runs like a plugin's startup item; no plugin id can start with "_".
LINK = {"id": "_link", "startup": [{"name": "server", "exec": "oc-plugin", "type": "service",
                                    "args": ["link", "--serve"], "delay": 0}]}


def start_link(p):
    # a printer looks for the SBC on its cable, and an SBC that has a token on the cable waits for it.
    # Most printers that run Klipper themselves have neither a link nor an SBC: nothing starts there
    if not oc_link.turned_off(p) and (p.tunneled or oc_link.load(p) or oc_link.token(p)):
        start_items(p, LINK, os.path.dirname(os.path.abspath(__file__)))


def cmd_link(p, a):
    """Link the printer and its SBC, or show the link."""
    if a.remove:
        stop_items(p, LINK["id"])
        oc_link.save(p, {"off": True})          # nor by themselves; oc-plugin link does it again
        print("Not linked any more. Run oc-plugin link --remove on %s too." % OTHER[p.host])
        return 0
    link = oc_link.load(p)
    if a.address:
        if p.host != "sbc":
            raise PluginError("run oc-plugin link without an address here, then link from the SBC")
        if not oc_link.ADDRESS_RE.match(a.address):
            raise PluginError("give the printer's address, like 192.168.1.50")
        key = re.sub(r"[\s-]", "", input("Key shown on the printer: ")).lower()
        if not re.match(r"^[0-9a-f]{32}$", key):
            raise PluginError("that's not a link key; run oc-plugin link on the printer to see it")
        link = {"key": key, "address": a.address, "port": oc_link.PORT}
        try:
            oc_link.call_json(link, p.host, "GET", "/link/status")
        except oc_link.LinkError as e:
            raise PluginError("not linked: %s" % e)
        stop_items(p, LINK["id"])
        oc_link.save(p, link)
        start_link(p)
    elif not link:
        if p.host == "sbc":
            if not oc_link.token(p):
                raise PluginError("not linked. After a restart of this SBC they link by themselves over the USB cable. "
                                  "Or run oc-plugin link on the printer; it shows what to run here")
            if oc_link.turned_off(p):
                os.unlink(oc_link.path(p))
            start_link(p)
            print("Not linked yet. They link by themselves over the USB cable, within a few minutes of the printer "
                  "being on and up to date")
            return 0
        oc_link.save(p, {"key": os.urandom(16).hex()})
        link = oc_link.load(p)
        start_link(p)
    if not link.get("address"):
        key = link["key"]
        print("With both up to date they link by themselves over the USB cable, within a few minutes. By hand:\n"
              "run this on the SBC, as your normal user:\n\n  oc-plugin link %s\n\nand give it this key:\n\n  %s\n\n"
              "Whoever has the key can manage the plugins on both machines."
              % ((local_networks() or ["<this printer's address>"])[0],
                 "-".join(key[i:i + 4] for i in range(0, len(key), 4))))
        return 0
    try:
        there = oc_link.call_json(link, p.host, "GET", "/link/status")
    except oc_link.LinkError as e:
        raise PluginError("linked, but %s" % e)
    print("Linked with %s: %s at %s" % (OTHER[p.host], there["name"], link["address"]))
    return 0


OTHER = {"sbc": "the printer", "printer": "the SBC"}


def run_there(p, argv):
    """oc-plugin --on: run a command on the other machine."""
    link = oc_link.load(p)
    if not link or not link.get("address"):
        raise PluginError("not linked with %s yet; run oc-plugin link" % OTHER[p.host])
    why = oc_link.check_remote(argv, sys.modules[__name__])
    if why:
        raise PluginError(why)
    try:
        r = oc_link.call_json(link, p.host, "POST", "/link/run", {"argv": argv}, timeout=oc_link.RUN_TIMEOUT + 60)
    except oc_link.LinkError as e:
        raise PluginError(str(e))
    sys.stdout.write(r["output"])
    return r["code"]


# ---- restarts ----------------------------------------------------------------

def _api(p, path, method="GET"):
    import urllib.request
    req = urllib.request.Request(p.url + path, method=method, data=b"" if method == "POST" else None)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def print_state(p):
    """standby, printing, paused...; None when Klipper doesn't say."""
    try:
        return _api(p, "/printer/objects/query?print_stats=state")["result"]["status"]["print_stats"]["state"]
    except Exception:
        return None


def tunnel_seen(p):
    """Has Klipper on this SBC ever reached the printer's boards? Only then are its settings a printer's:
    until the tunnel worked once they are examples, and nothing is copied either way."""
    if p.host != "sbc":
        return False
    if oc_config.read_status(p).get("tunnel"):
        return True
    try:
        if _api(p, "/printer/info")["result"]["state"] != "ready":
            return False
    except Exception:
        return False
    oc_config.write_status(p, tunnel=True)
    write_menu(p)                               # OC_CONFIG_SYNC is there from Klipper's next start
    return True


def say(p, text):
    """In the web page's console."""
    try:
        _api(p, "/printer/gcode/script?script=" + urllib.parse.quote('RESPOND PREFIX="OpenCreator:" MSG="%s"' % text),
             "POST")
    except Exception:
        pass


def restart(p, services):
    if not services or p.tunneled:
        return
    if p.later is not None:
        p.later |= set(services)
        return
    state = print_state(p)
    if state in ("printing", "paused"):
        print("Printer is %s: restart %s yourself when it's done." % (state, " and ".join(services)))
        return
    for s in ("klipper", "moonraker"):
        if s in services:
            try:
                _api(p, "/machine/services/restart?service=" + s, "POST")
                print("Restarting %s" % s)
            except Exception as e:
                print("Couldn't restart %s (%s); restart it yourself." % (s, e))


def cmd_restart_services(p, a):
    """The Restart button of the dialogs. Moonraker first: this may end together with Klipper."""
    p.later = None
    for name in ("moonraker", "klipper"):
        if name not in a.services:
            continue
        restart(p, {name})
        if name == "moonraker" and "klipper" in a.services:
            time.sleep(3)                       # it answers a moment longer
            end = time.time() + 60
            while time.time() < end:
                try:
                    _api(p, "/server/info")
                    break
                except Exception:
                    time.sleep(1)
    return 0


def services_for(m):
    out = set(m["restart"])
    if m["klippy_extras"] or m.get("klipper_config"):
        out.add("klipper")
    if m["moonraker_components"] or m.get("moonraker_config"):
        out.add("moonraker")
    return out


# ---- commands ----------------------------------------------------------------

def find(p, pid):
    for root in installed(p):
        try:
            if load_manifest(root)["id"] == pid:
                return root
        except PluginError:
            if os.path.basename(root) == pid:
                return root
    raise PluginError("%s is not installed" % pid)


def cmd_list(p, a):
    disabled = set(read_state(p)["disabled"])
    roots = installed(p)
    if not roots:
        print("No plugins installed (%s)" % p.plugins)
    for root in roots:
        try:
            m = load_manifest(root)
        except PluginError as e:
            print("%-20s BROKEN  %s" % (os.path.basename(root), e))
            continue
        info = git_info(root)
        problems = problems_here(p, m, warn=False)
        print("%-20s %-10s %-9s %s%s%s" % (m["id"], m["version"], "disabled" if m["id"] in disabled else "enabled",
                                           m["name"], "  [%s@%s]" % (info["branch"], info["commit"]) if info else "",
                                           "  (incompatible: %s)" % "; ".join(problems) if problems else ""))
        if m["id"] in BUILT_IN:
            print("%-20s not needed any more: OpenCreator has %s built in" % ("", BUILT_IN[m["id"]]))
    return 0


def cmd_install(p, a):
    src, ref = a.source, a.ref
    entry = None
    if not os.path.isdir(src) and ID_RE.match(src):
        entry = catalog_entry(p, src)
        src, ref = entry["url"], ref or entry.get("ref")
        problems = problems_here(p, entry)
        if problems and not a.force:
            raise PluginError("not installed: %s (--force installs it anyway)" % "; ".join(problems))
        if not entry["official"]:
            print("note: %s is unofficial: not made or checked by OpenCreator. Unofficial plugins can be dangerous "
                  "and can prevent printing" % entry["id"])
    os.makedirs(p.plugins, exist_ok=True)
    import tempfile
    work = tempfile.mkdtemp(dir=p.plugins, prefix=".install-")
    try:
        # named like the source: a ZMOD plugin's id is its repo name
        name = os.path.basename(src.rstrip("/\\"))
        name = (name[:-4] if name.endswith(".git") else name) or "plugin"
        stage = os.path.join(work, name)
        if os.path.isdir(src):
            shutil.copytree(src, stage, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        else:
            # full history: Moonraker's update manager doesn't like shallow clones
            args = ["clone"] + (["--branch", ref] if ref else []) + [src, stage]
            git(*args)
        m = load_manifest(stage)
        problems = problems_here(p, m, warn=entry is None)
        if problems and not a.force:
            raise PluginError("not installed: %s (--force installs it anyway)" % "; ".join(problems))
        if p.tunneled and services_for(m):
            print("warning: Klipper and Moonraker run on the SBC, so this plugin's parts for them aren't used here. "
                  "For those, run this on the SBC: oc-plugin install %s" % (m["id"] if entry else a.source))
        dest = os.path.join(p.plugins, m["id"])
        if os.path.exists(dest):
            raise PluginError("%s is already installed; use oc-plugin update %s" % (m["id"], m["id"]))
        os.rename(stage, dest)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    try:
        run_script(p, load_manifest(dest), dest, "install")
    except PluginError as e:   # a plugin whose install script failed isn't installed
        shutil.rmtree(dest, ignore_errors=True)
        raise PluginError("not installed: %s" % e)
    s = read_state(p)
    if m["id"] in s["disabled"]:
        s["disabled"].remove(m["id"])
        write_state(p, s)
    problems = sync(p)
    mine = [msg for msg in problems if msg.startswith(m["id"] + ":")]
    if mine:   # half-linked is worse than not installed
        shutil.rmtree(dest)
        sync(p)
        raise PluginError("not installed: " + "; ".join(msg.split(": ", 1)[1] for msg in mine))
    for msg in problems:
        print("warning: " + msg)
    print("Installed %s %s" % (m["name"], m["version"]))
    if m.get("happyscreen") and not os.path.isdir(p.screen):
        print("note: it has a part for HappyScreen, which isn't in %s" % p.screen)
    elif m.get("happyscreen"):
        print("Turn it on on the touchscreen: Settings, HappyPlugins")
    scripts = [s for s in ("install.sh", "uninstall.sh", "update.sh") if os.path.isfile(os.path.join(dest, s))]
    if m.get("zmod") and scripts:
        print("note: ZMOD plugin; its %s were not run (they expect ZMOD)" % ", ".join(scripts))
    if not a.no_restart:
        restart(p, services_for(m))
    start_items(p, m, dest)
    return 0


GITHUB_RE = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+?)(\.git)?/?$")


def follow_move(root):
    """When the plugin's GitHub repository was renamed or moved, uses its new address from now on. GitHub
    only forwards the old one until somebody makes a new repository with that name."""
    info = git_info(root)
    old = info and GITHUB_RE.match(info["origin"])
    if not old:
        return
    import urllib.error
    import urllib.request
    req = urllib.request.Request("https://github.com/" + old.group(1), method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            new = GITHUB_RE.match(r.geturl())
    except urllib.error.HTTPError:      # deleted or private: nothing to follow
        return
    if new and new.group(1).lower() != old.group(1).lower():
        url = "https://github.com/%s%s" % (new.group(1), old.group(2) or "")
        git("remote", "set-url", "origin", url, cwd=root)
        print("%s: its repository moved to %s" % (os.path.basename(root), url))


def follow_moves(p, tries=12, pause=10):
    """follow_move for every plugin, for those that only Fluidd or Mainsail updates. At boot the network and
    the clock (for https) take a moment, so it tries for two minutes."""
    left = installed(p)
    for n in range(tries):
        if n:
            time.sleep(pause)
        try:
            while left:
                follow_move(left[0])
                left.pop(0)
            return
        except (OSError, PluginError) as e:
            why = e
    print("note: couldn't check whether plugins moved: %s" % why, file=sys.stderr)


def pull(root):
    """Fast-forwards a plugin checkout. When the plugin's repository was rewritten from scratch (its new
    history shares no commit with this checkout, e.g. one fresh commit force-pushed over the old ones),
    follows the new history instead of failing on every update: fetch and reset to the remote branch.
    Anything else that stops the fast-forward (no network, local commits) still fails as before, and a
    checkout with edits to tracked files is never reset; untracked files (settings, data) stay either way."""
    try:
        git("pull", "--ff-only", cwd=root)
        return
    except PluginError as e:
        pulled = e
    branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=root)
    if branch == "HEAD":
        raise pulled
    git("fetch", "origin", cwd=root)
    remote = "origin/" + branch
    try:
        git("merge-base", "HEAD", remote, cwd=root)
    except PluginError:
        pass                          # no common commit: the history was replaced
    else:
        raise pulled
    if git("status", "--porcelain", "--untracked-files=no", cwd=root):
        raise PluginError("%s: the plugin's history was rewritten and this copy has local changes; "
                          "reinstall it to update" % os.path.basename(root))
    git("reset", "--hard", remote, cwd=root)
    print("%s: its history was rewritten upstream; now following %s" % (os.path.basename(root), remote))


def cmd_update(p, a):
    roots = installed(p) if a.id is None else [find(p, a.id)]
    services = set()
    for root in roots:
        if not git_info(root):
            print("%s: not a git checkout, reinstall it to update" % os.path.basename(root))
            continue
        before = git("rev-parse", "HEAD", cwd=root)
        try:
            follow_move(root)
        except OSError:
            pass                                # no network: pull says so
        pull(root)
        if git("rev-parse", "HEAD", cwd=root) != before:
            try:
                m = load_manifest(root)
                problems = problems_here(p, m)
                if problems and not a.force:
                    raise PluginError("; ".join(problems))
            except PluginError as e:
                # the old version keeps running rather than a broken or incompatible new one
                git("reset", "--hard", before, cwd=root)
                print("%s: not updated (new version: %s); kept %s"
                      % (os.path.basename(root), e, before[:7]))
                continue
            print("Updated %s to %s" % (m["id"], m["version"]))
            services |= services_for(m)
            stop_items(p, m["id"])
            run_script(p, m, root, "update", required=False)
            if m["id"] not in read_state(p)["disabled"]:
                start_items(p, m, root)
        else:
            print("%s is up to date" % os.path.basename(root))
    for msg in sync(p):
        print("warning: " + msg)
    if not a.no_restart:
        restart(p, services)
    return 0


def cmd_remove(p, a):
    root = find(p, a.id)
    stop_items(p, a.id)
    try:
        m = load_manifest(root)
        services = services_for(m)
        run_script(p, m, root, "uninstall", required=False)
    except PluginError:
        services = {"klipper", "moonraker"}
    shutil.rmtree(root)
    if not a.keep_data:
        shutil.rmtree(os.path.join(p.data, a.id), ignore_errors=True)
    s = read_state(p)
    if a.id in s["disabled"]:
        s["disabled"].remove(a.id)
        write_state(p, s)
    sync(p)
    print("Removed %s" % a.id)
    if not a.no_restart:
        restart(p, services)
    return 0


def cmd_enable(p, a, enable=True):
    m = load_manifest(find(p, a.id))
    s = read_state(p)
    if enable and m["id"] in s["disabled"]:
        s["disabled"].remove(m["id"])
    elif not enable and m["id"] not in s["disabled"]:
        s["disabled"].append(m["id"])
    write_state(p, s)
    for msg in sync(p):
        print("warning: " + msg)
    print("%s %s" % ("Enabled" if enable else "Disabled", m["id"]))
    if not a.no_restart:
        restart(p, services_for(m))
    if enable:
        start_items(p, m, find(p, a.id))
    else:
        stop_items(p, m["id"])
    return 0


def _with_items(p, a):
    """(id, root, manifest) for a.id, or every enabled plugin with startup items."""
    disabled = set(read_state(p)["disabled"])
    out = []
    for root in ([find(p, a.id)] if a.id else installed(p)):
        try:
            m = load_manifest(root)
        except PluginError as e:
            print("warning: %s: %s" % (os.path.basename(root), e))
            continue
        if m.get("startup") and (a.id or m["id"] not in disabled):
            out.append((m["id"], root, m))
    return out


def cmd_start(p, a):
    if not a.id:
        start_link(p)
    for pid, root, m in _with_items(p, a):
        start_items(p, m, root, a.item)
    return 0


def cmd_stop(p, a):
    if not a.id:
        stop_items(p, LINK["id"])
    for pid, root, m in _with_items(p, a):
        stop_items(p, pid, a.item)
    return 0


def cmd_restart(p, a):
    if not a.id:
        stop_items(p, LINK["id"])
        start_link(p)
    for pid, root, m in _with_items(p, a):
        stop_items(p, pid, a.item)
        start_items(p, m, root, a.item)
    return 0


def cmd_status(p, a):
    rows = _with_items(p, a)
    if not rows:
        print("No plugin has startup items")
    for pid, root, m in rows:
        for item in m["startup"]:
            proc = item_pid(p, pid, item["name"])
            print("%-20s %-12s %-8s %s  log: %s" % (pid, item["name"], item["type"],
                                                    "running (%d)" % proc if proc else "stopped",
                                                    log_path(p, pid, item["name"])))
    return 0


def _tail(path, lines):
    """The last lines of a log, reaching into the rotated .1 copy if the current one is short."""
    text = b""
    for part in (path + ".1", path):
        try:
            with open(part, "rb") as f:
                text += f.read()
        except OSError:
            pass
    return text.decode("utf-8", "replace").splitlines()[-lines:] if lines > 0 else []


def cmd_logs(p, a):
    root = find(p, a.id)
    m = load_manifest(root)
    items = [i for i in m["startup"] if not a.item or i["name"] == a.item]
    if a.item and not items:
        raise PluginError("%s has no startup item %s" % (m["id"], a.item))
    if not items:
        print("%s has no startup items, so it keeps no logs" % m["id"])
        return 0
    if a.follow and len(items) > 1:
        raise PluginError("--follow needs one item: oc-plugin logs %s <%s>"
                          % (m["id"], "|".join(i["name"] for i in items)))
    for item in items:
        path = log_path(p, m["id"], item["name"])
        if len(items) > 1:
            print("==> %s %s (%s) <==" % (m["id"], item["name"], path))
        if not os.path.exists(path) and not os.path.exists(path + ".1"):
            print("(no log yet: %s)" % path)
            continue
        for line in _tail(path, a.lines):
            print(line)
    if a.follow:
        path = log_path(p, m["id"], items[0]["name"])
        pos = os.path.getsize(path) if os.path.exists(path) else 0
        try:
            while True:
                time.sleep(0.5)
                try:
                    size = os.path.getsize(path)
                except OSError:
                    continue
                if size < pos:   # rotated or truncated
                    pos = 0
                if size > pos:
                    with open(path, "rb") as f:
                        f.seek(pos)
                        sys.stdout.write(f.read().decode("utf-8", "replace"))
                        sys.stdout.flush()
                    pos = size
        except KeyboardInterrupt:
            pass
    return 0


def cmd_search(p, a):
    term = (a.term or "").lower()
    have = set()
    for root in installed(p):
        try:
            have.add(load_manifest(root)["id"])
        except PluginError:
            have.add(os.path.basename(root))
    catalog = load_catalog(p)
    if os.path.isfile(p.menu):
        write_menu(p)
    found = [e for e in catalog
             if term in " ".join(str(e.get(k, "")) for k in ("id", "name", "description", "author")).lower()]
    if not found:
        print("Nothing in the catalog matches %r" % a.term if term else "The plugin catalog is empty")
    w = max([20] + [len(e["id"]) + 1 for e in found])
    for official, heading in ((True, "Official"), (False, "Unofficial (not made or checked by OpenCreator; unofficial "
                                                           "plugins can be dangerous and can prevent printing)")):
        group = [e for e in found if e["official"] == official]
        if not group:
            continue
        print("\n%s\n%s" % (heading, "-" * len(heading)))
        for e in group:
            problems = problems_here(p, e, warn=False)
            status = ("installed" if e["id"] in have else
                      "incompatible: " + "; ".join(problems) if problems else "")
            print("%-*s %-32s %s" % (w, e["id"], e.get("name", e["id"]), status))
            print("%-*s runs on: %s" % (w, "", runs_on_text(e)))
            for key in ("description", "url", "note"):
                if e.get(key):
                    print("%-*s %s" % (w, "", e[key]))
    if found:
        print("\nInstall one with: oc-plugin install <id>")
    return 0


def cmd_boot(p, a):
    """At boot (startup.sh): start every enabled plugin's startup items, then refresh the catalog
    the OC_PLUGIN_MARKET dialog shows, and follow plugins whose repository moved. The next Moonraker
    start puts a new address in its config (sync)."""
    a.id, a.item = None, None
    status = cmd_start(p, a)
    if p.tunneled:                              # elsewhere every Klipper start does it
        sync(p)
    try:
        load_catalog(p)
        write_menu(p)
    except Exception as e:
        print("note: couldn't refresh the plugin marketplace: %s" % e, file=sys.stderr)
    follow_moves(p)
    return status


def cmd_moonraker(p, a):
    """Tunneled printers: show, set or find the SBC's Moonraker, which plugins get as OC_MOONRAKER_URL."""
    if a.url:
        url = a.url.rstrip("/")
        if not re.match(r"https?://[^/\s]+$", url):
            raise PluginError("give a URL like http://192.168.1.50:7125")
        save_url(p, url)
    elif a.find or a.scan:
        saved = _first_line(p.url_file)
        if a.find and saved and is_tunnel_moonraker(saved):
            print(saved)
            return 0
        tunnels = find_tunnels()
        urls = [u for u, _ in tunnels]
        if not tunnels:
            print("No OpenCreator tunnel SBC answered on port %d" % MOONRAKER_PORT, file=sys.stderr)
            return 1
        if len(tunnels) == 1:
            url = urls[0]
        elif a.find and saved in urls:
            url = saved
        elif sys.stdin.isatty():
            url = choose(tunnels)
            if not url:
                return 1
        else:
            print("Found %d tunnel SBCs; pick one with oc-plugin moonraker URL:" % len(tunnels), file=sys.stderr)
            for url, name in tunnels:
                print("  %s%s" % (url, "  (%s)" % name if name else ""), file=sys.stderr)
            return 2
        if url != saved:
            save_url(p, url)
    print(p.url)
    return 0


def cmd_sync(p, a):
    problems = sync(p, klipper=a.only != "moonraker", moonraker=a.only != "klipper")
    for msg in problems:
        print("warning: " + msg)
    return 1 if problems else 0


# ---- jobs ----------------------------------------------------------------------
#
# --job: started by Klipper for the dialogs and macros (oc_plugin_menu.py), one at a time. It leaves
# the restarts to a button, as the screen has to say how it went first.

def start_job(p):
    # Klipper's place on the processor and in memory isn't for this or the programs it starts
    for undo in (lambda: os.setpriority(os.PRIO_PROCESS, 0, 0),
                 lambda: os.sched_setaffinity(0, range(os.cpu_count())),
                 lambda: _write_in_place("/proc/self/oom_score_adj", "0")):
        try:
            undo()
        except OSError:
            pass
    os.makedirs(p.plugins, exist_ok=True)
    lock = open(os.path.join(p.plugins, ".job.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise PluginError("something else is still being changed")
    for out in (sys.stdout, sys.stderr):
        if hasattr(out, "reconfigure"):
            out.reconfigure(line_buffering=True)
    p.later = set()
    return lock


def end_job(p):
    """Tells the dialog what has to restart."""
    _write(os.path.join(p.plugins, ".job.json"), json.dumps({"restart": sorted(p.later or ())}))


def _write_in_place(path, text):
    with open(path, "w") as f:
        f.write(text)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="oc-plugin", description="Install and manage OpenCreator plugins.")
    ap.add_argument("--on", choices=("printer", "sbc"),
                    help="run the command on this one of a linked printer and SBC")
    ap.add_argument("--job", action="store_true", help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list", help="show installed plugins")
    i = sub.add_parser("install", help="install from the catalog, a git URL or a local folder")
    i.add_argument("source", help="catalog id (see search), git URL or folder")
    i.add_argument("--ref", help="branch or tag to install")
    u = sub.add_parser("update", help="pull the newest version of one or all plugins")
    u.add_argument("id", nargs="?")
    for parser in (i, u):
        parser.add_argument("--force", action="store_true",
                            help="install even if the plugin says it isn't made for this printer")
    se = sub.add_parser("search", help="list the plugin catalog, or the entries matching a word")
    se.add_argument("term", nargs="?")
    lg = sub.add_parser("logs", help="show a plugin's startup item logs")
    lg.add_argument("id")
    lg.add_argument("item", nargs="?", help="only this startup item")
    lg.add_argument("-n", "--lines", type=int, default=50, help="how many lines (default 50)")
    lg.add_argument("-f", "--follow", action="store_true", help="keep printing new lines")
    r = sub.add_parser("remove", help="uninstall a plugin")
    r.add_argument("id")
    for name in ("enable", "disable"):
        e = sub.add_parser(name, help="%s a plugin without removing it" % name)
        e.add_argument("id")
    s = sub.add_parser("sync", help="redo the links and includes (run at every Klippy/Moonraker start)")
    s.add_argument("--only", choices=("klipper", "moonraker"))
    for name, text in (("start", "start startup items"), ("stop", "stop startup items"),
                       ("restart", "restart startup items"), ("status", "show startup items")):
        c = sub.add_parser(name, help="%s (one plugin, or all enabled ones)" % text)
        c.add_argument("id", nargs="?")
        if name != "status":
            c.add_argument("item", nargs="?", help="only this startup item")
    mr = sub.add_parser("moonraker", help="tunneled printers: show, set or find the SBC's Moonraker URL")
    mr.add_argument("url", nargs="?", help="set it, e.g. http://192.168.1.50:7125")
    mr.add_argument("--find", action="store_true",
                    help="keep the saved SBC if it answers, else look for it on the network and save it")
    mr.add_argument("--scan", action="store_true",
                    help="list every tunnel SBC on the network and pick one")
    ln = sub.add_parser("link", help="link the printer and its SBC, or show the link")
    ln.add_argument("address", nargs="?", help="on the SBC: the printer's address")
    ln.add_argument("--remove", action="store_true", help="undo the link on this machine")
    sub.add_parser("restart-services").add_argument("services", nargs="+", choices=("klipper", "moonraker"))
    sub.add_parser("boot", help="start every enabled plugin's startup items (run by startup.sh at boot)")
    r.add_argument("--keep-data", action="store_true", help="keep the plugin's data folder")
    for parser in (i, u, r) + tuple(sub.choices[n] for n in ("enable", "disable")):
        parser.add_argument("--no-restart", action="store_true", help="don't restart Klipper/Moonraker")
    os.environ.pop("OC_PROGRAM", None)          # says which program the oc-plugin script starts: this one
    argv = list(sys.argv[1:] if argv is None else argv)
    a = ap.parse_args(argv)
    p = Paths()
    cmds = {"list": cmd_list, "install": cmd_install, "update": cmd_update, "remove": cmd_remove,
            "enable": cmd_enable, "disable": lambda p, a: cmd_enable(p, a, False), "sync": cmd_sync,
            "start": cmd_start, "stop": cmd_stop, "restart": cmd_restart, "status": cmd_status, "boot": cmd_boot,
            "search": cmd_search, "logs": cmd_logs, "moonraker": cmd_moonraker, "link": cmd_link,
            "restart-services": cmd_restart_services}
    if a.cmd not in cmds:
        ap.print_help()
        return 2
    try:
        lock = start_job(p) if a.job else None
        if a.on and a.on != p.host:
            return run_there(p, argv[argv.index(a.cmd):])
        code = cmds[a.cmd](p, a)
        if lock:
            end_job(p)
        return code
    except PluginError as e:
        print("error: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
