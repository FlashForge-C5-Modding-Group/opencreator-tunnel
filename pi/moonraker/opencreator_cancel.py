# Moonraker component: cancel during print start.
# On every cancel (Mainsail, KlipperScreen, API) Moonraker announces
# klippy_apis:cancel_requested; this sends OC_START_CANCEL_NOW (Klipper extra
# oc_cancel_now), which runs at once and makes print start stop.
# Config section: [opencreator_cancel]
from __future__ import annotations
import logging

INTERRUPT_MACRO = "OC_START_CANCEL_NOW"


class OpenCreatorCancel:
    def __init__(self, config) -> None:
        self.server = config.get_server()
        self.server.register_event_handler(
            "klippy_apis:cancel_requested", self._on_cancel_requested)
        logging.info("opencreator_cancel: handler registered")

    async def _on_cancel_requested(self) -> None:
        logging.info("opencreator_cancel: cancel event, sending %s",
                     INTERRUPT_MACRO)
        klippy_apis = self.server.lookup_component("klippy_apis")
        try:
            res = await klippy_apis.run_gcode(INTERRUPT_MACRO)
            logging.info("opencreator_cancel: result %s", res)
        except Exception:
            logging.exception("opencreator_cancel: %s failed", INTERRUPT_MACRO)


def load_component(config) -> OpenCreatorCancel:
    return OpenCreatorCancel(config)
