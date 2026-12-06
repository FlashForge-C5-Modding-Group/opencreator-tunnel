oc-cancel-now: makes Cancel stop a print during print start (heating, homing, mesh).

SoC mode (SSH as root on the printer):
  unzip -o oc-cancel-now.zip -d /usr/data/opencreator/moonraker && sh /usr/data/opencreator/moonraker/oc_cancel_now_install.sh
  then restart Klipper and Moonraker (or reboot).

Tunneled mode (SSH on the SBC, as your normal user, NOT root):
  unzip -o oc-cancel-now.zip -d ~/opencreator-tunnel/pi/moonraker && sh ~/opencreator-tunnel/pi/moonraker/oc_cancel_now_install.sh
  then: sudo systemctl restart moonraker klipper

The script detects the mode by itself. Files stay in the unzip folder:
  oc_cancel_now.py      Klipper extra  -> link in klippy/extras
  opencreator_cancel.py Moonraker component -> link in moonraker/components
Sections added only if missing: [oc_cancel_now] (printer.base.cfg, else
printer.my.macro.cfg) and [opencreator_cancel] (moonraker.conf).
Needs the stock _OC_START_CHECK macro (OpenCreator), which stops print start.
