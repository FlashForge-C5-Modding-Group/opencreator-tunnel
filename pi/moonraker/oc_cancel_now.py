# Klipper extra: OC_START_CANCEL_NOW
# A lock-free command, so it runs at once even while print start is running.
# It sets the flag read by _OC_START_CHECK and interrupts any heater wait.
# Config section: [oc_cancel_now]


class OcCancelNow:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.gcode = self.printer.lookup_object('gcode')
        self.gcode.register_command(
            'OC_START_CANCEL_NOW', self.cmd, when_not_ready=False,
            lockfree=True, desc='Stop print start now')

    def cmd(self, gcmd):
        m = self.printer.lookup_object('gcode_macro _OC_START_CHECK', None)
        if m is not None:
            v = dict(m.variables)
            v['cancel'] = 1
            m.variables = v
        self.gcode.interrupt()


def load_config(config):
    return OcCancelNow(config)
