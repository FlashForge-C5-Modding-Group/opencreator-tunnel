import json
import pathlib
import textwrap
import unittest

import jinja2

ROOT = pathlib.Path(__file__).resolve().parents[1]
MISC = ROOT / "pi" / "config" / "printer.misc.cfg"
CREATOR5 = ROOT / "pi" / "config" / "printer.creator5.cfg"
FLUIDD = ROOT / "pi" / "fluidd" / "macros.json"
ON_OFF = "On / Off"


def macro(name):
    section = MISC.read_text(encoding="utf-8").split("[gcode_macro %s]\n" % name, 1)[1].split("\n[", 1)[0]
    return textwrap.dedent(section.split("gcode:\n", 1)[1])


def render(name, printer):
    said = []

    def respond_info(message):
        said.append(message)
        return ""
    out = jinja2.Environment("{%", "%}", "{", "}").from_string(macro(name)).render(
        printer=printer, params={}, action_respond_info=respond_info)
    lines = [line.strip() for line in out.splitlines()
             if line.strip() and not line.strip().startswith("#")]
    return said, lines


def misc_printer(dock):
    printer = {"output_pin %s" % name: {"value": 0.} for name in (
        "flow_calibration", "purge", "purge_line", "bed_leveling", "bed_soak",
        "clog_detection", "lower_bed_on_end", "quiet_mode", "chamber_wait", "door_notify")}
    # dock=None models a Kalico without the switch (default on).
    if dock is not None:
        printer["output_pin dock_on_cancel"] = {"value": float(dock)}
    return printer


class DockOnCancelSwitchTest(unittest.TestCase):
    def test_default_is_on(self):
        text = CREATOR5.read_text(encoding="utf-8")
        self.assertIn("\ndock_on_cancel_default: True\n", text)

    def test_misc_status_shows_the_dock_on_cancel_switch(self):
        for dock, shown in ((True, "ON"), (False, "OFF"), (None, "ON")):
            with self.subTest(dock=dock):
                said, lines = render("C5_MISC", misc_printer(dock))
                self.assertEqual(len(said), 1)
                self.assertIn("lower bed at print end: OFF; dock tool on cancel: %s; "
                              "park carriage at print end: OFF" % shown, said[0])
                self.assertEqual(lines, ["C5_DOORS"])

    def test_on_and_off_set_the_switch_then_show_the_status(self):
        self.assertEqual(render("C5_MISC_DOCK_ON_CANCEL_ON", {})[1],
                         ["SET_PIN PIN=dock_on_cancel VALUE=1", "C5_MISC"])
        self.assertEqual(render("C5_MISC_DOCK_ON_CANCEL_OFF", {})[1],
                         ["SET_PIN PIN=dock_on_cancel VALUE=0", "C5_MISC"])

    def test_fluidd_lists_both_in_the_on_off_group(self):
        data = json.loads(FLUIDD.read_text(encoding="utf-8"))
        group = next(c["id"] for c in data["categories"] if c["name"] == ON_OFF)
        entries = {e["name"]: e for e in data["stored"]}
        for name in ("C5_MISC_DOCK_ON_CANCEL_ON", "C5_MISC_DOCK_ON_CANCEL_OFF"):
            with self.subTest(name=name):
                self.assertEqual(entries[name]["categoryId"], group)
                self.assertTrue(entries[name]["visible"])
                self.assertIn("[gcode_macro %s]" % name, MISC.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
