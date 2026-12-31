# Keeps the settings of a tunneled printer and its SBC the same: calibrations, tool offsets, the
# switches and what the owner changed in the configs. Klipper runs on the SBC, so its settings are
# copied to the config the printer has for running Klipper itself, over the link (oc_link.py). The
# other way, for an SBC that is new, is OC_CONFIG_SYNC FROM=PRINTER.
#
# The two are not the same files: paths, serial ports and a few sections differ, and either may
# have a newer template. So what goes over is what differs from the template the file came from,
# section by section, and it is put into the other machine's own template.
#
# After an idea of pappicio's: his OC Config Sync compares the two in the browser, line by line.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import fnmatch
import json
import os
import re
import shutil
import time

# the printer's path, the SBC's: as tools/sync_configs.py in opencreator-tunnel has them
PATHS = (
    ("/usr/data/opencreator/klipper/klippy-env/bin/python", "$HOME/klippy-env/bin/python"),
    ("/usr/data/opencreator/moonraker/", "$HOME/opencreator-tunnel/pi/moonraker/"),
    ("/usr/data/opencreator/klipper/config", "~/printer_data/config"),
    ("/usr/data/firmwareRes/config/", "~/printer_data/config/firmwareRes/"),
    ("/usr/data/power_loss_recovery.json", "~/printer_data/power_loss_recovery.json"),
    ("/usr/data/gcodes", "~/printer_data/gcodes"),
)
# Of one machine only, or no settings: backups, the screens, what an update writes itself
LEFT_OUT = ("printer.model.cfg", "happyscreen*.cfg", "grumpyscreen*.cfg", "printer-[0-9]*.cfg", "plugins/*",
            "*backup*", ".*", "*/.*")
# Files that Klipper writes: they go over whole
WHOLE = ("c5_misc_variables.cfg", "AFC/AFC.var.unit")
OFFSETS = ("extruder.json", "test.json", "zoffset.json")
PRINTER_OFFSETS = "/usr/data/firmwareRes/config"
# A changed section with one of these is about the machine it is on
OF_A_MACHINE = re.compile(r"/dev/|/home/|/usr/data/|/usr/prog/|/opt/|\$HOME|~/|temperature_host|host_mcu")
SAVED = "#*# <---------------------- SAVE_CONFIG"
KEEP_BACKUPS = 10


def _read(path):
    with open(path, encoding="utf-8", errors="surrogateescape", newline="") as f:
        return f.read().replace("\r\n", "\n")


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".oc-new"
    with open(tmp, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def to_printer(text):
    for printer, sbc in PATHS:
        text = text.replace(os.path.expanduser(sbc.replace("$HOME", "~")), printer).replace(sbc, printer)
    return text


def to_sbc(text):
    for printer, sbc in PATHS:
        text = text.replace(printer, sbc)
    return text


# ---- a config as sections ---------------------------------------------------------

def split_saved(text):
    """(the config, Klipper's SAVE_CONFIG block)"""
    at = text.find(SAVED)
    return (text, "") if at < 0 else (text[:at], text[at:])


def sections(text):
    """[(key, text)] that joined are the file. The comments over a header belong to it, and a header
    that comes twice has a number in its key."""
    out, seen, lines, key, above = [], {}, [], "", []
    for line in text.splitlines(True):
        found = re.match(r"\[([^\]]+)\]", line)
        if found:
            out.append((key, "".join(lines)))
            name = " ".join(found.group(1).split())
            seen[name] = seen.get(name, 0) + 1
            key = name if seen[name] == 1 else "%s#%d" % (name, seen[name])
            lines, above = above + [line], []
        elif line.startswith("#"):
            above.append(line)
        else:
            lines += above + [line]
            above = []
    out.append((key, "".join(lines + above)))
    return out


def _plain(text):
    return [line.rstrip() for line in (text or "").splitlines() if line.strip()]


def _options(text):
    """{option: its lines} of a section; what is no option is under None."""
    out, name = {}, None
    for line in text.splitlines(True):
        found = re.match(r"([A-Za-z_][\w ]*?)\s*[:=]", line)
        if found:
            name = found.group(1).lower()
        elif line.startswith(("#", "[")) or not line.strip():
            out.setdefault(None, []).append(line)
            continue
        out.setdefault(name, []).append(line)
    return out


def _merge_options(base, live, target):
    """A section that is not the same on both machines: only the options that were changed."""
    old, new, out = _options(base), _options(live), _options(target)
    text = target
    for name in new.keys() | old.keys():
        if name is None or _plain("".join(old.get(name, []))) == _plain("".join(new.get(name, []))):
            continue
        there, wanted = "".join(out.get(name, [])), "".join(new.get(name, []))
        if there and text.count(there) == 1:
            text = text.replace(there, wanted)
        elif wanted and not there:
            body = text.rstrip("\n")
            text = body + "\n" + wanted.rstrip("\n") + "\n" + text[len(body) + 1:]
    return text


def merge(base, live, target):
    """What differs between base and live, put into target: (text, [sections that stay here])."""
    old, new = dict(sections(base)), sections(live)
    have, left = dict(sections(target)), []
    order = list(have)
    changed = [key for key, text in new if _plain(old.get(key)) != _plain(text)]
    changed += [key for key in old if key not in dict(new)]
    fresh = dict(new)
    for key in changed:
        was, wanted = old.get(key, ""), fresh.get(key, "")
        lines = set(_plain(wanted)) ^ set(_plain(was))
        if any(OF_A_MACHINE.search(line) for line in lines if not line.lstrip().startswith("#")):
            left.append(key)
            continue
        if key not in fresh:
            if _plain(have.get(key)) == _plain(was):
                have.pop(key, None)
        elif key in have:
            now = have[key]
            text = wanted if _plain(now) == _plain(was) else _merge_options(was, wanted, now)
            have[key] = text.rstrip("\n") + now[len(now.rstrip("\n")):]     # as far from the next as it was
        elif not was:                       # behind the one it is behind there
            names = [name for name, _ in new]
            before = next((n for n in reversed(names[:names.index(key)]) if n in order), None)
            order.insert(order.index(before) + 1 if before is not None else len(order), key)
            have[key] = wanted
    out = ""
    for key in order:
        if key in have:
            if out and not out.endswith("\n"):
                out += "\n"
            out += have[key]
    return out, left


def keep_own(template, here, text, there):
    """text with what was changed here and the other machine can't know: sections it doesn't have
    (there: its template's), and what is about the machine."""
    first, own = dict(sections(template)), dict(sections(here))
    mine = set(merge(template, here, template)[1])
    mine |= {key for key in first if key not in there and _plain(own.get(key)) != _plain(first[key])}
    if not mine:
        return text
    parts = [(key, own.get(key, "") if key in mine else part) for key, part in sections(text)]
    parts += [(key, part) for key, part in sections(here) if key in mine and key not in dict(parts)]
    out = ""
    for _, part in parts:
        out += ("\n" if out and not out.endswith("\n") else "") + part
    return out


# ---- one machine's settings --------------------------------------------------------

def _names(config):
    for folder, folders, files in os.walk(config):
        folders[:] = sorted(f for f in folders if not f.startswith("."))
        for name in sorted(files):
            rel = os.path.relpath(os.path.join(folder, name), config).replace(os.sep, "/")
            if rel in WHOLE or name.endswith(".cfg") and not any(fnmatch.fnmatch(rel, one) for one in LEFT_OUT):
                yield rel


def offsets_folder(p):
    return os.path.join(p.config, "firmwareRes") if p.host == "sbc" else \
        os.environ.get("OC_OFFSETS_DIR", PRINTER_OFFSETS)


def stamp(p):
    """Changes when a file does; cheap enough to look at every minute."""
    out = []
    for path in [os.path.join(p.config, rel) for rel in _names(p.config)] + \
            [os.path.join(offsets_folder(p), name) for name in OFFSETS]:
        try:
            s = os.stat(path)
            out.append((path, s.st_mtime_ns, s.st_size))
        except OSError:
            pass
    return out


def _template(p, rel):
    """The template this file was last brought up to date with, by the updater; None for one of the owner's."""
    try:
        return _read(os.path.join(p.config, ".opencreator-updater", "base", rel))
    except OSError:
        return None


def _as_shipped(p, name, text):
    """An SBC starts with example tool offsets, which are no printer's own."""
    try:
        pi = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        shipped = _read(os.path.join(pi, "config", "firmwareRes", name))
        return p.host == "sbc" and json.loads(shipped) == json.loads(text)
    except (OSError, ValueError):
        return False


def gather(p):
    """What the other machine needs to know, with the printer's paths."""
    neutral = to_printer if p.host == "sbc" else (lambda text: text)
    files, offsets, plain = {}, {}, {}
    for rel in _names(p.config):
        try:
            live = _read(os.path.join(p.config, rel))
        except OSError:
            continue
        base = None if rel in WHOLE else _template(p, rel)
        if base is not None and base == live:
            plain[rel] = [key for key, _ in sections(base)]
            continue
        files[rel] = {"live": neutral(live), "base": None if base is None else neutral(base)}
    for name in OFFSETS:
        try:
            text = _read(os.path.join(offsets_folder(p), name))
            json.loads(text)
        except (OSError, ValueError):
            continue
        if not _as_shipped(p, name, text):
            offsets[name] = text
    return {"files": files, "offsets": offsets, "plain": plain}


def _state(p):
    return os.path.join(p.config, ".oc-config-sync")


def _backup(p, paths):
    folder = os.path.join(_state(p), time.strftime("%Y-%m-%d_%H-%M-%S"))
    for path in paths:
        if os.path.exists(path):
            inside = os.path.relpath(path, p.config)
            to = os.path.join(folder, os.path.basename(path) if inside.startswith("..") else inside)
            os.makedirs(os.path.dirname(to), exist_ok=True)
            shutil.copy2(path, to)
    old = sorted(n for n in os.listdir(_state(p)) if re.match(r"\d{4}-", n)) if os.path.isdir(_state(p)) else []
    for name in old[:-KEEP_BACKUPS]:
        shutil.rmtree(os.path.join(_state(p), name), ignore_errors=True)


def _good_path(rel):
    return isinstance(rel, str) and not os.path.isabs(rel) and ".." not in rel.split("/") and \
        (rel in WHOLE or rel.endswith(".cfg") and not any(fnmatch.fnmatch(rel, one) for one in LEFT_OUT))


def apply(p, given, sure=False):
    """Put the other machine's settings into this one's config.
    {"changed": [files], "left": [what is this machine's own business]}, or the first time, before anything
    is replaced that the owner changed here: {"ask": [files]}."""
    if not os.path.isfile(os.path.join(p.config, "printer.cfg")):
        return {"none": True}               # it never ran Klipper itself
    mine = to_sbc if p.host == "sbc" else (lambda text: text)
    met = os.path.join(_state(p), "met")
    writes, left = {}, []
    for rel, one in sorted(given["files"].items()):
        if not _good_path(rel):
            continue
        path = os.path.join(p.config, rel)
        live, base = one["live"], one["base"]
        whole = rel in WHOLE
        try:
            here = _read(path)
        except OSError:
            here = None
        template = None if whole else _template(p, rel)
        if not whole and (base is None) != (template is None):
            if here is not None:
                left.append(rel)            # one of the two doesn't say what was changed in it
                continue
            if base is not None:
                continue                    # a file this kind of install doesn't have
        body, saved = split_saved(live)
        if whole or base is None:
            text = mine(body)
            if not whole and here != text and any(OF_A_MACHINE.search(line) for line in _plain(body)
                                                  if not line.startswith("#")):
                left.append(rel)
                continue
        else:
            # the paths that OpenCreator's own files have are the same after this
            text, stay = merge(split_saved(base)[0], body, to_printer(split_saved(template)[0])
                               if p.host == "sbc" else split_saved(template)[0])
            text = mine(text)
            left += ["%s [%s]" % (rel, key) for key in stay]
            if here is not None:
                text = keep_own(split_saved(template)[0], split_saved(here)[0], text, dict(sections(base)))
        if saved:
            text = text.rstrip("\n") + "\n\n" + saved
        if here is None or _plain(text) != _plain(here):
            writes[path] = text
    for rel, there in given["plain"].items():   # as it came there: here too
        template, path = _template(p, rel) if _good_path(rel) else None, os.path.join(p.config, rel)
        if template is None or not os.path.exists(path):
            continue
        here = _read(path)
        text = keep_own(template, split_saved(here)[0], template, there)
        if _plain(here) != _plain(text):
            writes[path] = text
    for name, text in given["offsets"].items():
        path = os.path.join(offsets_folder(p), name)
        if name not in OFFSETS or not os.path.isdir(offsets_folder(p)):
            continue
        json.loads(text)
        if not os.path.exists(path) or _read(path) != text:
            writes[path] = text
    names = {path: os.path.basename(path) if os.path.relpath(path, p.config).startswith("..")
             else os.path.relpath(path, p.config).replace(os.sep, "/") for path in writes}
    if not sure and not os.path.exists(met):
        own = [rel for path, rel in names.items() if os.path.exists(path) and _read(path) != _template(p, rel)]
        if own:
            return {"ask": sorted(own)}
    if writes:
        _backup(p, writes)
        for path, text in writes.items():
            _write(path, text)
    if not os.path.exists(met):
        _write(met, "")
    return {"changed": sorted(names.values()), "left": left}


# ---- keeping up --------------------------------------------------------------------

def _status_file(p):
    return os.path.join(p.plugins, ".config-sync.json")


def read_status(p):
    """{"tunnel": it was used once, "auto": bool, "when": seconds, "changed", "left", "ask", "none"} of the last time."""
    try:
        with open(_status_file(p)) as f:
            status = json.load(f)
        return status if isinstance(status, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(p, **new):
    _write(_status_file(p), json.dumps(dict(read_status(p), **new)))


def remember(p, got):
    write_status(p, when=int(time.time()), changed=got.get("changed", []), left=got.get("left", []),
                 ask=got.get("ask", []), none=bool(got.get("none")))
    return got


class Follower:
    """In the link's server on the SBC: sends the settings over after a change, once the files have
    been left alone from one look to the next."""

    def __init__(self, p, send, tunnel, busy, say):
        self.p, self.send, self.tunnel, self.busy, self.say = p, send, tunnel, busy, say
        self.seen = self.sent = None
        self.asked = False

    def look(self):
        if not self.tunnel():
            return
        now, before = stamp(self.p), self.seen
        self.seen = now
        if now != before or now == self.sent or read_status(self.p).get("auto") is False or self.busy():
            return
        got = remember(self.p, self.send(gather(self.p)))
        self.sent = now
        if got.get("ask") and not self.asked:
            self.asked = True
            self.say("The printer has settings of its own, so nothing was copied there yet. OC_CONFIG_SYNC shows the choices.")
