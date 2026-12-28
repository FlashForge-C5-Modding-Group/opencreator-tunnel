# The OC_PLUGINS and OC_PLUGIN_MARKET dialogs. A Klipper module that oc-plugin sync
# links and configures; see write_menu in oc_plugin.py.
#
# What they list is read from a file each time a dialog opens: as macro variables it
# went into printer.log with the rest of the config, at every start.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import json

CLOSE = "Close|_OC_PLUGINS_CLOSE"


class PluginMenu:
    def __init__(self, config):
        self.path = config.get("path")
        self.gcode = config.get_printer().lookup_object("gcode")
        for name, handler in (("_OC_PLUGIN_LIST", self.cmd_list),
                              ("OC_PLUGIN_INFO", self.cmd_info),
                              ("_OC_PLUGIN_MARKET_LIST", self.cmd_market),
                              ("OC_PLUGIN_MARKET_INFO", self.cmd_market_info),
                              ("_OC_PLUGINS_CLOSE", self.cmd_close)):
            self.gcode.register_command(name, handler)

    def _read(self, key):
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)[key]
        except (OSError, ValueError, KeyError) as e:
            raise self.gcode.error("The plugin list couldn't be read (%s). Run oc-plugin sync over SSH." % e)

    def _show(self, title, texts, buttons, footer):
        lines = ["end", "begin " + title]
        lines += ["text " + text for text in texts]
        lines += ["button " + button for button in buttons]
        lines += ["footer_button " + button for button in (footer, CLOSE)]
        for line in lines + ["show"]:
            self.gcode.respond_raw("// action:prompt_" + line)

    def _show_one(self, gcmd, key, unknown, back):
        wanted = gcmd.get("ID", "").lower()
        for plugin in self._read(key):
            if plugin["id"] == wanted:
                self._show(plugin["title"], plugin["lines"], [], "Back|" + back)
                return
        raise gcmd.error(unknown % wanted)

    def cmd_list(self, gcmd):
        plugins = self._read("plugins")
        self._show("Plugins (%d)" % len(plugins),
                   ["Tap a plugin for its details." if plugins else
                    "No plugins are installed. Install one over SSH with: oc-plugin install <git URL>"],
                   ["%(label)s|OC_PLUGIN_INFO ID=%(id)s|%(color)s" % plugin for plugin in plugins],
                   "Marketplace|OC_PLUGIN_MARKET")

    def cmd_info(self, gcmd):
        self._show_one(gcmd, "plugins", "No plugin with ID %s", "OC_PLUGINS")

    def cmd_market(self, gcmd):
        market = self._read("market")
        self._show("Plugin marketplace (%d)" % len(market),
                   ["Blue: official. Yellow: unofficial. Grey: installed. Red: doesn't run on this printer."
                    if market else
                    "The plugin catalog couldn't be read. Run oc-plugin search over SSH to fetch it."],
                   ["%(label)s|OC_PLUGIN_MARKET_INFO ID=%(id)s|%(color)s" % plugin for plugin in market],
                   "Installed|OC_PLUGINS")

    def cmd_market_info(self, gcmd):
        self._show_one(gcmd, "market", "No plugin with ID %s in the catalog", "OC_PLUGIN_MARKET")

    def cmd_close(self, gcmd):
        self.gcode.respond_raw("// action:prompt_end")


def load_config(config):
    return PluginMenu(config)
