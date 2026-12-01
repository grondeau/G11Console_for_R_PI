# Genesis G11 Hardware & Protocol Engineering Notes

Technical discoveries and design decisions captured while building the Raspberry Pi controller for the Genesis G11 (`BOOT_VER 0.0.2`, `FIRM_VER 0.1.4`).

## 1. USB HID Transport (`/dev/hidrawX` vs. `hidapi-libusb`)
* **Issue Encountered:** Python's `hidapi` package defaults to the `libusb` backend on Raspberry Pi OS, which detaches the Linux kernel `usbhid` driver. Under `libusb`, `dev.write()` stalled after ~15–20 packets (`wrote -1B in 1000ms`), and the PIC18F4550 only accepted commands if caught within ~150 ms of power-on.
* **Solution:** Bypass `hidapi` and open `/dev/hidrawX` directly using `os.open(..., os.O_RDWR | os.O_NONBLOCK)` and `select.select()`. Keeping the kernel `usbhid` driver attached handles PIC18F4550 endpoint ping-pong buffering cleanly, works even when the G11 is already powered on before launching the GUI, and eliminates write timeouts.
* **Keep-Alive & Thread Safety:** All `os.write()` calls are serialized via `_usb_lock` with a `15 ms` settle delay. A 1-second background heartbeat sends `MONITOR ` (`val=0`) without triggering multi-packet EEPROM dumps (`READ_CFG`).
* **`udev` Requirements:** Both `SUBSYSTEM=="usb"` (to disable `power/control` autosuspend) and `KERNEL=="hidraw*"` with `TAG+="uaccess"` are required on Debian/Raspberry Pi OS for non-root read/write access.

## 2. G11 USB HID 64-Byte Command Map (`0xFFFE:0x1971`)
* Linux `/dev/hidrawX` expects a 65-byte write buffer where `byte 0` is Report ID `0x00`, followed by the 64-byte USB payload (`payload[0..63]` = `buf[1..64]`):
  * `buf[1:9]` (`payload[0..7]`): 8-byte ASCII command name (commands shorter than 8 chars are padded with `\x00` or spaces).
  * `buf[9:17]` (`payload[8..15]`): 8-digit ASCII 4× LO frequency in Hz (for `SET_FREQ`).
  * `buf[19]` (`payload[18]`): Si570 I2C address (`0xAA`).
  * `buf[21:27]` (`payload[20..25]`): Si570 hardware registers `7..12` (or `buf[21]` = single-byte parameter `val`).
* **Tuning Behavior:** Always send full `SET_FREQ` (with a `60 ms` pause after `B_FILTER` relay switching) for both band changes and incremental tuning; `SMOOTH` is ignored by `FIRM_VER 0.1.4` for small steps.
* **Key Commands Verified:**
  * `TX_ON   ` / `TX_OFF  `: Keys/unkeys PIN-diode T/R switch and TX bias.
  * `B_FILTER` (`val 0..7`): Selects 160m through 6m bandpass filter relays.
  * `RF_ON   ` / `RF_OFF  `: Toggles front-end RF preamplifier.
  * `ATT_ON  ` / `ATT_OFF `: Toggles input attenuator.
  * `SEC_RX2 ` (`val 0/1`): `0` = Main Ant, `1` = Secondary RX2 receive antenna jack.

## 3. Quadrature Audio & Sideband Polarity (StarTech USB Stereo)
* **Sample Rate:** `48000 Hz` across all streams (`blocksize=2048`, `latency="high"`, decoupled via `queue.Queue` ring buffers to prevent ALSA underruns).
* **Channel Mapping:** Left = `I`, Right = `Q`.
* **Sideband Polarity (Verified on Air & WWV):**
  * **RX Upper Sideband:** `I_delayed + Hilbert(Q)` (with per-block DC mean subtraction to remove the Zero-IF LO spike).
  * **TX Upper Sideband:** `(I_delayed, -Hilbert(Q))` (`q_usb = -q_sig`).
* **Calibration:** Si570 crystal frequency calibrated against 15.000 MHz WWV (`14.999 MHz` dial = `1000 Hz` audio tone) and stored in `g11_config.json`.
