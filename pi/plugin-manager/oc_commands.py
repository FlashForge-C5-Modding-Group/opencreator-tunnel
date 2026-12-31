# The commands beside oc-plugin that use the link between a tunneled printer and its SBC:
#   oc-config-sync                       on the SBC: the settings of both (oc_config.py)
#   oc-switchscreen happy|helix|grumpy   on the SBC: the printer's touchscreen. The printer's own
#                                        oc-switchscreen is startup/commands/oc-switchscreen
#   oc-switchhost printer|sbc            on both: which of the two runs Klipper (oc_pair.py)
# and what the OC_CONFIG_SYNC, switchscreen and switchhost dialogs run (--job). Started by the oc-plugin
# script, which finds a Python, with OC_PROGRAM=oc_commands.py.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import oc_config  # noqa: E402
import oc_link  # noqa: E402
import oc_pair  # noqa: E402
import oc_plugin as oc  # noqa: E402


def linked(p):
    link = oc_link.load(p)
    if not link or not link.get("address"):
        raise oc.PluginError("not linked with the printer yet. They link by themselves over the USB cable; "
                             "oc-plugin link says more")
    return link


def switchscreen(p, a):
    if p.host == "printer":
        code, output = oc_link.switch_screen(a.screen)
    else:
        got = oc_link.call_json(linked(p), p.host, "POST", "/link/screen", {"screen": a.screen},
                                timeout=oc_link.RUN_TIMEOUT + 60)
        code, output = got["code"], got["output"]
    sys.stdout.write(output)
    return code


def _files(names):
    return ", ".join(names[:6]) + (" and %d more" % (len(names) - 6) if len(names) > 6 else "")


def _show(p):
    last = oc_config.read_status(p)
    linked(p)
    print("Changes on this SBC are %scopied to the printer by themselves" % ("" if last.get("auto") is not False else "not "))
    if not oc.tunnel_seen(p):
        print("Nothing is copied before the tunnel to the printer has worked once")
    elif last.get("ask"):
        print("Nothing was copied yet: the printer has settings of its own in %s.\n"
              "to-printer replaces them, from-printer brings them here" % _files(last["ask"]))
    elif last.get("none"):
        print("The printer never ran Klipper itself, so it has no settings to keep up")
    elif last.get("when"):
        print("Last time: %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(last["when"])))
    return 0


def config_sync(p, a):
    if p.host != "sbc":
        raise oc.PluginError("run it on the SBC: that is where Klipper runs")
    if a.what == "show":
        return _show(p)
    if a.what == "auto":
        oc_config.write_status(p, auto=a.state == "on")
        print("Settings are %s copied to the printer by themselves" % ("now" if a.state == "on" else "no longer"))
        return 0
    link = linked(p)
    if not oc.tunnel_seen(p):
        raise oc.PluginError("the tunnel to the printer has never worked here, so there is nothing to copy yet; "
                             "it is there once Klipper is ready")
    try:
        if a.what == "from-printer":
            given = oc_link.call_json(link, p.host, "GET", "/link/config", timeout=60)
            got, where = oc_config.apply(p, given, True), "this SBC"
        else:
            got, where = oc_config.remember(p, oc_link.call_json(
                link, p.host, "POST", "/link/config", {"given": oc_config.gather(p), "sure": True}, timeout=60)), "the printer"
    except oc_link.LinkError as e:
        raise oc.PluginError("the printer's OpenCreator is too old for this; update it" if str(e) == "not found" else str(e))
    if got.get("none"):
        print("The printer never ran Klipper itself, so it has no settings to keep up")
        return 0
    if got["changed"]:
        print("Changed on %s: %s" % (where, _files(got["changed"])))
        print("The files as they were are in the config folder, under .oc-config-sync")
    else:
        print("The settings on %s are the same already" % where)
    if got["left"]:
        print("Left alone, they are about the machine they are on: %s" % _files(got["left"]))
    if got["changed"] and a.what == "from-printer":
        oc.restart(p, {"klipper"})
    return 0


def _why(p):
    if oc.print_state(p) in ("printing", "paused"):
        raise oc.PluginError("a print is running; Klipper can move when it's over")


def _to_printer_from_sbc(p):
    link = linked(p)

    def ask(method, target, body=None):
        return oc_link.call_json(link, p.host, method, target, body, timeout=60)
    try:
        why = ask("GET", "/link/move")["why"]
    except oc_link.LinkError as e:
        raise oc.PluginError("the printer's OpenCreator is too old for this; update it" if str(e) == "not found" else str(e))
    if why:
        raise oc.PluginError(why)
    if oc.tunnel_seen(p):
        got = oc_config.remember(p, ask("POST", "/link/config", {"given": oc_config.gather(p), "sure": True}))
        print("The printer has this SBC's settings%s" % (": " + _files(got["changed"]) if got.get("changed") else ""))
    oc_pair.away(p, True)                       # before the printer lets go of its boards
    try:
        ask("POST", "/link/move")
    except oc_link.LinkError:
        oc_pair.away(p, False)
        raise
    print("The printer restarts now and runs Klipper itself from then on. In about two minutes its web page is at\n"
          "http://%s/  Move back from there, with switchhost host=sbc" % link["address"])
    sys.stdout.flush()
    time.sleep(2)                               # for the dialog: a job of Klipper's ends with it
    oc_pair.service(p, oc, "stop")


def _to_sbc_from_printer(p):
    link = oc_link.load(p)
    if not link or not link.get("address"):
        raise oc.PluginError("this printer was never linked with an SBC. Install OpenCreator once with \"Tunneled\"")
    why = oc_pair.why_not_sbc(lambda: oc_link.call_json(link, p.host, "GET", "/link/status"))
    if why:
        raise oc.PluginError(why)
    print("The printer restarts now. The SBC takes over its settings and then runs Klipper. In a few minutes the web\n"
          "page is at http://%s/  Move back from there, with switchhost host=printer" % link["address"])
    sys.stdout.flush()
    time.sleep(2)
    oc_pair.move(p, "sbc", link["address"])


def _to_printer_from_printer(p):
    """Tunneled, over SSH: also the way out when the SBC is dead."""
    why = oc_pair.why_not_printer()
    if why:
        raise oc.PluginError(why)
    link = oc_link.load(p)
    try:
        there = link and oc_link.call_json(link, p.host, "GET", "/link/status")
    except oc_link.LinkError as e:
        there = None
        print("Going on without the SBC: %s" % e)
    if there:
        oc_link.call_json(link, p.host, "POST", "/link/away")
    print("The printer restarts now and runs Klipper itself from then on, with the settings it has")
    sys.stdout.flush()
    oc_pair.move(p, "printer")


def switchhost(p, a):
    on_sbc = p.tunneled if p.host == "printer" else not oc_pair.klipper_away(p)
    if a.host == "status":
        print("Klipper runs on the %s" % ("SBC" if on_sbc else "printer"))
        return 0
    if (a.host == "sbc") == on_sbc:
        print("Klipper is on the %s already" % ("SBC" if on_sbc else "printer"))
        return 0
    _why(p)
    if a.host == "printer":
        (_to_printer_from_sbc if p.host == "sbc" else _to_printer_from_printer)(p)
    elif p.host == "sbc":
        raise oc.PluginError("the printer runs Klipper now, so it has to let go: run switchhost host=sbc in its web page")
    else:
        _to_sbc_from_printer(p)
    return 0


def main(argv=None):
    os.environ.pop("OC_PROGRAM", None)          # not for the oc-plugin that something here may start
    argv = list(sys.argv[1:] if argv is None else argv)
    job = argv[:1] == ["--job"]
    argv = argv[job:]
    name = argv.pop(0) if argv else ""
    ap = argparse.ArgumentParser(prog="oc-" + name)
    if name == "switchscreen":
        ap.description = "Switch the printer's touchscreen, or show which one is on."
        ap.add_argument("screen", nargs="?", choices=oc_link.SCREENS + ("status",), default="status")
        run = switchscreen
    elif name == "switchhost":
        ap.description = "Move Klipper to the printer or to the SBC, or show where it runs."
        ap.add_argument("host", nargs="?", choices=("printer", "sbc", "status"), default="status")
        run = switchhost
    elif name == "config-sync":
        ap.description = "Keep the printer's own Klipper settings the same as this SBC's."
        sub = ap.add_subparsers(dest="what")
        sub.add_parser("show", help="when they were last copied (default)")
        sub.add_parser("to-printer", help="copy this SBC's settings to the printer now")
        sub.add_parser("from-printer", help="take over the printer's settings")
        sub.add_parser("auto", help="copy changes to the printer by themselves").add_argument("state", choices=("on", "off"))
        ap.set_defaults(what="show")
        run = config_sync
    else:
        print("usage: oc-config-sync | oc-switchscreen | oc-switchhost", file=sys.stderr)
        return 2
    a = ap.parse_args(argv)
    a.what = getattr(a, "what", None) or "show"
    p = oc.Paths()
    try:
        lock = oc.start_job(p) if job else None
        code = run(p, a)
        if lock:
            oc.end_job(p)
        return code
    except (oc.PluginError, oc_link.LinkError) as e:
        print("error: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
