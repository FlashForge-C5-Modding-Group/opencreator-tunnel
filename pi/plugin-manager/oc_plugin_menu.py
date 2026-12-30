# The OC_PLUGINS and OC_PLUGIN_MARKET dialogs, and installing, updating and removing
# plugins from them and from the OC_PLUGIN_* macros. A Klipper module that oc-plugin sync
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

CLOSE = "Close|_OC_PLUGINS_CLOSE"
OC_PLUGIN = os.path.join(os.path.dirname(os.path.realpath(__file__)), "oc-plugin")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")
LOOK_EVERY = 0.5
MOST_LINES = 8


class PluginMenu:
    def __init__(self, config):
        self.path = config.get("path")
        folder = os.path.dirname(self.path)
        self.log = os.path.join(folder, ".job.log")
        self.result = os.path.join(folder, ".job.json")
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        self.job = None             # the running process
        self.doing = ""
        self.said = 0               # how much of its log has been shown
        self.waiting = []           # services that have to restart before a change works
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

    def _start(self, gcmd, doing, args):
        stats = self.printer.lookup_object("print_stats", None)
        if stats is not None and stats.get_status(self.reactor.monotonic())["state"] in ("printing", "paused"):
            raise gcmd.error("Not while printing: plugins can be changed when the print is done")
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
                                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                            start_new_session=True)
        except OSError as e:
            raise gcmd.error("oc-plugin didn't start: %s" % e)
        self.doing, self.said = doing, 0
        self._show(doing, ["This can take a few minutes. You can close this, it says when it's done."], [],
                   "Installed|OC_PLUGINS")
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
            texts = texts or ["oc-plugin stopped (%s)" % code]
        elif restart:
            names = [name.capitalize() for name in self.waiting]
            texts.append("To finish, %s %s to restart.%s" % (
                " and ".join(names), "have" if len(names) > 1 else "has",
                " The heaters turn off, and the printer has to home again." if "klipper" in self.waiting else ""))
            buttons.append("Restart now|OC_PLUGIN_RESTART|primary")
        self._show(doing + (": it didn't work" if code else ": done"), texts, buttons, "Installed|OC_PLUGINS")


def load_config(config):
    return PluginMenu(config)
