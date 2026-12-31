import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "linux" and os.getuid(), "needs Linux and a normal user")
class PluginSetupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.config = self.home / "printer_data" / "config"
        for folder in (self.config, self.home / "klipper/klippy/plugins", self.home / "klipper/klippy/extras",
                       self.home / "moonraker/moonraker/components", self.tmp / "fake"):
            folder.mkdir(parents=True)
        (self.config / "printer.cfg").write_text("[include printer.base.cfg]\n")
        (self.config / "moonraker.conf").write_text("[server]\n")
        self.fake("systemctl", 'echo "$*" >> "%s"' % (self.tmp / "systemctl.log"))
        self.fake("sudo", '[ "$1" != -n ] || shift\nexec "$@"')
        self.command = self.tmp / "bin" / "oc-plugin"
        self.units = self.tmp / "units"
        self.env = dict(os.environ, HOME=str(self.home), OC_BIN_DIR=str(self.command.parent),
                        OC_UNIT_DIR=str(self.units), OC_GADGET=str(self.tmp / "gadget.sh"), PATH="%s:%s" % (self.tmp / "fake", os.environ["PATH"]))
        for name in ("OC_CONFIG_DIR", "OC_KLIPPER_DIR", "OC_MOONRAKER_DIR", "OC_PLUGINS_DIR", "OC_DATA"):
            self.env.pop(name, None)

    def fake(self, name, body):
        path = self.tmp / "fake" / name
        path.write_text("#!/bin/sh\n%s\n" % body)
        path.chmod(0o755)

    def setup(self, *args, **env):
        r = subprocess.run(["sh", str(REPO / "pi/plugin-manager/install.sh"), *args], env=dict(self.env, **env),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        return r.returncode, r.stdout

    def test_sets_up_once_and_the_command_works(self):
        code, out = self.setup()
        self.assertEqual(code, 0, out)
        for service in ("klipper", "moonraker"):
            unit = (self.units / (service + ".service.d") / "oc-plugins.conf").read_text()
            self.assertIn("ExecStartPre=-%s sync --only %s\n" % (self.command, service), unit)
        self.assertIn("[include plugins/*.cfg]", (self.config / "printer.cfg").read_text())
        self.assertIn("[gcode_macro OC_PLUGINS]", (self.config / "plugins/_oc-plugins.cfg").read_text())
        listed = subprocess.run([str(self.command), "list"], env=self.env, stdout=subprocess.PIPE,
                                universal_newlines=True)
        self.assertIn(str(self.home / "opencreator-plugins"), listed.stdout)
        for name in ("oc-config-sync", "oc-switchscreen", "oc-switchhost printer"):
            r = subprocess.run([str(self.command.parent / name.split()[0])] + name.split()[1:], env=self.env, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertIn("not linked with the printer yet", r.stderr)
        component = self.home / "moonraker/moonraker/components/opencreator_history.py"
        self.assertEqual(component.resolve(), (REPO / "pi/moonraker/opencreator_history.py").resolve())
        log = (self.tmp / "systemctl.log").read_text()
        self.assertIn("enable oc-plugins.service", log)
        self.assertNotIn("restart", log)               # a print may be running
        self.assertEqual(self.setup(), (0, ""))
        self.assertEqual((self.config / "moonraker.conf").read_text().count("[opencreator_history]"), 1)

    def test_auto_without_passwordless_sudo_changes_nothing(self):
        self.fake("sudo", "exit 1")
        code, out = self.setup("--auto")
        self.assertEqual(code, 0)
        self.assertIn("Run once: sh ", out)
        self.assertFalse(self.command.exists())
        self.assertNotIn("plugins", (self.config / "printer.cfg").read_text())

    def test_the_gadget_script_is_updated_and_keeps_its_usb_controller(self):
        gadget, udc = self.tmp / "gadget.sh", self.tmp / "udc"
        gadget.write_text("UDCS=6a00000.xhci2-controller\n")
        self.assertEqual(self.setup(OC_UDC_FILE=str(udc))[0], 0)
        self.assertEqual(udc.read_text(), "6a00000.xhci2-controller\n")
        self.assertEqual(gadget.read_text(), (REPO / "pi/c5-tunnel-gadget.sh").read_text())
        udc.write_text("mine\n")
        self.assertEqual(self.setup(OC_UDC_FILE=str(udc)), (0, ""))
        self.assertEqual(udc.read_text(), "mine\n")

    def test_other_folders_are_remembered(self):
        other = self.home / "other"
        self.config.rename(other)
        self.assertEqual(self.setup(OC_CONFIG_DIR=str(other))[0], 0)
        self.assertEqual(self.setup("--auto"), (0, ""))

    def test_never_replaces_someone_elses_command(self):
        self.command.parent.mkdir()
        self.command.write_text("mine\n")
        self.assertEqual(self.setup()[0], 1)
        self.assertEqual(self.command.read_text(), "mine\n")


if __name__ == "__main__":
    unittest.main()
