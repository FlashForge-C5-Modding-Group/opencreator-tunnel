# The bridge on the printer

Forwards the printer's four MCU UARTs to the SBC. The OpenCreator Installer's
**Tunneled** option puts it in `/usr/prog/c5-tunnel-socat`, OpenCreator starts
it, and `oc-tunneled` updates it.

Each of the four `/opt/bin/socat` processes forwards one gadget serial port
to one MCU UART. A small C observer reads socat's binary trace FIFOs. It
only checks Klipper framing during connection: if a valid host identify is
unanswered for 400 ms, the Python supervisor stops that socat process,
reopens the UART, performs the stock boot-stage wake handshake, and restarts
the relay. The supervisor never opens a UART while socat owns it. It also
performs an initial MCU probe/wake and remaps gadget interfaces after a USB
disconnect. Nothing periodically sends wake bytes during a print.

## Reaching the gadget: usb-serial or usbfs

On FlashForge kernel 2.0.7 (firmware 1.9.9) and older, the supervisor gives
the gadget's id (`1d6b:0104`) to a built-in `usb-serial-simple` driver
(`flashloader` and so on), and each gadget port appears as a `/dev/ttyUSB*`.

Kernel 2.0.8 (firmware 2.0.0) has no usb-serial drivers at all: the
usb-serial core, `usb-serial-simple`, `ch341` and `cdc_acm` were all left out
of FlashForge's build. There OpenCreator's `07-usb.sh` loads `usbserial.ko` and
`usb-serial-simple.ko` from `/usr/data/opencreator/startup/usb-modules` at
startup, the supervisor loads them if it didn't, and then it binds as above.
They come with opencreator-fs and are updated with it (see its
`config-docs/CREATOR5_USB_ETHERNET.md`).

If usb-serial still isn't usable (modules missing or rejected, or no driver
takes the gadget id), the supervisor logs
`falling back to usbfs instead of usb-serial: <reason>` and reaches the
gadget through usbfs instead (part of the USB core, so present on every
kernel):

- it finds the gadget in `/sys/bus/usb/devices` and opens its
  `/dev/bus/usb/BBB/DDD` node;
- for each interface with a bulk endpoint each way (all five gser ports,
  `1.0`–`1.4`), it detaches any kernel driver, claims the interface, and
  creates a pty;
- two threads per port move the data: bulk IN → pty, and pty → bulk OUT,
  with `USBDEVFS_BULK` through ctypes (the GIL is released while a transfer
  waits). An IN transfer is exactly one packet long, so it completes as soon
  as any packet arrives and a timeout never cancels one with data in it;
- the pty slave stands in for the `ttyUSB`: socat, the wake handshake and
  the beep server use it unchanged.

A USB disconnect (the SBC rebooting) closes the ptys; the link comes back,
with new ptys, when the gadget reappears. `C5_TUNNEL_USBFS=1` forces usbfs on
a kernel that does have the drivers, for testing.

## Validation before printing

1. Confirm four `socat started` lines in the log and all four MCUs `Ready`
   in Klipper.
2. While idle, issue `FIRMWARE_RESTART`. Verify the levelboard and other
   boards reconnect. Don't print if any fail.

An installed relay can be running while the Pi still reports MCU timeouts.
The gadget serial ports need local-carrier mode (`clocal`) and disabled
hardware flow control on both ends. Check the Pi's Klipper state after a
`FIRMWARE_RESTART`; four socat processes alone do not prove bidirectional
communication. The supervisor logs to the file even if its inherited console
stderr is unavailable.

Host-side tests (Linux, no printer required):

```sh
cd printer-socat
python3 -m unittest -v test_socat
```

The tests compile the C observer in a temporary directory. If socat is
available, they also relay between pseudo-terminals through the trace FIFOs.
The installer builds the observer for the printer's MIPS architecture.
