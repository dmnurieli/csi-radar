# Firmware build notes

## Path chosen

Standalone SoftAP, one board, no home-network join.

The CSI receive/print path is taken from official Espressif
`espressif/esp-csi` → `examples/get-started/csi_recv_router` (same
`CSI_DATA` CSV the host radar already parses). Wi-Fi bring-up is
SoftAP, closer in spirit to `examples/get-started/csi_recv`, except
that example is the receive half of a two-board ESP-NOW pair.

On boot the S2 starts its own access point:

- SSID: `CSI-RADAR`
- Password: `csiradar1` (WPA2)
- Channel: 11, HT20
- IP: `192.168.4.1` (ESP-IDF SoftAP default)
- No STA interface, no join to any existing network, no internet

When a client associates and gets a DHCP lease, the firmware pings
that client ~100 times a second and prints `CSI_DATA` CSV lines over
USB serial from the replies (and any other frames the client sends).

## Honest limit: a single board cannot self-loop CSI

CSI is computed on a *received* packet whose radio path went through
the air. A single ESP32 cannot usefully sense the room by talking to
itself:

- An APSTA "self-ping" stays on-chip. The ESP32 also cannot connect
  its own STA interface to its own SoftAP.
- Official `csi_send` / `csi_recv` is the two-ESP32 path (ESP-NOW on
  a fixed channel). Those examples are in
  the upstream `esp-csi` examples under `examples/get-started/`.
- The previous `csi_recv_router` build joined a home router and
  pinged its gateway. That works, but it is exactly what we are
  leaving behind.

The one-board standalone path that actually works is: this SoftAP +
any second radio joined to `CSI-RADAR`. A phone is the easiest
partner because the Mac can stay on USB for the viewer and keep its
own Wi-Fi. A laptop works too, but joining `CSI-RADAR` will drop
that laptop off its usual network (the viewer itself talks over USB,
not Wi-Fi). A second ESP32 running the official `csi_send` firmware
is the "best RF" option later.

Some phones ignore ICMP ping; they still generate plenty of frames
when they join (DHCP, ARP, captive-portal checks), and those still
produce CSI. If the sweep is quiet, toggle airplane mode or open a
browser on the phone to stir up traffic.

## What we changed versus the upstream examples

Source lives in `firmware/src/` so the reference clone stays untouched.

1. Console is USB CDC (`CONFIG_ESP_CONSOLE_USB_CDC=y` plus
   `CONFIG_ESP_CONSOLE_USB_CDC_SUPPORT_ETS_PRINTF=y`). The Flipper Wi-Fi
   Dev Board has no UART-USB chip; stock Marauder on this board also
   uses native USB-CDC.
2. `ets_printf` was replaced with `printf` + `fflush(stdout)` so the
   CSI stream goes to the USB CDC console reliably.
3. No `protocol_examples_common`, no `WIFI <ssid> <password>` command,
   no compile-time SSID. The board is SoftAP-only.
4. Flash size is 4 MB / DIO / 80 MHz, matching this board.
5. The `esp_csi_gain_ctrl` component was omitted; that path is compiled
   out on ESP32-S2 in the upstream example anyway (`CONFIG_GAIN_CONTROL`
   is only enabled for S3/C3/C5/C6).
6. CSI is filtered to MACs of clients associated to this SoftAP, so
   neighboring networks are not used as the sensing signal.

Serial commands (optional): `STATUS`, `HELP`. A leftover `WIFI ...`
line is answered with a reminder to join `CSI-RADAR` instead.

## Toolchain

- ESP-IDF **v5.5.6** (install via Espressif's standard installer; put it on your `PATH`)
  (same major/minor as esp-csi CI's `build_idf_v5.5` job, which lists
  `esp32s2` as a supported target; also the version ESPectre documents).
- Python 3.12 for the IDF environment (Homebrew `python3.12`). The
  default `python3` on this Mac is 3.15, which is newer than IDF's
  usual support window.
- Built with `idf.py set-target esp32s2 build`.

## Serial format (ESP32-S2)

Header printed once, then one line per CSI packet:

```
type,id,mac,rssi,rate,sig_mode,mcs,bandwidth,smoothing,not_sounding,aggregation,stbc,fec_coding,sgi,noise_floor,ampdu_cnt,channel,secondary_channel,local_timestamp,ant,sig_len,rx_format,len,first_word,data
CSI_DATA,<seq>,<client-mac>,...,"[i0,q0,i1,q1,...]"
```

Each pair in `data` is (imaginary, real) for one subcarrier, as in the
upstream README. Baud rate is irrelevant on USB CDC; use any setting
(115200 is fine).
