# The print hours and filament from before OpenCreator. FlashForge's firmware
# counts them in total.json: printTotalTime in minutes, printTotalFilament in
# mm. They are added to Moonraker's totals, which Fluidd, Mainsail and the
# touchscreen show, once. What was taken over is remembered in Moonraker's
# database, so after some time back on FlashForge's firmware only what it
# printed since is added, and totals somebody resets stay reset.
#
# On an SBC the file is on the printer, which tells it over the link (oc_link.py).
#
# This file is free software; you can redistribute it and/or modify it under
# the terms of the GNU GPLv3 license.
from __future__ import annotations
import json
import logging
import os
import urllib.request

from .history import HIST_TABLE, TOTALS_TABLE, _create_totals_list

from typing import TYPE_CHECKING, Optional, Tuple
if TYPE_CHECKING:
    from ..confighelper import ConfigHelper

TOTAL_FILE = "/usr/data/firmwareRes/config/total.json"
PEER_URL = "http://127.0.0.1:7135/peer/status"
AGAIN = 600.        # the SBC and the printer may not be linked yet
# Entries that people added by hand for these hours
BY_HAND = "FlashForge stock firmware%"


def stock_totals() -> Optional[Tuple[int, int]]:
    """(minutes, mm of filament), or None while they can't be told."""
    if os.path.isfile(TOTAL_FILE):
        with open(TOTAL_FILE, encoding="utf-8") as f:
            # a comment follows the object
            totals = json.JSONDecoder().raw_decode(f.read().lstrip())[0]
        found = totals["printTotalTime"], totals["printTotalFilament"]
    else:
        with urllib.request.urlopen(PEER_URL, timeout=30) as r:
            found = json.load(r)["stock_totals"]
    minutes, filament = (max(0, int(n)) for n in found)
    return minutes, filament


class OpenCreatorHistory:
    def __init__(self, config: ConfigHelper) -> None:
        self.server = config.get_server()
        self.told = False

    async def component_init(self) -> None:
        self.server.get_event_loop().delay_callback(5., self.take_over)

    async def take_over(self) -> None:
        history = self.server.lookup_component("history", None)
        if history is None:
            return
        loop = self.server.get_event_loop()
        if not self.server.is_running():        # the history may not have loaded its totals yet
            loop.delay_callback(5., self.take_over)
            return
        try:
            minutes, filament = await loop.run_in_thread(stock_totals)
        except Exception as e:
            if not self.told:
                self.told = True
                logging.info(f"opencreator_history: no totals of FlashForge's firmware yet: {e}")
            loop.delay_callback(AGAIN, self.take_over)
            return
        database = self.server.lookup_component("database")
        now = {"minutes": minutes, "filament": filament}
        last = await database.get_item("opencreator", "stock_totals", None)
        if last == now:
            return
        if last is None:
            cursor = await history.history_table.execute(
                f"SELECT COUNT(*) FROM {HIST_TABLE} WHERE filename LIKE ?", (BY_HAND,))
            by_hand = (await cursor.fetchone())[0]
            last = now if by_hand else {"minutes": 0, "filament": 0}
        # less than last time: it was reset, and all of it is new
        more = [now[key] - (last[key] if now[key] >= last[key] else 0) for key in ("minutes", "filament")]
        # First: after a power cut in between, hours are missing instead of there twice
        await database.insert_item("opencreator", "stock_totals", now)
        if not any(more):
            return
        for field, value in (("total_time", more[0] * 60.), ("total_print_time", more[0] * 60.),
                             ("total_filament_used", float(more[1]))):
            history.job_totals[field] += value
        rows = _create_totals_list(history.job_totals, history.aux_totals)
        async with history.totals_table as tx:
            await tx.executemany(f"REPLACE INTO {TOTALS_TABLE} VALUES(?, ?, ?, ?, ?)", rows)
        logging.info(f"opencreator_history: added {more[0] / 60:.1f} print hours and {more[1] / 1000:.1f} m of"
                     " filament from FlashForge's firmware")


def load_component(config: ConfigHelper) -> OpenCreatorHistory:
    return OpenCreatorHistory(config)
