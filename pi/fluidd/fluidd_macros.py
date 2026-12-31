#!/usr/bin/env python3
# Sorts OpenCreator's macros into categories in Fluidd and Mainsail (macros.json), on the printer
# and on an SBC. A new Fluidd or Mainsail gets the whole layout. After that only macros an update
# adds: those the user already has an entry for stay where they put them. Macros OpenCreator
# removed are hidden: a config the update couldn't merge may still define them.
#
# Mainsail shows either every macro in one list or, once it has groups, only what is in a group.
# So there the other macros get a group too, and a list in Moonraker's database says which were
# sorted before: one the user took out of its group stays out.
# Usage: fluidd_macros.py <Moonraker database item URL> <macros.json>
import json
import sys
import time
import urllib.error
import urllib.request
import uuid

RETIRED = ("VFA_COMPENSATION", "VFA_COMPENSATION_GRAPH", "VFA_MOTORS_MENU")


def merge(seed, current):
    """current (Fluidd's "macros" value) with every macro seed puts in a
    category and current has no entry for, added under the category of the
    same name (created if missing). Returns (value, changed)."""
    cats = current.setdefault("categories", [])
    stored = current.setdefault("stored", [])
    expanded = current.setdefault("expanded", [])
    seed_cats = {c.get("id"): c.get("name") for c in seed.get("categories", [])}
    have = {m.get("name", "").upper() for m in stored}
    changed = False
    for macro in seed.get("stored", []):
        name = macro.get("name", "")
        cat_name = seed_cats.get(macro.get("categoryId"))
        if not name or not cat_name or name.upper() in have:
            continue
        cat = next((c for c in cats if c.get("name") == cat_name), None)
        if cat is None:
            cat = {"id": str(uuid.uuid4()), "name": cat_name}
            cats.append(cat)
            expanded.append(len(cats))
        stored.append(dict(macro, categoryId=cat["id"]))
        have.add(name.upper())
        changed = True
    # Hidden where they used to be, under Calibrations
    home = next((c["id"] for c in cats if c.get("name") == "Calibrations"), None)
    for name in RETIRED:
        entry = next((m for m in stored if m.get("name", "").upper() == name), None)
        if entry is None and home is not None:
            stored.append({"alias": "", "visible": False, "disabledWhilePrinting": True,
                           "color": "", "categoryId": home, "name": name})
            changed = True
        elif entry is not None and entry.get("visible", True):
            entry["visible"] = False
            changed = True
    return current, changed


GROUP = {"color": "primary", "colorCustom": "#fff", "showInStandby": True, "showInPause": True,
         "showInPrinting": True}
OTHER = "Other"


def sort_mainsail(seed, current, sorted_before, loaded):
    """The same for Mainsail's "macros" value, with the macros Klipper has loaded.
    Returns (value, every macro sorted so far, changed)."""
    current = current or {}
    if sorted_before is None:
        if any(current.get(key) for key in ("mode", "macrogroups", "hiddenMacros")):
            return current, None, False     # the user has a layout
        current["mode"] = "expert"
    elif current.get("mode") != "expert":
        return current, sorted_before, False
    groups = current.setdefault("macrogroups", {})
    names = {c.get("id"): c.get("name") for c in seed.get("categories", [])}
    known = {m["name"].upper(): m for m in seed.get("stored", [])}
    placed = {m.get("name", "").upper() for g in groups.values() for m in g.get("macros") or []}
    done = set(sorted_before or ())
    new = sorted((n for n in loaded if not n.startswith("_") and n.upper() not in done | placed), key=str.upper)
    order = {name: i for i, name in enumerate(known)}
    new.sort(key=lambda n: order.get(n.upper(), len(order)))
    for name in new:
        entry = known.get(name.upper(), {})
        done.add(name.upper())
        if entry and not entry.get("visible", True) or name.upper() in RETIRED:
            continue
        title = names.get(entry.get("categoryId"), OTHER)
        group = next((g for g in groups.values() if g.get("name") == title), None)
        if group is None:
            group = groups[str(uuid.uuid4())] = dict(GROUP, name=title, macros=[])
        macros = group.setdefault("macros", [])
        macros.append({"pos": 1 + max([m.get("pos", 0) for m in macros] or [0]), "name": name, "color": "group",
                       "showInStandby": True, "showInPause": True,
                       "showInPrinting": not entry.get("disabledWhilePrinting", False)})
    return current, sorted(done), bool(new) or sorted_before is None


def get(api, namespace, key):
    """A value of Moonraker's database, None when it isn't there. Any other trouble is raised."""
    try:
        with urllib.request.urlopen("%s?namespace=%s&key=%s" % (api, namespace, key), timeout=10) as r:
            return json.load(r)["result"]["value"]
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        return None


def put(api, namespace, key, value):
    body = json.dumps({"namespace": namespace, "key": key, "value": value}).encode()
    req = urllib.request.Request(api, body, {"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


def loaded_macros(api, wait):
    """The macros Klipper has, once it has started; None when it doesn't."""
    end = time.monotonic() + wait
    while True:
        try:
            with urllib.request.urlopen(api.split("/server/")[0] + "/printer/objects/list", timeout=10) as r:
                objects = json.load(r)["result"]["objects"]
            # Moonraker has them in capitals only when the config does
            return [name.split(" ", 1)[1] for name in objects if name.startswith("gcode_macro ")]
        except Exception:
            if time.monotonic() > end:
                return None
            time.sleep(3)


def main(api, seed_path, wait=120):
    with open(seed_path, encoding="utf-8") as f:
        seed = json.load(f)
    try:
        current = get(api, "fluidd", "macros")
        value, changed = merge(seed, current) if current is not None else (seed, True)
        if changed:
            put(api, "fluidd", "macros", value)
        loaded = loaded_macros(api, wait)
        if loaded:
            value, done, changed = sort_mainsail(seed, get(api, "mainsail", "macros"),
                                                 get(api, "opencreator", "mainsail_macros"), loaded)
            if changed:
                put(api, "mainsail", "macros", value)
                put(api, "opencreator", "mainsail_macros", done)
    except (OSError, ValueError, KeyError) as e:
        print("macros not sorted: %s" % e, file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
