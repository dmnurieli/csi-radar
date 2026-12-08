# csi-radar

A Wi-Fi **body radar** for the Flipper Zero Wi-Fi Dev Board (ESP32-S2). The
board starts its own private SoftAP (`CSI-RADAR`), never joins your home
network, and streams Channel State Information (CSI) over USB. A host app
turns that stream into a classic 2D top-down radar: green sweep, red dots.
The dots are **motion / bodies**, not routers or phones.

> **Scope notice.** Lab use on hardware you own. Nothing is flashed unless
> you run the flash script yourself. This firmware does not transmit attack
> traffic; it runs a SoftAP and prints CSI over USB.

## What this can and cannot do

One ESP32-S2 is one zone. CSI tells you that something in that zone moved,
and roughly how much, because a body bends the Wi-Fi multipath even if they
are not carrying a phone. It does **not** give clean X/Y positions of
multiple people, and it is not a through-wall breathing camera.

CSI needs a packet that actually flew through the air from another radio. A
single board cannot usefully sense the room by talking to itself. The
standalone one-board path is: this SoftAP + a second radio joined to
`CSI-RADAR`. A **phone is the easiest partner** — it leaves your computer on
USB for the viewer. A laptop works too, but joining `CSI-RADAR` will drop
that laptop off its usual network.

## Layout

```
csi-radar/
  firmware/           CSI firmware project (ESP-IDF) + build script
  flash-csi.sh        write CSI firmware to the S2 (you run this)
  flash-back-marauder.sh   notes on restoring a USB-CDC Marauder build
  host/radar.py       the 2D radar GUI
  host/run.sh         create a venv if needed and launch the GUI
```

## 1. Build the firmware

Requires ESP-IDF (tested with v5.5.x) targeting `esp32s2`:

```bash
cd firmware
./build.sh
```

## 2. Flash

Plug the board in with a USB-C **data** cable. Put it in download mode:
**hold BOOT, tap RESET, release BOOT**. Then:

```bash
./flash-csi.sh            # or: ./flash-csi.sh /dev/cu.usbmodemXXXX
```

`esptool` must be on your `PATH` (or in a local `.venv`).

After reboot the board starts SoftAP **CSI-RADAR** (WPA2 password
`csiradar1` — change it in the firmware source before flashing if you want).
It never joins your home network.

## 3. Run the host radar

Join `CSI-RADAR` from a phone, then on the computer that holds the USB cable:

```bash
cd host
./run.sh
```

## Restore Marauder

To put a USB-CDC Marauder build back on the board, use the flash scripts from
[marauder-build-notes](https://github.com/dmnurieli/marauder-build-notes)
(or your own Marauder binary). `flash-back-marauder.sh` is a thin wrapper you
can point at that flasher.

## Credits

CSI receive/print path adapted from Espressif's
[`esp-csi`](https://github.com/espressif/esp-csi) examples (`csi_recv_router`
CSV format). SoftAP bring-up is local to this project.

## License

Apache-2.0. See `LICENSE`.
