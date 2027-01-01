#!/usr/bin/env python3
# OpenCreator updater: merges config template updates into the live Klipper
# config, keeping the user's own edits and the printer's SAVE_CONFIG
# calibration. One file for both installs: the printer SoC
# (99-opencreator-updater.sh, "soc") and tunnel SBCs (opencreator-tunnel's
# pi/opencreator-updater, "pi"). opencreator-tunnel keeps an identical copy.
# How it works: config-docs/UPDATER.md in opencreator-fs.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.request
from pathlib import Path

# Bumped when a one-time migration must run again on every config (v2:
# re-recover bases from git history, after some installs got wrong ones).
MERGE_VERSION = "2"
# A git clone or fetch is stopped after this long. Where the network drops
# packets (a printer kept off the internet) git otherwise waits out the kernel's
# connect timeout, over two minutes, every time.
NET_TIMEOUT = 300
# A step that failed on the network waits this long before it is tried again,
# doubling each time up to RETRY_MOST; a new commit or changed configs retry at once.
RETRY_FIRST = 120
RETRY_MOST = 6 * 3600
SAVE_CONFIG = re.compile(rb"^#\*# <-* SAVE_CONFIG -*>", re.M)
# Exactly as Klipper writes it: it ignores a block under any other.
SAVE_HEADER = ("#*# <---------------------- SAVE_CONFIG ---------------------->\n"
               "#*# DO NOT EDIT THIS BLOCK OR BELOW. The contents are auto-generated.\n#*#\n")
# "--urgent" at the end of a line of an opencreator-fs commit message (also
# "--urgent -nover"): configs that conflict take the update anyway (the user's
# copy is kept as <file>.mine). For fixes a half-merged config would break,
# like a macro one file calls and a conflicted file defines. Only at the end
# of a line, so a message that merely mentions the flag doesn't trigger it.
URGENT = re.compile(rb"(^|\s)--urgent([ \t]+-nover)?[ \t]*$", re.M)
MOONRAKER = "http://127.0.0.1:7125"
# oc_plugin.py (the plugin manager) adds this to printer.cfg; no template has it.
PLUGIN_INCLUDE = b"[include plugins/*.cfg]"
# Print states where Kalico and MCU updates may run (with every heater off).
IDLE_STATES = ("standby", "complete", "cancelled", "error")
# Configs Klippy rewrites while it runs (save_variables): not a hand fix of a
# conflict, so they don't re-run a conflicted merge (nor wake the watcher).
KLIPPY_WRITTEN = ("c5_misc_variables.cfg",)
# Network git on the SoC (256 MB units have ~76-115 MB free and no swap): small
# caches and one thread, so a fetch that has to check many objects stays small,
# and a data limit, so one that still grows fails at once instead of making the
# kernel evict Klippy's code for minutes. A --depth 1 fetch needs ~9 MB.
GIT_LOWMEM = ("-c", "pack.threads=1", "-c", "core.deltaBaseCacheLimit=4m",
              "-c", "core.packedGitWindowSize=4m", "-c", "core.packedGitLimit=32m",
              "-c", "core.bigFileThreshold=4m", "-c", "gc.auto=0", "-c", "maintenance.auto=false")
GIT_DATA_LIMIT = 64 << 20


def _lowmem_child():
    """In a network git child, before exec: the data limit, a low priority,
    and the kernel's OOM killer picks it before Klippy or Moonraker."""
    import resource
    resource.setrlimit(resource.RLIMIT_DATA, (GIT_DATA_LIMIT, GIT_DATA_LIMIT))
    os.nice(10)
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("1000")
    except OSError:
        pass


# printer SoC
OCDIR = Path("/usr/data/opencreator")
SOC_CONFIG = OCDIR / "klipper" / "config"
SOC_CLONE = OCDIR / "opencreator-fs"
SOC_KLIPPER = OCDIR / "klipper" / "klipper"
FS_GIT_URL = "https://github.com/FlashForge-C5-Modding-Group/opencreator-fs.git"
LOOPSCRIPT_PARTS = ("startup", "firmware", "tunneled", "moonraker", "fluidd", "plugin-manager",
                    "mcu-flash")
NGINX_CONF_D = Path("/usr/data/nginx/conf.d")
GRUMPYSCREEN_DIR = Path("/usr/data/grumpyscreen")
# The login banner and prompt (startup/scripts/03-login.sh links it at boot)
PROFILE_LINK = Path("/etc/profile.d/opencreator.sh")
FIRMWARE_EXE = Path("/usr/prog/PROGRAM/software/firmwareExe")
# Stock's read-only S11 runs it at every boot, see config-docs/CREATOR5_EARLY_BOOT.md
EARLY_HOOK = Path("/usr/prog/module/driver.sh")
STOCK_STARTUP = (Path("/usr/prog/app_startup.sh"), Path("/usr/prog/PROGRAM/runFirmwareExe.sh"))
SOC_LOG = Path("/tmp/opencreator-updater.log")
# off, manual or auto, from updates.conf in the config folder (read every minute).
# No file or no mode is auto: an update from Fluidd/Mainsail installs right away.
# A value that isn't one of the three is manual: whoever wrote it wanted a change,
# so a typo doesn't install anything they didn't ask for.
UPDATE_MODES = ("off", "manual", "auto")
DEFAULT_MODE = "auto"
UNKNOWN_MODE = "manual"
UPDATES_CONF = "updates.conf"
UPDATES_CONF_TEXT = """\
# OpenCreator updates, read every minute:
#   off     nothing is updated, and the updater makes no network connections
#   manual  an update Moonraker downloaded is only installed when you run OC_UPDATE
#   auto    an update Moonraker downloaded is installed right away
# Installing covers configs, OpenCreator's startup files, Kalico and the MCU
# firmware. A value other than these three counts as manual.
mode: auto
"""
# OC_UPDATE (commands/oc-update) leaves this; in /tmp, so it doesn't outlive a reboot.
UPDATE_REQUEST = Path("/tmp/opencreator-update.request")
# What one check (soc --tick) leaves for the next: backoffs, the last conflict,
# what was announced, and "due", the /proc/uptime second the shell watcher
# (99-opencreator-updater.sh) should run a check even if nothing changed.
STATE_FILE = Path("/tmp/opencreator-updater.state")
WATCHER = Path(__file__).resolve().parent / "scripts" / "99-opencreator-updater.sh"

# MCU firmware the SoC updater keeps the boards on: hex file -> Klipper mcu name
MCU_FIRMWARE_DIR = "mcu-firmware"
MCU_BOARDS = {"eBoard.hex": "mcu eboard", "heaterBoard.hex": "mcu eheaterboard",
              "levelBoard.hex": "mcu levelboard", "mainBoardGD.hex": "mcu"}
MCU_FLASH_TIMEOUT = 900
STOCK_CONTROL = Path("/usr/prog/PROGRAM/control")
# A flash that can't run live (FlashForge's kernels) or failed live is handed
# to startup.sh, which runs this at power-on while the boards still sit in
# their bootloader.
BOOT_FLASH_SH = r"""#!/bin/sh
# Written by the OpenCreator updater: an MCU flash queued for power-on.
DIR=/usr/data/opencreator/mcu-flash-pending
LOG=/usr/data/logs/oc-mcu-flash-pending.log
say() { echo "$(date '+%F %T') $*" >> "$LOG"; }
# The flashers' output adds up: over 2 MB, only the last 1 MB is kept
if [ "$(cat "$LOG" 2>/dev/null | wc -c)" -gt 2097152 ]; then
    tail -c 1048576 "$LOG" > "$LOG.new" && mv "$LOG.new" "$LOG" || rm -f "$LOG.new"
fi
# What each board runs now, for oc-tunneled, which can't ask the boards. Dropped
# when the installer has flashed a package since (it rewrites the marker).
FLASHED=/usr/data/opencreator/mcu-flashed
record() {
    mkdir -p "$FLASHED"
    cat /usr/data/opencreator/mcu-firmware.commit > /tmp/oc-mcu-marker 2>/dev/null
    cmp -s /tmp/oc-mcu-marker "$FLASHED/marker" || {
        rm -f "$FLASHED"/*.hex
        cp /tmp/oc-mcu-marker "$FLASHED/marker"
    }
    grep " $1\$" SHA256SUMS | cut -d' ' -f1 > "$FLASHED/$1"
}
# Three boots at most, so a board that never takes it can't stall every start.
tries=$(cat "$DIR/tries" 2>/dev/null || echo 0)
if [ "$tries" -ge 3 ]; then
    say "gave up after 3 boots; the files are kept in $DIR"
    mv "$DIR/flash.sh" "$DIR/flash.sh.failed"
    exit 0
fi
echo $((tries + 1)) > "$DIR/tries"
cd "$DIR" || exit 0
say "flashing the MCUs from the updater (boot $((tries + 1)) of 3)"
if command -v sha256sum > /dev/null && ! sha256sum -c SHA256SUMS >> "$LOG" 2>&1; then
    say "firmware files failed the checksum; not flashing"
    mv flash.sh flash.sh.failed
    exit 0
fi
failed=0
for b in eBoard.hex:/dev/ttyS5 heaterBoard.hex:/dev/ttyS4 levelBoard.hex:/dev/ttyS7 mainBoardGD.hex:/dev/ttyS2; do
    hex=${b%%:*} tty=${b#*:}
    [ -f "$hex" ] || continue
    ok=
    for i in 1 2 3; do
        if [ "$hex" = mainBoardGD.hex ]; then
            ./ISPCommand "$hex" "$tty" 115200 > /tmp/oc-mcu-flash.log 2>&1
        else
            ./IAPCommand "$hex" "$tty" > /tmp/oc-mcu-flash.log 2>&1
        fi
        code=$?
        cat /tmp/oc-mcu-flash.log >> "$LOG"
        grep -qE "STM32Write: success|sendFileSuccessful|finished successfully" /tmp/oc-mcu-flash.log && { ok=1; break; }
        # stopped by startup/flash-pending.sh: again at the next power-on, not now
        [ "$code" -lt 128 ] || break
    done
    if [ -n "$ok" ]; then
        say "$hex flashed"
        record "$hex"
        # done: not again when another board needs the next power-on
        grep -v " $hex\$" SHA256SUMS > SHA256SUMS.new
        mv SHA256SUMS.new SHA256SUMS
        rm -f "$hex"
    else
        say "$hex FAILED"
        failed=1
    fi
done
if [ "$failed" = 0 ]; then
    cd / && rm -rf "$DIR"
    say "all MCUs flashed"
fi
"""

# What oc-tunneled asks for once firmware is queued
POWER_ON = ("When nothing is printing, switch the printer off and on (a reboot isn't enough) to flash it; "
            "the tunnel comes back a few minutes later. Update Klipper on the SBC too.")

MODEL_FILE = "printer.model.cfg"
PRO_MODEL = "%s: Creator 5 Pro\n[include printer.pro.cfg]\n"
C5_MODEL = "%s: Creator 5 (no chamber heater, chamber fans or aux fan)\n"


class UpdateError(Exception):
    pass


def normalize(data: bytes) -> bytes:
    """What is compared and merged: no CR, and no SAVE_CONFIG block (the
    printer's own calibration, which is carried through the merge as is)."""
    data = data.replace(b"\r", b"")
    m = SAVE_CONFIG.search(data)
    return data[:m.start()] if m else data


def history_key(data: bytes) -> bytes:
    """What a live config and an old template are matched on, to find the
    template the config is an unedited copy of: normalized, without the plugin
    manager's include line, and without the blank lines at the end (adding that
    line rewrites them). The include line is then kept by the merge like any
    other edit of yours."""
    lines = data.splitlines(True)
    return b"".join(l for l in lines if l.strip() != PLUGIN_INCLUDE).rstrip()


def jinja_error(data: bytes) -> str | None:
    """The first jinja syntax error in any gcode_macro's gcode block, or None.
    The same parser klipper uses (variable delimiter '{'), so what passes here
    loads there. None without jinja2: a tunnel SBC's system python3 may lack it,
    and the merge then goes ahead unchecked, as before the check existed."""
    try:
        import jinja2
    except ImportError:
        return None
    env = jinja2.Environment("{%", "%}", "{", "}")
    text = data.decode("utf-8", "replace")
    for m in re.finditer(r"(?ms)^\[gcode_macro ([^\]]+)\]\n(?:(?!^\[).)*?^gcode:\n((?:(?!^\[).)*)",
                         text):
        block = textwrap.dedent(m.group(2))
        try:
            env.parse(block)
        except jinja2.TemplateSyntaxError as e:
            return "%s line %d: %s" % (m.group(1), e.lineno, e.message)
    return None


def write_atomic(path: Path, data: bytes, mode: int | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir():
        raise UpdateError("%s is a directory" % path)
    if mode is None:    # keep the file's permissions (mkstemp would make it 0600)
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".oc-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, str(path))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


class Backoff:
    """When to try a failed network step again: RETRY_FIRST after the first
    failure, twice as long after each next one, up to RETRY_MOST. A different
    key (a new commit, changed configs) is tried at once."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.key = None
        self.at = 0.0
        self.delay = 0

    def ready(self, key) -> bool:
        return key != self.key or self.clock() >= self.at

    def failed(self, key) -> int:
        self.delay = min(self.delay * 2, RETRY_MOST) if key == self.key else RETRY_FIRST
        self.key, self.at = key, self.clock() + self.delay
        return self.delay

    def succeeded(self):
        self.key = None

    def dump(self):
        return [self.key, self.at, self.delay]

    def restore(self, saved):
        if saved:
            self.key, self.at, self.delay = _tuples(saved[0]), saved[1], saved[2]


def minutes(seconds) -> str:
    return "%d min" % (seconds // 60) if seconds < 3600 else "%g h" % (seconds / 3600)


def uptime() -> float:
    """Seconds since boot: the clock the shell watcher reads too (/proc/uptime)."""
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return time.monotonic()


def boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return ""


def needs_reboot(part, files, tunneled) -> bool:
    """Whether these changed files of a LoopScript part only work after the printer restarted:
    what ran at its start and stays in use. The rest is read when it is used, or is only for the
    next start anyway."""
    if part == "tunneled":
        return tunneled and "tunneled.sh" in files
    return part == "startup" and any(
        f == "startup.sh" or f.startswith(("scripts/", "usb-modules/", "2d-engine/")) and f not in RUN_LIVE
        for f in files)


# Scripts of the start that an update runs, links or hands over to by itself
RUN_LIVE = ("scripts/00-installer-version.sh", "scripts/03-login.sh", "scripts/99-opencreator-updater.sh")


def _tuples(value):
    """JSON lists back into the tuples they were saved from."""
    return tuple(_tuples(v) for v in value) if isinstance(value, list) else value


class Updater:
    # Every .cfg in the template folder and its subfolders (AFC/, KAMP_LiTE/, ...)
    def __init__(self, config_dir, repo, template_rel, patterns=("**/*.cfg",), log_path=None,
                 moonraker=MOONRAKER, model_detect=None, out=sys.stdout):
        self.config = Path(config_dir)
        self.state = self.config / ".opencreator-updater"
        self.base_dir = self.state / "base"
        self.applied = self.state / "applied-commit"
        self.merge_version = self.state / "merge-version"
        self.repo = Path(repo)
        self.template_rel = template_rel
        self.patterns = patterns
        self.log_path = Path(log_path) if log_path else None
        self.moonraker = moonraker
        self.model_detect = model_detect
        self.out = out
        self._history = None      # (repo path, complete?) once looked up this run
        self._work = None
        self.restart_dir = None     # where oc_plugin_menu.py looks for what needs a restart
        self._needs = set()         # "klipper" or "reboot" (the printer)
        self._restarted_for = None  # a conflicted commit is re-merged every minute
        self._conflicted = None     # (head, config state) of the last conflicted merge
        self._transient = False
        self._retry = Backoff()     # a merge that failed on the network
        self._again = False         # something was put off; check again in a minute
        self._busy = False          # put off for a print or a hot heater (the watcher can check that itself)
        self.git_caps = False       # SoC: memory caps on network git (SocUpdater)

    # ---- plumbing -------------------------------------------------------------
    def log(self, msg):
        line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        if self.log_path:
            with open(self.log_path, "a") as f:
                f.write(line + "\n")
        else:
            print(line, file=self.out, flush=True)

    def git(self, *args, cwd=None, check=True, timeout=None) -> bytes:
        """timeout: for commands that use the network. git and the helpers it
        starts (git-remote-https) are stopped together when it runs out. With
        git_caps (256 MB printers), a network git also gets small caches, a data
        limit, a low priority and the first place in line for the OOM killer,
        so a fetch that grows fails in seconds instead of freezing Klippy."""
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        env["PATH"] = env.get("PATH", "") + ":/opt/bin"
        caps = self.git_caps and timeout is not None
        argv = ["git"] + (list(GIT_LOWMEM) if caps else []) + list(args)
        p = subprocess.Popen(argv, cwd=str(cwd or self.repo), env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=timeout is not None,
                             preexec_fn=_lowmem_child if caps else None)
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                p.kill()
            p.communicate()
            raise UpdateError("git %s: no answer within %d s" % (args[0], timeout))
        if check and p.returncode != 0:
            raise UpdateError("git %s: %s" % (args[0], err.decode("utf-8", "replace").strip()))
        return out

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").decode().strip()

    def api(self, path, method="GET", body=None, timeout=10):
        data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
        req = urllib.request.Request(self.moonraker + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if body is not None else {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)

    def printing(self) -> bool:
        """True unless Moonraker confirms an idle print state with every heater
        off (a heater that's on is what turns a host stall into an MCU shutdown).

        A status failure must never authorize a Kalico or MCU update: Klippy may
        still be printing while Moonraker is unavailable.
        """
        try:
            st = self.api("/printer/objects/query?print_stats=state&heaters=available_heaters",
                          timeout=5)["result"]["status"]
            state = st["print_stats"]["state"]
            heaters = (st.get("heaters") or {}).get("available_heaters") or []
            hot = []
            if heaters and state in IDLE_STATES:
                q = "&".join(h.replace(" ", "%20") + "=target" for h in heaters)
                targets = self.api("/printer/objects/query?" + q, timeout=5)["result"]["status"]
                hot = [h for h in heaters if float((targets.get(h) or {}).get("target") or 0) > 0]
        except Exception as exc:
            self.log("printer status unavailable (%s); deferring updates" % exc)
            self._again = True
            return True
        if state in IDLE_STATES and not hot:
            return False
        self._again = self._busy = True
        return True

    # ---- config merge ---------------------------------------------------------
    def templates(self, template_dir: Path):
        found = set()
        for pattern in self.patterns:
            found.update(p for p in template_dir.glob(pattern) if p.is_file())
        return sorted(found)

    def publish(self, name, live: Path, live_data: bytes, base: Path, base_data: bytes):
        """The live config and its base, together: if the base can't be written,
        the live file goes back to what it was."""
        old = live.read_bytes() if live.exists() else None
        write_atomic(live, live_data)
        try:
            write_atomic(base, base_data)
        except Exception:
            if old is None:
                live.unlink(missing_ok=True)
            else:
                write_atomic(live, old)
            raise

    def _search(self, repo: Path, rel: str, want: bytes) -> bytes | None:
        commits = self.git("log", "--diff-filter=AM", "--format=%H", "HEAD", "--", rel, cwd=repo).split()
        for commit in commits:
            raw = self.git("show", "%s:%s" % (commit.decode(), rel), cwd=repo)
            if history_key(normalize(raw)) == want:
                return raw
        return None

    def recover_base(self, name: str, live_n: bytes):
        """The template version the live file is an unedited copy of, from git
        history: (0, raw) found, (1, None) no exact match, (2, None) no history."""
        rel = "%s/%s" % (self.template_rel, name)
        live_n = history_key(live_n)
        try:
            if self._history is None:
                shallow = self.git("rev-parse", "--is-shallow-repository").strip() == b"true"
                self._history = (self.repo, not shallow)
            repo, complete = self._history
            found = self._search(repo, rel, live_n)
            if found is not None:
                return 0, found
            if complete:
                return 1, None
            # A shallow checkout's miss isn't conclusive: look in the full history.
            origin = self.git("remote", "get-url", "origin").decode().strip()
            full = Path(self._workdir()) / "history"
            self.git("clone", "-q", "--no-checkout", origin, str(full), cwd=self._workdir(),
                     timeout=NET_TIMEOUT)
            self._history = (full, True)
            found = self._search(full, rel, live_n)
            return (0, found) if found is not None else (1, None)
        except (UpdateError, OSError) as e:
            self.log("%s: history lookup failed: %s" % (name, e))
            self._transient = True
            return 2, None

    def _workdir(self):
        if self._work is None:
            self._work = tempfile.mkdtemp(prefix="opencreator-updater.")
        return self._work

    def merge3(self, live: bytes, base: bytes, latest: bytes):
        """git merge-file: (status, merged). status 0 clean, >0 conflicts, <0 error."""
        d = Path(self._workdir())
        paths = [d / "current", d / "base", d / "latest"]
        for p, data in zip(paths, (live, base, latest)):
            p.write_bytes(data)
        env = dict(os.environ, PATH=os.environ.get("PATH", "") + ":/opt/bin")
        r = subprocess.run(["git", "merge-file", "-p", "-L", "current", "-L", "base", "-L", "latest"]
                           + [str(p) for p in paths], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        if r.returncode < 0 or r.returncode > 127:
            return -1, r.stderr
        return r.returncode, r.stdout

    def merge_configs(self, template_dir: Path, urgent=False, force_files=()):
        """Returns (changed, conflicts). urgent: a file that would conflict takes
        the template instead, its SAVE_CONFIG block kept and the user's copy
        saved as <file>.mine. force_files: template-relative config names whose
        updates replace the live file even when a merge would succeed; "*"
        forces every template."""
        changed, conflicts = False, []
        force_files = set(force_files or ())
        force_all = "*" in force_files
        migration = self._read(self.merge_version) != MERGE_VERSION
        templates = self.templates(template_dir)
        if not templates:
            self.log("CONFLICT -- config templates missing in %s" % template_dir)
            return False, ["config-templates"]
        for template in templates:
            name = template.relative_to(template_dir).as_posix()
            live, base = self.config / name, self.base_dir / name
            tmpl = template.read_bytes()
            try:
                if not live.exists():
                    self.publish(name, live, tmpl, base, tmpl)
                    self.log("%s: new" % name)
                    changed = True
                    continue
                force = force_all or name in force_files
                if not force and not migration and base.is_file() and base.read_bytes() == tmpl:
                    continue                                    # unchanged
                live_data = live.read_bytes()
                tmpl_n, live_n = normalize(tmpl), normalize(live_data)
                if live_n == tmpl_n:
                    # Already current: only the base needs to catch up.
                    if not base.is_file() or base.read_bytes() != tmpl:
                        write_atomic(base, tmpl)
                        self.log("%s: current config, baseline synchronized" % name)
                    continue
                if force:
                    self.take_update(name, live, live_data, base, tmpl,
                                     "forced defaults" if force_all else "forced commit",
                                     label="FORCE")
                    live.with_name(live.name + ".conflict").unlink(missing_ok=True)
                    changed = True
                    continue
                merge_base = base.read_bytes() if base.is_file() else None
                if merge_base is None or migration:
                    status, recovered = self.recover_base(name, live_n)
                    if status == 0:
                        merge_base = recovered
                        self.log("%s: recovered historical baseline" % name)
                    elif status == 1 and merge_base is not None:
                        if merge_base == tmpl:
                            self.log("%s: unchanged template, preserving user edits" % name)
                            continue
                        # No exact match: keep the known base and merge onto the edits.
                    else:
                        if urgent:
                            self.take_update(name, live, live_data, base, tmpl, "no safe historical baseline")
                            changed = True
                            continue
                        conflicts.append(name)
                        self.log("%s: CONFLICT -- no safe historical baseline (lookup status %d); "
                                 "leaving live and base untouched; the new template is %s"
                                 % (name, status, template))
                        continue
                rc, merged = self.merge3(live_data.replace(b"\r", b""), normalize(merge_base), tmpl_n)
                conflict_file = live.with_name(live.name + ".conflict")
                if rc == 0:
                    broken = jinja_error(merged)
                    if broken:
                        # A clean textual merge can still interleave jinja tags
                        # wrongly (both sides changed adjacent lines). Klipper
                        # halts on that, so keep the live file and flag it.
                        write_atomic(conflict_file, merged)
                        conflicts.append(name)
                        self.log("%s: CONFLICT -- the merge is textually clean but "
                                 "breaks a template (%s); live and base left as they "
                                 "were; the merged file is %s"
                                 % (name, broken, conflict_file.name))
                        continue
                    self.publish(name, live, merged, base, tmpl)
                    conflict_file.unlink(missing_ok=True)
                    self.log("%s: merged" % name)
                    changed = True
                elif rc > 0 and urgent:
                    self.take_update(name, live, live_data, base, tmpl, "your edits and the update change the same lines")
                    conflict_file.unlink(missing_ok=True)
                    changed = True
                elif rc > 0:
                    # Never conflict markers in a file Klipper reads: the attempt goes beside it.
                    write_atomic(conflict_file, merged)
                    conflicts.append(name)
                    self.log("%s: CONFLICT -- your edits and the update change the same lines; "
                             "see %s" % (name, conflict_file.name))
                else:
                    conflicts.append(name)
                    self.log("%s: CONFLICT -- merge failed: %s" % (name, merged.decode("utf-8", "replace")))
            except (OSError, UpdateError) as e:
                conflicts.append(name)
                self.log("%s: CONFLICT -- %s; live and base left as they were" % (name, e))
        if self.ensure_model_file():
            changed = True
        return changed, conflicts

    def take_update(self, name, live: Path, live_data: bytes, base: Path, tmpl: bytes, why: str,
                    label="URGENT"):
        """An urgent update over a conflict: the template, with the live file's
        SAVE_CONFIG block, replaces the live file; the user's copy is <file>.mine."""
        mine = live.with_name(live.name + ".mine")
        write_atomic(mine, live_data)
        data = live_data.replace(b"\r", b"")
        m = SAVE_CONFIG.search(data)
        new = tmpl
        if m:
            # The template's own SAVE_CONFIG block (defaults for a new install)
            # gives way to the printer's calibration: one block, not two.
            new = normalize(tmpl).rstrip(b"\n") + b"\n\n" + data[m.start():]
        self.publish(name, live, new, base, tmpl)
        self.log("%s: %s update -- %s; took the update, your copy is %s"
                 % (name, label, why, mine.name))

    def repair_save_config(self):
        """A live config with more than one SAVE_CONFIG block keeps the last one.
        Urgent updates before this fix put the template's default block ahead of
        the printer's calibration, so the last block is the printer's own."""
        for path in sorted(self.config.rglob("*.cfg")):
            if self.state in path.parents:
                continue
            try:
                data = path.read_bytes()
                blocks = list(SAVE_CONFIG.finditer(data))
                if len(blocks) < 2:
                    continue
                write_atomic(path.with_name(path.name + ".before-save-fix"), data)
                write_atomic(path, data[:blocks[0].start()] + data[blocks[-1].start():])
                self.log("%s: had %d SAVE_CONFIG blocks; kept the last (the printer's calibration), "
                         "the old file is %s.before-save-fix"
                         % (path.relative_to(self.config), len(blocks), path.name))
            except OSError as e:
                self.log("%s: SAVE_CONFIG repair failed: %s" % (path.name, e))

    def _config_options(self, path: Path, seen=None) -> dict:
        """What Klipper reads from a config and its includes, without the
        SAVE_CONFIG block: {section: set of its options}."""
        seen = set() if seen is None else seen
        options = {}
        if path in seen or not path.is_file():
            return options
        seen.add(path)
        section = None
        for line in normalize(path.read_bytes()).decode("utf-8", "replace").split("\n"):
            header = re.match(r"\[([^\]]+)\]", line)
            if header:
                section = header.group(1).strip()
                if section.startswith("include "):
                    pattern = str(path.parent / section[len("include "):].strip())
                    for included in sorted(glob.glob(pattern)):
                        for name, found in self._config_options(Path(included), seen).items():
                            options.setdefault(name, set()).update(found)
                    section = None
                else:
                    options.setdefault(section, set())
                continue
            option = re.match(r"(\w+)\s*[:=]", line)
            if option and section:
                options[section].add(option.group(1).lower())
        return options

    @staticmethod
    def _saved_options(data: bytes) -> dict:
        """The SAVE_CONFIG block: {section: {option: value}}."""
        m = SAVE_CONFIG.search(data)
        saved, section = {}, None
        for line in (data[m.start():] if m else b"").decode("utf-8", "replace").split("\n"):
            header = re.match(r"#\*# \[([^\]]+)\]", line)
            option = re.match(r"#\*# (\w+)\s*[:=]\s*(.*)", line)
            if header:
                section = saved.setdefault(header.group(1).strip(), {})
            elif option and section is not None:
                section[option.group(1).lower()] = option.group(2).strip()
        return saved

    def repair_heater_control(self):
        """A hotend or bed with no `control` anywhere stops Klipper ("pid_profile:
        'control' has to be specified"). printer.mpc.cfg had MPC on for a few hours
        (ba3d2e0), and a printer that saved its calibration then lost its saved
        `control = pid`, so turning MPC off again (82bb71c) left it with none. PID
        goes back in the SAVE_CONFIG block, with the template's value for each
        coefficient that is missing too. A heater set to anything is left alone."""
        path = self.config / "printer.cfg"
        try:
            template = (self.repo / self.template_rel / "printer.cfg").read_bytes().replace(b"\r", b"")
            live = path.read_bytes()
            defaults = self._saved_options(template)
            data = live.replace(b"\r", b"")
            options, saved = self._config_options(path), self._saved_options(data)
            text, fixed = data.decode("utf-8", "surrogateescape"), []
            for heater, values in defaults.items():
                have = options.get(heater, set()) | set(saved.get(heater, ()))
                if values.get("control") != "pid" or heater not in options or "control" in have:
                    continue
                lines = "".join("#*# %s = %s\n" % (key, values[key])
                                for key in ("control", "pid_kp", "pid_ki", "pid_kd")
                                if key in values and key not in have)
                header = "#*# [%s]\n" % heater
                if "\n" + header in text:
                    text = text.replace("\n" + header, "\n" + header + lines, 1)
                else:
                    if not SAVE_CONFIG.search(data) and not fixed:
                        text = text.rstrip("\n") + "\n\n" + SAVE_HEADER
                    text = text.rstrip("\n") + "\n#*#\n" + header + lines
                fixed.append(heater)
            if not fixed:
                return
            write_atomic(path.with_name(path.name + ".before-control-fix"), live)
            write_atomic(path, text.encode("utf-8", "surrogateescape"))
            self.log("printer.cfg: %s had no heater control, which stops Klipper; set to PID, the old "
                     "file is printer.cfg.before-control-fix. Restart Klipper, and run C5_PID_CALIBRATE "
                     "to tune it" % ", ".join(fixed))
        except OSError as e:
            self.log("printer.cfg: heater control repair failed: %s" % e)

    def ensure_model_file(self) -> bool:
        """printer.base.cfg only gets the Pro hardware through printer.model.cfg.
        Installs from before it existed had that hardware, so they keep it."""
        path = self.config / MODEL_FILE
        if path.exists() or not (self.config / "printer.pro.cfg").exists():
            return False
        machine = self.model_detect() if self.model_detect else None
        text = (C5_MODEL if machine == "Creator5" else PRO_MODEL) % "# Written by the updater"
        write_atomic(path, text.encode())
        self.log("%s: written (%s)" % (MODEL_FILE, "Creator 5" if machine == "Creator5" else "Creator 5 Pro"))
        return True

    def record_success(self, conflicts, head=None):
        """Mark the merge done, but only when every config merged cleanly."""
        if conflicts:
            return
        write_atomic(self.merge_version, (MERGE_VERSION + "\n").encode())
        if head:
            write_atomic(self.applied, (head + "\n").encode())

    def note_restart(self):
        """Leave a note when the printer has to restart for this update, for the warning and the
        dialog of oc_plugin_menu.py. For Klipper a line in the console is enough."""
        if "reboot" not in self._needs or self.restart_dir is None:
            if "klipper" in self._needs:
                self.respond("OpenCreator was updated. Restart Klipper to load it.")
            self._needs.clear()
            return
        path = Path(self.restart_dir) / ".restart.json"
        try:
            path.parent.mkdir(exist_ok=True)
            write_atomic(path, json.dumps({"boot": boot_id(), "reboot": round(uptime(), 2)}).encode(), 0o644)
            self._needs.clear()
        except OSError as e:
            self.log("can't note the restart this needs: %s" % e)

    def restart_klipper(self, conflicts):
        # Always the service, so updated Klipper code is loaded too. Conflicted
        # files are left as they were, so they still load.
        if conflicts:
            self.log("CONFLICTS in: %s -- resolve by hand, then restart Klipper" % " ".join(conflicts))
        self.log("update applied; restart Klipper to load it")
        # Klipper is not restarted automatically for now.
        # while self.printing():
        #     time.sleep(60)
        # try:
        #     self.api("/machine/services/restart?service=klipper", "POST")
        #     self.log("klipper service restart requested via Moonraker")
        # except Exception as e:
        #     self.log("klipper restart request failed (%s); restart it yourself" % e)

    def cleanup(self):
        if self._work:
            shutil.rmtree(self._work, ignore_errors=True)
            self._work = None
        self._history = None

    def urgent(self) -> bool:
        """True when a commit not yet applied says --urgent. Without the last
        applied commit in the checkout (shallow, or never applied), only the
        newest commit's message counts."""
        applied = self._read(self.applied)
        try:
            if applied:
                try:
                    return bool(URGENT.search(self.git("log", "--format=%B", applied + "..HEAD")))
                except UpdateError:
                    pass
            return bool(URGENT.search(self.git("log", "-1", "--format=%B", "HEAD")))
        except (UpdateError, OSError):
            return False

    def force_files(self, commits):
        """Template-relative config files changed by the given commit hashes, or
        {"*"} for every template when a spec is all/defaults. Only commits in
        the unapplied range are considered; already applied commits are ignored.
        Raises UpdateError for a bad commit/history."""
        files = set()
        if not commits:
            return files
        head = self.head()
        applied = self._read(self.applied)
        prefix = self.template_rel.rstrip("/") + "/"
        for spec in commits:
            spec = spec.strip()
            if spec.lower() in ("all", "defaults", "default"):
                files.add("*")
                continue
            if not re.fullmatch(r"[0-9a-fA-F]{4,40}", spec):
                raise UpdateError("invalid commit hash: %r" % spec)
            sha = self.git("rev-parse", "--verify", spec + "^{commit}",
                           cwd=self.repo).decode().strip()
            try:
                self.git("merge-base", "--is-ancestor", sha, head, cwd=self.repo)
            except UpdateError:
                raise UpdateError("commit %s is not in the downloaded history" % spec)
            if applied:
                try:
                    self.git("merge-base", "--is-ancestor", sha, applied, cwd=self.repo)
                    self.log("commit %s is already applied; ignoring force" % spec)
                    continue
                except UpdateError:
                    pass
            try:
                parent = self.git("rev-parse", "--verify", sha + "^",
                                  cwd=self.repo).decode().strip()
            except UpdateError:
                raise UpdateError("commit %s has no parent in this checkout "
                                  "(shallow history?)" % spec)
            changed = self.git("diff", "--name-only", "-z", parent, sha,
                               cwd=self.repo)
            for rel in changed.decode("utf-8", "replace").split("\0"):
                if rel.startswith(prefix):
                    files.add(rel[len(prefix):])
        return files

    @staticmethod
    def _read(path: Path) -> str:
        try:
            return path.read_text().strip()
        except OSError:
            return ""


# ---- printer SoC ----------------------------------------------------------------

def overlay_dir(src: Path, dest: Path, manifest: Path):
    """Copy SRC's files over DEST (files only DEST has stay), and write the new
    manifest beside the old one; a file the old manifest lists that SRC no
    longer has is removed from DEST if unchanged. The installer's oc_overlay
    writes the same "md5  path" manifest."""
    lines = []
    for f in sorted(p for p in src.rglob("*") if p.is_file()):
        rel = f.relative_to(src).as_posix()
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(f), str(dest / rel))
        lines.append("%s  %s" % (md5(f), rel))
    if manifest.is_file():
        for line in manifest.read_text().splitlines():
            if "  " not in line:
                continue
            rel = line.split("  ", 1)[1]
            if (src / rel).is_file() or not (dest / rel).is_file():
                continue
            if "%s  %s" % (md5(dest / rel), rel) == line:
                (dest / rel).unlink()
    manifest.parent.mkdir(parents=True, exist_ok=True)
    Path(str(manifest) + ".new").write_text("".join(l + "\n" for l in lines))


def changed_files(src: Path, dest: Path) -> list:
    """The files of src that dest hasn't got like that."""
    changed = []
    for f in src.rglob("*"):
        if f.is_file():
            rel = f.relative_to(src)
            if not (dest / rel).is_file() or (dest / rel).read_bytes() != f.read_bytes():
                changed.append(rel.as_posix())
    return changed


def detect_machine():
    for path in STOCK_STARTUP:
        try:
            m = re.search(r"^\s*MACHINE=([A-Za-z0-9]+)", path.read_text(errors="replace"), re.M)
        except OSError:
            continue
        if m:
            return m.group(1)
    return None


class SocUpdater(Updater):
    """The printer: watch the opencreator-fs checkout (Moonraker's
    [update_manager opencreator] updates it), apply each new commit."""

    def __init__(self, config_dir=SOC_CONFIG, clone=SOC_CLONE, ocdir=OCDIR, log_path=SOC_LOG,
                 state_file=STATE_FILE, **kw):
        kw.setdefault("model_detect", detect_machine)
        super().__init__(config_dir, clone, "fs/usr/data/config", log_path=log_path, **kw)
        self.git_caps = True
        self.ocdir = Path(ocdir)
        self.state_file = Path(state_file)
        # uptime, not monotonic: a retry time outlives the process (STATE_FILE)
        self._retry = Backoff(uptime)
        self._kalico_retry = Backoff(uptime)
        self.loopscript_applied = self.ocdir / ".loopscript-commit"
        self.restart_dir = self.ocdir / "plugins"
        self.nginx = NGINX_CONF_D
        self.grumpyscreen = GRUMPYSCREEN_DIR
        self.profile_link = PROFILE_LINK
        self.firmware_exe = FIRMWARE_EXE
        self.early_hook = EARLY_HOOK
        self.control = STOCK_CONTROL
        # FlashForge's kernels (packages 2.0.x) can't flash the boards while
        # Klipper runs, so updates are queued for the next power-on there.
        # OpenCreator's kernel (the one with /proc/config.gz) flashes live.
        self.live_flash = os.path.exists("/proc/config.gz")
        self.klipper = SOC_KLIPPER
        self.updates_conf = self.config / UPDATES_CONF
        self.request_file = UPDATE_REQUEST
        self._mode = None           # the last mode read, to log changes once
        self._announced = None      # the commit last reported as waiting for OC_UPDATE

    def ensure_clone(self) -> bool:
        if (self.repo / ".git").is_dir():
            return True
        # Installs from before the checkout was kept: make it now (it's what
        # Moonraker's update manager pulls, too).
        try:
            self.repo.parent.mkdir(parents=True, exist_ok=True)
            self.git("clone", "-q", "--depth", "1", FS_GIT_URL, str(self.repo), cwd=self.repo.parent,
                     timeout=NET_TIMEOUT)
            self.log("cloned opencreator-fs into %s" % self.repo)
            return True
        except UpdateError as e:
            self.log("no opencreator-fs checkout and cloning failed (%s); retrying later" % e)
            shutil.rmtree(self.repo, ignore_errors=True)
            self._again = True
            return False

    def install_login(self):
        """Link the login banner and prompt now instead of at the next boot: the
        startup scripts only run at boot, so an update would show nothing until
        a reboot. 03-login.sh makes the same link at every boot."""
        src = self.ocdir / "startup" / "login" / "profile.sh"
        link = self.profile_link
        if not link.parent.is_dir() or not src.is_file():
            return
        try:
            if link.is_symlink() and os.readlink(str(link)) == str(src):
                return
            tmp = link.with_name("." + link.name + ".oc-new")
            if tmp.is_symlink() or tmp.exists():
                tmp.unlink()
            tmp.symlink_to(src)
            os.replace(str(tmp), str(link))
            self.log("login banner: linked %s" % link)
        except OSError as e:
            self.log("login banner: could not link %s: %s" % (link, e))

    def sync_loopscript(self):
        """OpenCreator's own folders: each is copied next to the live one, the new
        files laid over the copy (user-added files stay) and it is swapped in, so
        running scripts keep their old copy; the new ones run from the next boot."""
        src_root = self.repo / "fs" / "usr" / "data"
        changed = False
        (self.ocdir / ".installed").mkdir(parents=True, exist_ok=True)
        for part in LOOPSCRIPT_PARTS:
            src, dest = src_root / "opencreator" / part, self.ocdir / part
            files = changed_files(src, dest)
            if not files:
                continue
            tunneled = (dest / "tunneled.sh").is_file() and os.access(str(dest / "tunneled.sh"), os.X_OK)
            new, old = Path(str(dest) + ".new"), Path(str(dest) + ".old")
            manifest = self.ocdir / ".installed" / (part + ".md5")
            shutil.rmtree(new, ignore_errors=True)
            shutil.rmtree(old, ignore_errors=True)
            try:
                if dest.is_dir():
                    shutil.copytree(str(dest), str(new), symlinks=True)
                overlay_dir(src, new, manifest)
            except OSError as e:
                self.log("%s: copy failed: %s" % (part, e))
                shutil.rmtree(new, ignore_errors=True)
                continue
            if part == "startup":
                self._chmod(new / "startup.sh", 0o755)
                for s in (new / "scripts").glob("*.sh"):
                    self._chmod(s, 0o755)
                self._chmod(new / "commands" / "oc-switchscreen", 0o755)
                self._chmod(new / "commands" / "oc-switchhost", 0o755)
                self._chmod(new / "commands" / "oc-update", 0o755)
            elif part == "firmware":
                self._chmod(new / "firmwareExe", 0o755)
                self._chmod(new / "driver.sh", 0o755)
                self._chmod(new / "bootscreen", 0o755)
            elif part == "plugin-manager":
                self._chmod(new / "oc-plugin", 0o755)
            elif part == "mcu-flash":
                self._chmod(new / "oc-mcu-flash", 0o755)
            elif part == "tunneled":
                # executable means tunnel mode: keep whichever mode is set
                self._chmod(new / "tunneled.sh", 0o755 if tunneled else 0o644)
                self._chmod(new / "oc-tunneled", 0o755)
            if dest.is_dir():
                os.rename(str(dest), str(old))
            os.rename(str(new), str(dest))
            os.replace(str(manifest) + ".new", str(manifest))
            shutil.rmtree(old, ignore_errors=True)
            self.log("loopscript %s: updated" % part)
            changed = True
            if needs_reboot(part, files, tunneled):
                self._needs.add("reboot")
            if part == "startup":
                self.repair_moonraker_repo()
                self.install_login()
        # GrumpyScreen reads its translations from beside its binary; only where it is
        # installed. It picks them up the next time it starts. HappyScreen's are in it.
        if (self.grumpyscreen / "grumpyscreen").is_file():
            for lang in sorted((src_root / "grumpyscreen" / "languages").glob("*.*")):
                dest = self.grumpyscreen / "languages" / lang.name
                if dest.is_file() and dest.read_bytes() == lang.read_bytes():
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(dest, lang.read_bytes(), 0o644)
                self.log("grumpyscreen language %s: updated" % lang.name)
        for conf in sorted((src_root / "nginx" / "conf.d").glob("*.conf")):
            dest = self.nginx / conf.name
            if dest.is_file() and dest.read_bytes() == conf.read_bytes():
                continue
            self.nginx.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(conf), str(dest))
            self.log("nginx %s: updated" % conf.name)
            changed = True
            self._needs.add("reboot")
        # Only while the LoopScript launcher (a shell script, not FlashForge's
        # ELF) is in place, so a rollback to stock is never undone.
        launcher = self.ocdir / "firmware" / "firmwareExe"
        try:
            current = self.firmware_exe.read_bytes() if self.firmware_exe.is_file() else b""
            if launcher.is_file() and current[1:4] != b"ELF" and current != launcher.read_bytes():
                write_atomic(self.firmware_exe, launcher.read_bytes(), 0o755)
                self.log("firmwareExe: updated")
                changed = True
        except OSError as e:
            self.log("firmwareExe: update failed: %s" % e)
        # Only where FlashForge's module folder exists, i.e. on the printer.
        hook = self.ocdir / "firmware" / "driver.sh"
        try:
            current = self.early_hook.read_bytes() if self.early_hook.is_file() else b""
            if hook.is_file() and self.early_hook.parent.is_dir() and current != hook.read_bytes():
                write_atomic(self.early_hook, hook.read_bytes(), 0o755)
                self.log("driver.sh: updated")
                changed = True
        except OSError as e:
            self.log("driver.sh: update failed: %s" % e)
        os.sync()
        if "reboot" in self._needs:
            try:
                self.api("/printer/gcode/script", "POST", {"script": 'RESPOND MSG="OpenCreator startup files '
                         'updated; they take effect after the next reboot."'})
            except Exception:
                pass
        return changed

    def repair_moonraker_repo(self):
        """A Moonraker checkout its update manager calls invalid, put right now
        instead of at the next boot (startup/moonraker-repo.sh)."""
        script = self.ocdir / "startup" / "moonraker-repo.sh"
        if not script.is_file():
            return
        try:
            r = subprocess.run(["sh", str(script), "live"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               timeout=60, env=dict(os.environ, OC_NOTES_RESTART="1"))
            for line in r.stdout.decode(errors="replace").splitlines():
                self.log(line)
        except (OSError, subprocess.TimeoutExpired) as e:
            self.log("moonraker repo: repair failed: %s" % e)

    def config_state(self):
        """What a conflicted merge depends on: the live configs and their bases."""
        state = []
        for p in sorted(self.config.rglob("*.cfg")):    # the bases are under it too
            if p.name in KLIPPY_WRITTEN:                # rewritten by Klippy, not a fix to a conflict
                continue
            try:
                st = p.stat()
                state.append((str(p), st.st_size, st.st_mtime_ns))
            except OSError:
                pass
        return tuple(state)

    @staticmethod
    def _chmod(path: Path, mode):
        if path.is_file():
            os.chmod(str(path), mode)

    def apply(self, restart=True, loopscript=True, force_commits=(), force_files=None) -> bool:
        """False when something failed (no checkout, a config conflict)."""
        if not self.ensure_clone():
            return False
        if force_files is None:
            force_files = self.force_files(force_commits) if force_commits else ()
        try:
            head = self.head()
        except UpdateError as e:
            self.log("can't read the opencreator-fs checkout: %s" % e)
            self._again = True
            return False
        if loopscript:
            recorded = self._read(self.loopscript_applied)
            if not recorded:
                # The installed files came from this checkout (or are newer):
                # only note where it is, sync from the next update.
                self.log("LoopScript files: tracking from opencreator-fs %s" % head)
                write_atomic(self.loopscript_applied, (head + "\n").encode())
            elif recorded != head:
                self.log("syncing LoopScript files from opencreator-fs %s" % head)
                self.sync_loopscript()
                write_atomic(self.loopscript_applied, (head + "\n").encode())
        self.repair_save_config()
        self.repair_heater_control()
        if self._read(self.applied) == head and self._read(self.merge_version) == MERGE_VERSION:
            return True
        if self._conflicted == (head, self.config_state()):
            return False
        if not self._retry.ready((head, self.config_state())):
            return False
        self.log("applying opencreator-fs %s" % head)
        self._transient = False
        try:
            urgent = self.urgent()
            if urgent:
                self.log("urgent update: configs that conflict take the update (your copy is kept as .mine)")
            if force_files:
                self.log("forced overwrite for configs: %s" % (
                    "all defaults" if "*" in force_files else ", ".join(sorted(force_files))))
            changed, conflicts = self.merge_configs(
                self.repo / self.template_rel, urgent=urgent, force_files=force_files)
            self.repair_heater_control()
            self.record_success(conflicts, head)
            if changed:
                self._needs.add("klipper")
        finally:
            self.cleanup()
        self._conflicted = (head, self.config_state()) if conflicts and not self._transient else None
        if conflicts and self._transient:
            wait = self._retry.failed((head, self.config_state()))
            self.log("a step that needs the network failed; trying again in %s" % minutes(wait))
        else:
            self._retry.succeeded()
        if restart and (changed or self._restarted_for != head):
            self._restarted_for = head
            self.restart_klipper(conflicts)
        return not conflicts

    def sync_tunneled(self, mcu=True) -> bool:
        """A tunneled printer (oc-tunneled): Klipper and its config are on the SBC,
        so only OpenCreator's own folders and the MCU firmware; no configs or Kalico."""
        if not self.ensure_clone():
            return False
        try:
            head = self.head()
        except UpdateError as e:
            self.log("can't read the opencreator-fs checkout: %s" % e)
            return False
        self.log("syncing LoopScript files from opencreator-fs %s" % head)
        if not self.sync_loopscript():
            self.log("LoopScript files: already up to date")
        write_atomic(self.loopscript_applied, (head + "\n").encode())
        if mcu:
            self.queue_tunneled_mcu()
        self.note_restart()
        return True

    # ---- Kalico -----------------------------------------------------------------
    def sync_kalico(self):
        """Once per opencreator-fs commit, bring the Kalico checkout to the newest
        commit of its branch, so new configs don't need Kalico they don't have yet.
        Left alone while printing (tried again later), with local changes, or off a
        branch. Klipper isn't restarted; an MCU flash or the user does that."""
        try:
            head = self.head()
        except UpdateError:
            return
        record = self.state / "kalico-synced"
        if self._read(record) == head or not (self.klipper / ".git").exists():
            return
        if not self._kalico_retry.ready(head):
            return
        if self.printing():
            return
        try:
            branch = self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=self.klipper).decode().strip()
            dirty = self.git("status", "--porcelain", "--untracked-files=no", cwd=self.klipper).strip()
        except UpdateError as e:
            self.log("Kalico: can't read the checkout (%s)" % e)
            return
        if branch == "HEAD" or dirty:
            self.log("Kalico: %s, left as it is" % ("not on a branch" if branch == "HEAD" else "has local changes"))
            write_atomic(record, (head + "\n").encode())
            return
        locks = [n for n in ("index.lock", "shallow.lock") if (self.klipper / ".git" / n).exists()]
        if locks:
            # Moonraker's update manager works on the same checkout: one git at a time.
            self.log("Kalico: %s present (another git at work); trying again later" % ", ".join(locks))
            self._again = True
            return
        try:
            before = self.git("rev-parse", "HEAD", cwd=self.klipper).decode().strip()
            try:
                self.git("fetch", "--quiet", "--depth", "1", "origin", branch, cwd=self.klipper,
                         timeout=NET_TIMEOUT)
            finally:
                # A killed or failed fetch leaves its half-received pack behind (23 MB each)
                for tmp in (self.klipper / ".git" / "objects" / "pack").glob("tmp_*"):
                    tmp.unlink(missing_ok=True)
            after = self.git("rev-parse", "FETCH_HEAD", cwd=self.klipper).decode().strip()
            if after != before:
                self.git("reset", "--quiet", "--hard", "FETCH_HEAD", cwd=self.klipper)
                self._needs.add("klipper")
        except UpdateError as e:
            wait = self._kalico_retry.failed(head)
            self.log("Kalico: not updated (%s); trying again in %s" % (e, minutes(wait)))
            return
        self._kalico_retry.succeeded()
        write_atomic(record, (head + "\n").encode())
        self.log("Kalico (%s): %s" % (branch, "updated %s -> %s" % (before[:9], after[:9])
                                      if after != before else "already up to date"))

    # ---- MCU firmware -----------------------------------------------------------
    def mcu_firmware(self):
        """{hex name: sha256} from mcu-firmware/ in the checkout, each file checked
        against its SHA256SUMS; None when there is none or it doesn't verify."""
        folder = self.repo / MCU_FIRMWARE_DIR
        sums = folder / "SHA256SUMS"
        if not sums.is_file():
            return None
        listed = {}
        for line in sums.read_text().splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].lstrip("*") in MCU_BOARDS:
                listed[parts[1].lstrip("*")] = parts[0].lower()
        for name, want in listed.items():
            path = folder / name
            if not path.is_file() or sha256(path) != want:
                self.log("MCU firmware: %s doesn't match SHA256SUMS; not flashing" % name)
                return None
        return listed

    def mcu_versions(self) -> dict:
        objects = "&".join(n.replace(" ", "%20") + "=mcu_version" for n in MCU_BOARDS.values())
        try:
            st = self.api("/printer/objects/query?" + objects, timeout=5)["result"]["status"]
        except Exception:
            return {}
        return {name: (st.get(mcu) or {}).get("mcu_version") for name, mcu in MCU_BOARDS.items()}

    def sync_mcu(self):
        """Flash the boards whose firmware in mcu-firmware/ differs (by sha256) from
        what was last flashed. A board already reporting VERSION is only recorded.
        A set of files that failed is not retried until it changes."""
        wanted = self.mcu_firmware()
        if not wanted:
            return
        record = self.state / "mcu-flashed.json"
        failed = self.state / "mcu-failed"
        try:
            flashed = json.loads(record.read_text())
        except (OSError, ValueError):
            flashed = {}
        todo = sorted(n for n, h in wanted.items() if flashed.get(n) != h)
        if not todo:
            return
        version_file = self.repo / MCU_FIRMWARE_DIR / "VERSION"
        version = version_file.read_text().strip() if version_file.is_file() else ""
        if version:
            running = self.mcu_versions()
            current = [n for n in todo if running.get(n) == version]
            if current:
                flashed.update({n: wanted[n] for n in current})
                self._save_flashed(record, flashed)
                self.log("MCU firmware: %s already on %s" % (", ".join(current), version))
                todo = [n for n in todo if n not in current]
                if not todo:
                    return
        attempt = ",".join("%s=%s" % (n, wanted[n]) for n in todo)
        # A power-on flash still queued (the installer's, or one of these) owns
        # the boards: a live flash now would reflash boards it already did and
        # end in a failure banner for the ones it's still retrying.
        if (self.ocdir / "mcu-flash-pending" / "flash.sh").exists():
            return
        if not self.live_flash:
            # Queued once per set of files: the boards report the new VERSION
            # after the power-on flash, and a flash that failed there isn't
            # queued again until the files change.
            if self._read(failed) == attempt:
                return
            if self.stage_boot_flash(todo, wanted):
                write_atomic(failed, (attempt + "\n").encode())
                try:
                    self.api("/printer/gcode/script", "POST", {"script": 'RESPOND MSG="OpenCreator: '
                             'MCU firmware update queued; power the printer off and on to flash it"'})
                except Exception:
                    pass
            return
        if self._read(failed) == attempt or self.printing():
            return
        flasher = self.ocdir / "mcu-flash" / "oc-mcu-flash"
        if not flasher.is_file():
            self.log("MCU firmware: %s is missing; not flashing" % flasher)
            return
        with tempfile.TemporaryDirectory(prefix="oc-mcu-") as work:
            for name in todo:
                shutil.copy2(str(self.repo / MCU_FIRMWARE_DIR / name), os.path.join(work, name))
            self.log("MCU firmware: flashing %s" % ", ".join(todo))
            try:
                r = subprocess.run(["sh", str(flasher), work], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, timeout=MCU_FLASH_TIMEOUT)
                output, code = r.stdout.decode("utf-8", "replace"), r.returncode
            except subprocess.TimeoutExpired:
                output, code = "timed out", -1
        # oc-mcu-flash prints "<board>: flashed" for each board that took
        boards = {"eboard": "eBoard.hex", "eheaterboard": "heaterBoard.hex",
                  "levelboard": "levelBoard.hex", "mainboard": "mainBoardGD.hex"}
        done = [boards[line.split(":")[0]] for line in output.splitlines()
                if line.endswith(": flashed") and line.split(":")[0] in boards]
        flashed.update({n: wanted[n] for n in done if n in todo})
        self._save_flashed(record, flashed)
        if code == 0 and set(todo) <= set(done):
            if failed.exists():
                failed.unlink()
            self.log("MCU firmware: flashed %s" % ", ".join(todo))
            return
        write_atomic(failed, (attempt + "\n").encode())
        last = output.strip().splitlines()[-1] if output.strip() else "no output"
        self.log("MCU firmware: flashing failed (%s); not retried live until the files change" % last)
        self.stage_boot_flash([n for n in todo if n not in done], wanted)
        try:
            self.api("/printer/gcode/script", "POST", {"script": 'RESPOND TYPE=error MSG="OpenCreator: '
                     'MCU firmware update failed; see %s"' % (self.log_path or "the updater log")})
        except Exception:
            pass

    def queue_tunneled_mcu(self):
        """Queue the boards whose firmware in mcu-firmware/ is newer for the next
        power-on, when tunneled.sh flashes them before it starts the tunnel. The
        boards talk to the SBC, so what they run comes from what was flashed: the
        power-on flash's records, or else the package the installer flashed."""
        wanted = self.mcu_firmware()
        if not wanted:
            return
        marker = self._read(self.ocdir / "mcu-firmware.commit")
        records = self.ocdir / "mcu-flashed"
        flashed = {}
        if (records / "marker").is_file() and self._read(records / "marker") == marker:
            flashed = {n: self._read(records / n) for n in wanted}
        version = self._read(self.repo / MCU_FIRMWARE_DIR / "VERSION")
        installed = bool(version) and marker.startswith(version)
        todo = {n: h for n, h in wanted.items() if (flashed.get(n) or (h if installed else None)) != h}
        pending = self.ocdir / "mcu-flash-pending"
        if (pending / "flash.sh").exists():
            if not (pending / "SHA256SUMS").is_file():
                self.log("MCU firmware: the installer's is waiting for a power-on; switch the printer off "
                         "and on, then run oc-tunneled again")
                return
            queued = self._read(pending / "SHA256SUMS")
            if todo and dict(reversed(line.split()) for line in queued.splitlines()) == todo:
                self.log("MCU firmware: %s still waiting to be flashed. %s" % (", ".join(sorted(todo)), POWER_ON))
                return
            shutil.rmtree(str(pending))
        elif todo and (pending / "flash.sh.failed").exists():
            self.log("MCU firmware: the last flash failed, see /usr/data/logs/oc-mcu-flash-pending.log; "
                     "queueing it again")
        if not todo:
            self.log("MCU firmware: already up to date")
        elif self.stage_boot_flash(sorted(todo), wanted):
            self.log(POWER_ON)

    def stage_boot_flash(self, names, wanted) -> bool:
        """Leave the boards for startup.sh (tunneled.sh on a tunneled printer) to
        flash at the next power-on; True if they were staged (sync_mcu doesn't get
        here while a power-on flash is still queued)."""
        pending = self.ocdir / "mcu-flash-pending"
        if not names:
            return False
        controls = sorted(self.control.glob("[0-9]*")) if self.control.is_dir() else []
        tools = [controls[-1] / t for t in ("IAPCommand", "ISPCommand")] if controls else []
        if not tools or not all(t.is_file() for t in tools):
            self.log("MCU firmware: no IAPCommand/ISPCommand under %s; not staged for startup" % self.control)
            return False
        shutil.rmtree(str(pending), ignore_errors=True)
        pending.mkdir(parents=True)
        for path in [self.repo / MCU_FIRMWARE_DIR / n for n in names] + tools:
            shutil.copy2(str(path), str(pending / path.name))
            os.chmod(str(pending / path.name), 0o755 if path in tools else 0o644)
        write_atomic(pending / "SHA256SUMS",
                     "".join("%s  %s\n" % (wanted[n], n) for n in sorted(names)).encode())
        write_atomic(pending / "flash.sh", BOOT_FLASH_SH.encode(), 0o755)
        self.log("MCU firmware: %s staged for flashing at the next power-on" % ", ".join(names))
        return True

    def _save_flashed(self, record: Path, flashed: dict):
        self.state.mkdir(parents=True, exist_ok=True)
        write_atomic(record, json.dumps(flashed, indent=1, sort_keys=True).encode())

    # ---- update mode (updates.conf) and OC_UPDATE ----------------------------------
    def respond(self, msg, error=False):
        """A line in the Fluidd/Mainsail console (and the log)."""
        self.log(msg)
        try:
            self.api("/printer/gcode/script", "POST", {"script": 'RESPOND %sMSG="%s"' % (
                "TYPE=error " if error else "", msg.replace('"', "'"))})
        except Exception:
            pass

    def mode(self) -> str:
        """off, manual or auto from updates.conf, written with the default (auto)
        when missing. Changes are logged once."""
        text = None
        try:
            text = self.updates_conf.read_text(errors="replace")
        except FileNotFoundError:
            try:
                write_atomic(self.updates_conf, UPDATES_CONF_TEXT.encode(), 0o644)
                self.log("%s: written (mode: %s)" % (UPDATES_CONF, DEFAULT_MODE))
                text = UPDATES_CONF_TEXT
            except (OSError, UpdateError) as e:
                self.log("%s: could not write it (%s)" % (UPDATES_CONF, e))
        except OSError:
            pass
        m = re.search(r"^[ \t]*mode[ \t]*[:=][ \t]*([A-Za-z]+)", text or "", re.M)
        value = m.group(1).lower() if m else None
        mode = value if value in UPDATE_MODES else DEFAULT_MODE if value is None else UNKNOWN_MODE
        if mode != self._mode:
            note = "" if value in UPDATE_MODES else " (%s)" % (
                "no mode set" if value is None else "'%s' isn't off, manual or auto" % value)
            self.log("update mode: %s%s, from %s" % (mode, note, self.updates_conf))
            self._mode = mode
        return mode

    def take_request(self):
        """(requested, commits) once for each OC_UPDATE. The request file's
        first line is the timestamp; following lines are forced commit hashes."""
        try:
            text = self.request_file.read_text(errors="replace")
            self.request_file.unlink()
        except FileNotFoundError:
            return False, []
        except OSError as e:
            self.log("can't clear the update request %s (%s)" % (self.request_file, e))
            return False, []
        commits = [line.strip() for line in text.splitlines()[1:] if line.strip()]
        return True, commits

    def pending(self):
        """The checkout's commit when it hasn't been fully applied, else None.
        Local only: no network, and no clone when the checkout is missing."""
        if not (self.repo / ".git").is_dir():
            return None
        try:
            head = self.head()
        except UpdateError:
            return None
        applied = self._read(self.applied) == head and self._read(self.merge_version) == MERGE_VERSION
        if applied and self._read(self.loopscript_applied) == head:
            return None
        return head

    def announce_pending(self):
        """manual: say once per commit that an update is waiting for OC_UPDATE."""
        head = self.pending()
        if head is None or head == self._announced:
            return
        self._announced = head
        self.respond("OpenCreator update %s is downloaded but not fully installed (updates.conf: "
                     "mode: manual). Run OC_UPDATE to install it." % head[:7])

    def update_pass(self, force_files=()):
        """Configs, then OpenCreator's own files, Kalico and the MCU firmware.
        Kalico and the MCU firmware go ahead even when a config didn't merge:
        Klipper breaks when they fall out of step, not over a config conflict."""
        ok = True
        try:
            ok = self.apply(force_files=force_files) if force_files else self.apply()
        except Exception as e:                  # keep going whatever happens
            ok = False
            self._again = True
            self.log("update failed: %s" % e)
        try:
            self.sync_kalico()
        except Exception as e:
            self._again = True
            self.log("Kalico update failed: %s" % e)
        try:
            self.sync_mcu()
        except Exception as e:
            self._again = True
            self.log("MCU firmware update failed: %s" % e)
        self.note_restart()
        return ok

    def handle_request(self, mode, force_commits=()):
        """OC_UPDATE: one full pass now, in manual or auto, only while idle."""
        if mode == "off":
            self.respond("OC_UPDATE: updates are off (updates.conf: mode: off). Set mode: manual "
                         "or auto to install updates.", error=True)
            return
        if self.printing():
            self.respond("OC_UPDATE: not while printing or with a heater on (or while Moonraker "
                         "can't confirm the printer is idle). Run it again once the printer is idle "
                         "and cool.", error=True)
            return
        force_files = ()
        if force_commits:
            try:
                force_files = self.force_files(force_commits)
            except (UpdateError, OSError) as e:
                self.respond("OC_UPDATE: %s" % e, error=True)
                return
            if not force_files:
                self.log("force commits changed no template config files: %s"
                         % ", ".join(force_commits))
        head = self.pending()
        self.respond("OC_UPDATE: installing OpenCreator %s" % head[:7] if head else
                     "OC_UPDATE: checking configs, Kalico and MCU firmware")
        self._conflicted = None                 # asked for: retry a conflicted merge too
        self._retry.succeeded()                 # and one that failed on the network
        self._kalico_retry.succeeded()
        ok = self.update_pass(force_files) if force_files else self.update_pass()
        self._announced = self.pending()
        if ok:
            self.respond("OC_UPDATE: done. Restart Klipper to load it; startup files take effect "
                         "after the next reboot.")
        else:
            self.respond("OC_UPDATE: finished with problems; see %s" % (self.log_path or "the updater log"),
                         error=True)

    def tick(self):
        """One minute's work: an OC_UPDATE request, else what the mode says."""
        mode = self.mode()
        requested, force_commits = self.take_request()
        if requested:
            self.handle_request(mode, force_commits)
        elif mode == "auto":
            self.update_pass()
        elif mode == "manual":
            self.announce_pending()

    def load_state(self):
        try:
            s = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return
        if not isinstance(s, dict) or s.get("boot") != boot_id():
            return                              # an earlier boot's /proc/uptime times
        self._mode, self._announced = s.get("mode"), s.get("announced")
        self._restarted_for, self._conflicted = s.get("restarted_for"), _tuples(s.get("conflicted"))
        self._retry.restore(s.get("retry"))
        self._kalico_retry.restore(s.get("kalico_retry"))

    def save_state(self):
        now = uptime()
        # A retry time already past had its chance this check: it isn't due again.
        due = [b.at for b in (self._retry, self._kalico_retry) if b.key is not None and b.at > now]
        if self._again:
            due.append(now + 60)
        s = {"boot": boot_id(), "mode": self._mode, "announced": self._announced,
             "restarted_for": self._restarted_for, "conflicted": self._conflicted,
             "retry": self._retry.dump(), "kalico_retry": self._kalico_retry.dump(),
             # busy: put off for a print, so the watcher waits for one to end
             # (a curl, not 17 MB of Python every minute)
             "busy": self._busy,
             "due": int(min(due)) + 1 if due else None}
        write_atomic(self.state_file, json.dumps(s).encode())

    def run_tick(self):
        """One check for the shell watcher (99-opencreator-updater.sh), which
        starts Python only when something this acts on changed or a put-off step
        is due, so the updater isn't resident on 256 MB printers."""
        self.load_state()
        self._again = self._busy = False
        try:
            self.tick()
        except Exception as e:                  # the watcher keeps going whatever happens
            self._again = True
            self.log("update check failed: %s" % e)
        self.save_state()


# ---- tunnel SBC -------------------------------------------------------------------

class PiUpdater(Updater):
    """A tunnel SBC: run once after Moonraker's update manager pulls
    opencreator-tunnel, then pull Klipper."""

    def __init__(self, config_dir=None, repo=None, **kw):
        home = Path.home()
        repo = Path(repo) if repo else Path(__file__).resolve().parents[2]
        config = config_dir or os.environ.get("OC_UPDATER_CONFIG_DIR", str(home / "printer_data" / "config"))
        self.klipper = Path(os.environ.get("OC_UPDATER_KLIPPER_DIR", str(home / "klipper")))
        kw.setdefault("moonraker", os.environ.get("OC_UPDATER_MOONRAKER_API", MOONRAKER))
        super().__init__(config, repo, "pi/config", patterns=("**/*.cfg", ".fluidd-theme/*"), **kw)

    def pull_klipper(self) -> bool:
        if not (self.klipper / ".git").is_dir():
            self.log("klipper: %s is not a git checkout, skipping" % self.klipper)
            return False
        try:
            before = self.git("rev-parse", "HEAD", cwd=self.klipper).strip()
            self.git("fetch", "--quiet", cwd=self.klipper, timeout=NET_TIMEOUT)
            self.git("merge", "--ff-only", "--quiet", "@{u}", cwd=self.klipper)
            after = self.git("rev-parse", "HEAD", cwd=self.klipper).strip()
        except UpdateError as e:
            self.log("klipper: left as it is (%s)" % e)
            return False
        self.log("klipper: %s" % ("updated %s -> %s" % (before[:9].decode(), after[:9].decode())
                                  if before != after else "already up to date"))
        return before != after

    def run(self, restart=True, force_commits=()):
        self.log("OpenCreator Updater: syncing %s from %s" % (self.config, self.repo / self.template_rel))
        try:
            head = self.head()
        except UpdateError:
            head = None
        try:
            force_files = self.force_files(force_commits) if force_commits else ()
            changed, conflicts = self.merge_configs(
                self.repo / self.template_rel, urgent=self.urgent(), force_files=force_files)
            self.repair_heater_control()
            self.record_success(conflicts, head)
        finally:
            self.cleanup()
        if self.pull_klipper() or changed:
            self._needs.add("klipper")
        if restart:
            self.restart_klipper(conflicts)
            self.note_restart()
        return 1 if conflicts else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="OpenCreator config updater")
    ap.add_argument("where", choices=("soc", "pi"))
    ap.add_argument("--once", action="store_true", help="soc: apply once instead of watching")
    ap.add_argument("--config-dir", help="merge into this config folder instead (testing)")
    ap.add_argument("--repo", help="take the templates from this checkout instead (testing)")
    ap.add_argument("--no-restart", action="store_true", help="don't restart Klipper")
    ap.add_argument("--no-loopscript", action="store_true", help="soc: leave OpenCreator's own folders alone")
    ap.add_argument("--stdout", action="store_true", help="soc: log to the terminal")
    ap.add_argument("--no-mcu", action="store_true", help="soc --once or --tunneled: don't flash MCU firmware")
    ap.add_argument("--no-kalico", action="store_true", help="soc --once: don't update Kalico")
    ap.add_argument("--tunneled", action="store_true",
                    help="soc: a tunneled printer, update OpenCreator's own folders and queue the MCU firmware")
    ap.add_argument("--tick", action="store_true",
                    help="soc: one check, as the watcher (99-opencreator-updater.sh) runs it")
    ap.add_argument("--force-commit", action="append", default=[], metavar="COMMIT",
                    help="force-overwrite the configs changed by COMMIT, or all for every config (repeatable)")
    a = ap.parse_args(argv)
    if a.where == "pi":
        try:
            return PiUpdater(config_dir=a.config_dir, repo=a.repo).run(
                restart=not a.no_restart, force_commits=a.force_commit)
        except (UpdateError, OSError) as e:
            print("opencreator updater: %s" % e, file=sys.stderr)
            return 1
    if a.force_commit and not (a.once or a.config_dir):
        ap.error("--force-commit needs --once or --config-dir")
    kw = {"log_path": None} if a.stdout else {}
    u = SocUpdater(config_dir=Path(a.config_dir) if a.config_dir else SOC_CONFIG,
                   clone=Path(a.repo) if a.repo else SOC_CLONE, **kw)
    if a.tunneled:
        return 0 if u.sync_tunneled(mcu=not a.no_mcu) else 1
    if a.once or a.config_dir:
        try:
            u.apply(restart=not a.no_restart, loopscript=not a.no_loopscript and not a.config_dir,
                    force_commits=a.force_commit)
        except (UpdateError, OSError) as e:
            print("opencreator updater: %s" % e, file=sys.stderr)
            return 1
        if not a.config_dir and not a.no_kalico:
            u.sync_kalico()
        if not a.config_dir and not a.no_mcu:
            u.sync_mcu()
        if not a.config_dir:
            u.note_restart()
        return 0
    if a.tick:
        u.run_tick()
        return 0
    # "soc" alone: the watcher is the shell loop. Updaters from before it run
    # this file this way after an update replaced it, so hand over to the loop.
    os.execv("/bin/sh", ["sh", str(WATCHER)])


if __name__ == "__main__":
    sys.exit(main())
