# The OC_PLUGINS and OC_PLUGIN_MARKET dialogs, and installing, updating and removing
# plugins from them and from the OC_PLUGIN_* macros. Also switchscreen, switchhost, and
# OC_CONFIG_SYNC of an SBC, which oc_commands.py does. And what has to restart before an update
# or a plugin is used: a warning for as long as it is so, and a dialog once. A Klipper module that oc-plugin sync
# links and configures; see write_menu in oc_plugin.py.
#
# What they list is read from a file each time a dialog opens: as macro variables it
# went into printer.log with the rest of the config, at every start.
#
# The work is done by `oc-plugin --job`, a process of its own, so Klipper goes on meanwhile.
# Only ids go to it, never addresses: any G-code file could name one.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import json
import os
import re
import subprocess
import time

CLOSE = "Close|_OC_PLUGINS_CLOSE"
OC_PLUGIN = os.path.join(os.path.dirname(os.path.realpath(__file__)), "oc-plugin")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")
PRINTER = "/usr/data/opencreator/"      # where this is on the printer
LOOK_EVERY = 0.5
MOST_LINES = 8
LOOK_AFTER = 30.        # after a start, and then
LOOK_RESTART = 10.
# What to say, and the button that does it. The first one that is true for this machine counts;
# an SBC has one for the printer and one for itself.
RESTARTS = {
    "power": ("The printer's boards have to be updated. Switch the printer off, wait 10 seconds and switch it on "
              "again. A restart isn't enough. Then leave it on for a few minutes, until they are done.", None),
    "reboot": ("OpenCreator was updated. Restart the printer to finish the update.",
               "Restart the printer|_OC_RESTART WHAT=reboot|primary"),
    "printer": ("The printer was updated too. Switch it off and on to finish the update.", None),
    "klipper": ("OpenCreator was updated. Restart Klipper to finish the update.",
                "Restart Klipper|_OC_RESTART WHAT=klipper|primary"),
    "plugins": ("A plugin was changed. Restart to finish it.", "Restart to finish|OC_PLUGIN_RESTART|primary"),
}
SCREENS = (("happy", "HappyScreen"), ("helix", "HelixScreen"), ("grumpy", "GrumpyScreen"))


def _uptime():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def _process_start():
    """When this process began, in seconds since boot. RESTART reads the configs again, but only
    a new process has new code."""
    with open("/proc/self/stat") as f:
        return int(f.read().rpartition(")")[2].split()[19]) / os.sysconf("SC_CLK_TCK")


def _boot_id():
    with open("/proc/sys/kernel/random/boot_id") as f:
        return f.read().strip()


class PluginMenu:
    def __init__(self, config):
        self.path = config.get("path")
        folder = os.path.dirname(self.path)
        self.link = os.path.join(folder, ".link.json")
        self.synced = os.path.join(folder, ".config-sync.json")
        self.log = os.path.join(folder, ".job.log")
        self.result = os.path.join(folder, ".job.json")
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        self.job = None             # the running process
        self.doing = ""
        self.back = ()              # the button that leads back to where it was started
        self.said = 0               # how much of its log has been shown
        self.waiting = []           # services that have to restart before a change works
        self.updated = os.path.join(folder, ".restart.json")            # left by opencreator_updater.py
        self.of_printer = os.path.join(folder, ".printer-restart.json")  # by oc_pair.py, on an SBC
        self.loaded = _uptime()
        self.warned = []            # its entries among Klipper's own warnings
        self.told = None            # what the dialog was shown for
        self.printer.register_event_handler("klippy:ready", self._ready)
        for name, handler in (("_OC_PLUGIN_LIST", self.cmd_list),
                              ("OC_PLUGIN_INFO", self.cmd_info),
                              ("_OC_PLUGIN_MARKET_LIST", self.cmd_market),
                              ("OC_PLUGIN_UNOFFICIAL", self.cmd_unofficial),
                              ("OC_PLUGIN_MARKET_INFO", self.cmd_market_info),
                              ("_OC_PLUGIN_INSTALL", self.cmd_install),
                              ("_OC_PLUGIN_UPDATE", self.cmd_update),
                              ("_OC_PLUGIN_REMOVE", self.cmd_remove),
                              ("OC_PLUGIN_ENABLE", self.cmd_enable),
                              ("OC_PLUGIN_DISABLE", self.cmd_disable),
                              ("OC_PLUGIN_RESTART", self.cmd_restart),
                              ("_OC_RESTART", self.cmd_restart_updated),
                              ("_OC_SWITCHSCREEN", self.cmd_screen),
                              ("_OC_SWITCHHOST", self.cmd_host),
                              ("_OC_CONFIG_SYNC", self.cmd_config_sync),
                              ("_OC_PLUGINS_CLOSE", self.cmd_close)):
            self.gcode.register_command(name, handler)

    # ---- dialogs

    def _read(self, key):
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)[key]
        except (OSError, ValueError, KeyError) as e:
            raise self.gcode.error("The plugin list couldn't be read (%s). Run oc-plugin sync over SSH." % e)

    def _find(self, key, wanted):
        return next((plugin for plugin in self._read(key) if plugin["id"] == wanted), None)

    @staticmethod
    def _choices(command, plugins):
        """A button for each. Without a colour it's grey; "secondary" is not on every screen."""
        return [("%s|%s ID=%s|%s" % (one["label"], command, one["id"], one["color"])).rstrip("|") for one in plugins]

    def _show(self, title, texts, buttons, *footer):
        self._show_lines(title, ["text " + text for text in texts] + ["button " + button for button in buttons], footer)

    def _show_lines(self, title, body, footer):
        lines = ["end", "begin " + title] + body
        lines += ["footer_button " + button for button in footer + (CLOSE,)]
        for line in lines + ["show"]:
            self.gcode.respond_raw("// action:prompt_" + line)

    def _show_one(self, plugin, back):
        # the buttons side by side under the first line, which says who made it: below the rest
        # they would be off the screen
        texts = ["text " + text for text in plugin["lines"]]
        buttons = ["button " + button for button in plugin.get("buttons", [])]
        if buttons:
            buttons = ["button_group_start"] + buttons + ["button_group_end"]
        self._show_lines(plugin["title"], texts[:1] + buttons + texts[1:], ("Back|" + back,))

    def cmd_list(self, gcmd):
        plugins = self._read("plugins")
        buttons = self._choices("OC_PLUGIN_INFO", plugins)
        if plugins:
            buttons.append("Update all|_OC_PLUGIN_UPDATE|info")
        if self.waiting:
            buttons.append("Restart to finish|OC_PLUGIN_RESTART|warning")
        self._show("Plugins (%d)" % len(plugins),
                   ["Tap a plugin for its details." if plugins else
                    "No plugins are installed. The Marketplace has some."],
                   buttons, "Marketplace|OC_PLUGIN_MARKET")

    def cmd_info(self, gcmd):
        wanted = gcmd.get("ID", "").lower()
        plugin = self._find("plugins", wanted)
        if plugin is None:
            raise gcmd.error("No plugin with ID %s" % wanted)
        self._show_one(plugin, "OC_PLUGINS")

    def cmd_market(self, gcmd):
        market = self._read("market")
        official = [plugin for plugin in market if not plugin["ask"]]
        self._show("Official plugins (%d)" % len(official),
                   ["Made or checked by OpenCreator. Grey: installed. Red: doesn't run on this printer." if market else
                    "The plugin catalog couldn't be read. Run oc-plugin search over SSH to fetch it."],
                   self._choices("OC_PLUGIN_MARKET_INFO", official),
                   "Unofficial|OC_PLUGIN_UNOFFICIAL", "Installed|OC_PLUGINS")

    def cmd_unofficial(self, gcmd):
        others = [plugin for plugin in self._read("market") if plugin["ask"]]
        self._show("Unofficial plugins (%d)" % len(others),
                   ["Not made or checked by OpenCreator. They can be dangerous and can prevent printing: "
                    "only install one if you trust who made it."],
                   self._choices("OC_PLUGIN_MARKET_INFO", others),
                   "Official|OC_PLUGIN_MARKET", "Installed|OC_PLUGINS")

    def cmd_market_info(self, gcmd):
        wanted = gcmd.get("ID", "").lower()
        plugin = self._find("market", wanted)
        if plugin is None:
            raise gcmd.error("No plugin with ID %s in the catalog" % wanted)
        self._show_one(plugin, "OC_PLUGIN_UNOFFICIAL" if plugin["ask"] else "OC_PLUGIN_MARKET")

    def cmd_close(self, gcmd):
        self.gcode.respond_raw("// action:prompt_end")

    # ---- changes

    def _id(self, gcmd):
        wanted = gcmd.get("ID", "").strip().lower()
        if wanted and not ID_RE.match(wanted):
            raise gcmd.error("ID is a plugin's name in the catalog, like hello. "
                             "To install from an address, use oc-plugin install over SSH.")
        return wanted

    def cmd_install(self, gcmd):
        wanted = self._id(gcmd)
        if not wanted:
            return self.cmd_market(gcmd)
        plugin = self._find("market", wanted)
        if plugin is None or (plugin["ask"] and gcmd.get("CONFIRM", "0") != "1"):
            return self.cmd_market_info(gcmd)       # what it is and that nobody checked it, with the button
        there = ["--on", plugin["on"]] if plugin["on"] else []
        self._start(gcmd, "Installing %s" % plugin["title"], there + ["install", wanted])

    def cmd_update(self, gcmd):
        wanted = self._id(gcmd)
        self._start(gcmd, "Updating %s" % (wanted or "all plugins"), ["update"] + ([wanted] if wanted else []))

    def cmd_remove(self, gcmd):
        wanted = self._id(gcmd)
        if not wanted:
            return self.cmd_list(gcmd)
        plugin = self._find("plugins", wanted)
        if plugin is None:
            raise gcmd.error("No plugin with ID %s" % wanted)
        if gcmd.get("CONFIRM", "0") != "1":
            self._show("Remove %s?" % plugin["title"], ["Its settings and data are deleted too."],
                       ["Remove|_OC_PLUGIN_REMOVE ID=%s CONFIRM=1|error" % wanted],
                       "Back|OC_PLUGIN_INFO ID=%s" % wanted)
            return
        self._start(gcmd, "Removing %s" % plugin["title"], ["remove", wanted])

    def cmd_enable(self, gcmd):
        self._switch(gcmd, "enable", "Turning on %s")

    def cmd_disable(self, gcmd):
        self._switch(gcmd, "disable", "Turning off %s")

    def _switch(self, gcmd, what, doing):
        wanted = self._id(gcmd)
        if not wanted:
            raise gcmd.error("Say which plugin: ID=<its ID>")
        self._start(gcmd, doing % wanted, [what, wanted])

    def cmd_restart(self, gcmd):
        if not self.waiting:
            raise gcmd.error("No plugin is waiting for a restart")
        self._start(gcmd, "Restarting %s" % " and ".join(self.waiting), ["restart-services"] + self.waiting)
        self.waiting = []

    # ---- what has to restart

    def _ready(self):
        self.told = None
        self.reactor.register_timer(self._look_restart, self.reactor.monotonic() + LOOK_AFTER)

    def _needed(self):
        needed = []
        here = OC_PLUGIN.startswith(PRINTER)
        state = self._json(self.updated)
        if state.get("boot") != _boot_id():
            state = {}
        if here:
            if os.path.exists(PRINTER + "mcu-flash-pending/flash.sh"):
                return ["power"]
            if "reboot" in state:
                return ["reboot"]
        else:
            other = self._json(self.of_printer).get("need")
            needed += {"power": ["power"], "reboot": ["printer"]}.get(other, [])
        if state.get("klipper", 0) > _process_start() or state.get("config", 0) > self.loaded:
            return needed + ["klipper"]
        return needed + (["plugins"] if self.waiting else [])

    def _busy_printing(self):
        stats = self.printer.lookup_object("print_stats", None)
        return stats is not None and stats.get_status(self.reactor.monotonic())["state"] in ("printing", "paused")

    def _busy(self):
        """Printing, or a macro or a calibration that may have a dialog of its own."""
        now = self.reactor.monotonic()
        idle = self.printer.lookup_object("idle_timeout", None)
        return (self.job is not None or self._busy_printing()
                or idle is not None and idle.get_status(now)["state"] == "Printing")

    def _look_restart(self, eventtime):
        needed = self._needed()
        self._warn([RESTARTS[one][0] for one in needed])
        if self.told is None:
            self.told = needed          # it was so before this start: the warning is enough
        self.told = [one for one in self.told if one in needed]
        new = [one for one in needed if one not in self.told]
        if new and not self._busy():
            self.told += new
            buttons = [RESTARTS[one][1] for one in new if RESTARTS[one][1]]
            texts = [RESTARTS[one][0] for one in new]
            if buttons:
                texts.append("The heaters turn off, and the printer has to home again.")
            self._show("Restart needed", texts, buttons)
        return eventtime + LOOK_RESTART

    def _warn(self, texts):
        """Klipper's warnings are in Fluidd, Mainsail and HappyScreen for as long as they are true."""
        if texts == [warning["message"] for warning in self.warned]:
            return
        config = self.printer.lookup_object("configfile")
        old, self.warned = self.warned, [{"type": "runtime_warning", "message": text} for text in texts]
        for name in ("runtime_warnings", "status_warnings"):
            kept = [warning for warning in getattr(config, name) if not any(warning is one for one in old)]
            setattr(config, name, kept + self.warned)

    def cmd_restart_updated(self, gcmd):
        if self._busy_printing():
            raise gcmd.error("Not while printing: this can be done when the print is over")
        if gcmd.get("WHAT", "").lower() == "reboot":
            self._show("Restarting the printer", ["It's back in a few minutes."], [])
            # Not Moonraker's reboot_machine: that one wants sudo, which the printer doesn't have
            subprocess.Popen(["sh", "-c", "sleep 3; sync; /sbin/reboot"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        else:
            self._start(gcmd, "Restarting Klipper", ["restart-services", "klipper"])

    # ---- the touchscreen, and the settings of a printer and its SBC

    def cmd_screen(self, gcmd):
        wanted = gcmd.get("SCREEN", "").strip().lower()
        names = dict(SCREENS)
        wanted = wanted[:-6] if wanted.endswith("screen") else wanted
        if not wanted:
            return self._show("Touchscreen", ["Which one should the printer show? It stays after a restart."],
                              ["%s|switchscreen screen=%s|primary" % (name, one) for one, name in SCREENS])
        if wanted not in names:
            raise gcmd.error("screen is happy, helix or grumpy")
        self._start(gcmd, "Switching to %s" % names[wanted], ["switchscreen", wanted], (), "oc_commands.py")

    def cmd_host(self, gcmd):
        # Klipper runs here, so it can only go to the other one
        here = "printer" if OC_PLUGIN.startswith(PRINTER) else "sbc"
        wanted = gcmd.get("HOST", "").strip().lower()
        if wanted not in ("", "printer", "sbc"):
            raise gcmd.error("host is printer or sbc")
        if wanted == here:
            raise gcmd.error("Klipper is on the %s already" % ("SBC" if here == "sbc" else "printer"))
        there = "printer" if here == "sbc" else "sbc"
        if gcmd.get("CONFIRM", "0") != "1":
            whose = "the printer itself" if there == "printer" else "the SBC"
            return self._show("Run Klipper on %s?" % whose, [
                "Klipper runs on %s now. The settings go along, the printer restarts, and the heaters turn off. "
                "It takes a few minutes." % ("this SBC" if here == "sbc" else "the printer"),
                "The web page is at the other one's address after that."],
                ["Move Klipper|switchhost host=%s CONFIRM=1|warning" % there])
        self._start(gcmd, "Moving Klipper to %s" % ("the printer" if there == "printer" else "the SBC"),
                    ["switchhost", there], (), "oc_commands.py")

    @staticmethod
    def _json(path):
        try:
            with open(path, encoding="utf-8") as f:
                got = json.load(f)
            return got if isinstance(got, dict) else {}
        except (OSError, ValueError):
            return {}

    def cmd_config_sync(self, gcmd):
        to, source = gcmd.get("TO", "").strip().lower(), gcmd.get("FROM", "").strip().lower()
        auto, sure = gcmd.get("AUTO", "").strip(), gcmd.get("CONFIRM", "0") == "1"
        back = ("Back|OC_CONFIG_SYNC",)
        if to not in ("", "printer") or source not in ("", "printer") or auto not in ("", "0", "1") \
                or len([1 for one in (to, source, auto) if one]) > 1:
            raise gcmd.error("Use one of TO=PRINTER, FROM=PRINTER, AUTO=1 and AUTO=0")
        if auto:
            return self._start(gcmd, "Turning the copying %s" % ("on" if auto == "1" else "off"),
                               ["config-sync", "auto", "on" if auto == "1" else "off"], back, "oc_commands.py")
        if not to and not source:
            return self._show_sync()
        if not sure:
            whose, where = ("this SBC", "the printer") if to else ("the printer", "this SBC")
            return self._show("Copy the settings?",
                              ["The settings on %s are replaced by the ones of %s: configs, calibrations and tool "
                               "offsets. The files as they were are kept in .oc-config-sync." % (where, whose)],
                              ["Copy|OC_CONFIG_SYNC %s=PRINTER CONFIRM=1|warning" % ("TO" if to else "FROM")], *back)
        self._start(gcmd, "Copying the settings %s the printer" % ("to" if to else "from"),
                    ["config-sync", "to-printer" if to else "from-printer"], back, "oc_commands.py")

    def _show_sync(self):
        if not self._json(self.link).get("address"):
            return self._show("Printer settings", [
                "Klipper runs on this SBC. Linked with the printer, its settings are kept the same on both, so the "
                "printer can go back to running Klipper itself.",
                "They link by themselves over the USB cable, once both are up to date and were restarted."], [])
        last = self._json(self.synced)
        auto = last.get("auto") is not False
        texts = ["A change here is copied to the printer within a few minutes, not during a print." if auto else
                 "Changes are not copied to the printer by themselves."]
        if last.get("none"):
            texts.append("The printer never ran Klipper itself, so there is nothing to keep up.")
        elif last.get("ask"):
            texts.append("Nothing was copied yet: the printer has settings of its own in %s. Choose which to keep."
                         % ", ".join(last["ask"][:4]))
        elif last.get("when"):
            texts.append("Last time: %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(last["when"])))
            if last.get("left"):
                texts.append("Not copied, they are about this machine: %s" % ", ".join(last["left"][:4]))
        self._show("Printer settings", texts,
                   ["Copy to the printer|OC_CONFIG_SYNC TO=PRINTER|primary",
                    "Get the printer's|OC_CONFIG_SYNC FROM=PRINTER|primary",
                    "Stop copying by itself|OC_CONFIG_SYNC AUTO=0" if auto else
                    "Copy by itself|OC_CONFIG_SYNC AUTO=1"])

    def _start(self, gcmd, doing, args, back=("Installed|OC_PLUGINS",), program="oc_plugin.py"):
        if self._busy_printing():
            raise gcmd.error("Not while printing: this can be done when the print is over")
        if self.job is not None:
            raise gcmd.error("Not yet: still busy with %s" % (self.doing[0].lower() + self.doing[1:]))
        try:
            os.unlink(self.result)
        except OSError:
            pass
        try:
            with open(self.log, "wb") as log:
                # not in its own folder: a folder there with the plugin's name would be installed instead
                self.job = subprocess.Popen(["sh", OC_PLUGIN, "--job"] + args, cwd=os.path.dirname(OC_PLUGIN),
                                            env=dict(os.environ, OC_PROGRAM=program,
                                                     **self._json(self.path).get("folders", {})),
                                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                            start_new_session=True)
        except OSError as e:
            raise gcmd.error("It didn't start: %s" % e)
        self.doing, self.said, self.back = doing, 0, back
        self._show(doing, ["This can take a few minutes. You can close this, it says when it's done."], [], *back)
        self.reactor.register_timer(self._look, self.reactor.NOW)

    def _look(self, eventtime):
        done = self.job.poll()                      # before the log: nothing comes after it
        try:
            with open(self.log, "rb") as f:
                f.seek(self.said)
                new = f.read()
        except OSError:
            new = b""
        if done is None:
            new = new[:new.rfind(b"\n") + 1]        # whole lines only
        self.said += len(new)
        text = new.decode("utf-8", "replace").strip("\n")
        if text:
            self.gcode.respond_info(text)
        if done is None:
            return eventtime + LOOK_EVERY
        self._finish(done)
        return self.reactor.NEVER

    def _finish(self, code):
        doing, self.job = self.doing, None
        try:
            with open(self.log, encoding="utf-8", errors="replace") as f:
                lines = [line.replace("|", "/").strip() for line in f if line.strip() and not line.startswith("  ")]
        except OSError:
            lines = []
        try:
            with open(self.result, encoding="utf-8") as f:
                restart = json.load(f)["restart"]
        except (OSError, ValueError, KeyError):
            restart = []
        self.waiting = [name for name in ("moonraker", "klipper") if name in restart or name in self.waiting]
        texts, buttons = lines[-MOST_LINES:], []
        if code:
            texts = texts or ["It stopped (%s)" % code]
        elif restart:
            names = [name.capitalize() for name in self.waiting]
            texts.append("To finish, %s %s to restart.%s" % (
                " and ".join(names), "have" if len(names) > 1 else "has",
                " The heaters turn off, and the printer has to home again." if "klipper" in self.waiting else ""))
            buttons.append("Restart now|OC_PLUGIN_RESTART|primary")
            self.told = (self.told or []) + ["plugins"]     # this is that dialog
        self._show(doing + (": it didn't work" if code else ": done"), texts, buttons, *self.back)


def load_config(config):
    return PluginMenu(config)
