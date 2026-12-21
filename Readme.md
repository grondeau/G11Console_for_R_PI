# Genesis G11 SDR Controller for Raspberry Pi

A native Linux/Raspberry Pi Python controller and DSP audio bridge for the **Genesis G11 Multiband HF/6m SDR Transceiver** (`VID: 0xFFFE`, `PID: 0x1971`). Designed to run headless-friendly or on the Raspberry Pi desktop alongside **WSJT-X** and **Fldigi** without requiring Windows GSDR.

## Features

* **Direct Kernel HID Hardware Control (`g11_hw.py`)**
  * Communicates directly via `/dev/hidrawX` using the Linux `usbhid` driver (no `libusb` kernel driver detaching).
  * Si570 local oscillator register calculation with user-calibrated crystal offset (`ppm` saved automatically).
  * Automatic & manual multiband bandpass filter switching (`F0: 160m` through `F7: 6m`).
  * RX front-end controls: RF Preamp (`RF_ON/OFF`), Input Attenuator (`ATT_ON/OFF`), and Secondary RX2 Antenna (`SEC_RX2`).
  * Real-time Forward Power (W) and SWR telemetry (`PWR_SWR` ADC parsing) with **per-band power calibration** offsets.

* **Real-Time I/Q DSP & Virtual Audio Bridge (`g11_audio.py`)**
  * Automatically creates PipeWire/PulseAudio virtual devices (`G11_RX`, `WSJTX_TX`, and `G11_RX_Mic`).
  * **+5 kHz Simplex IF Offset**: Shifts the Si570 hardware LO 5 kHz below the dial frequency and applies a phase-continuous complex NCO (`±5 kHz`) in DSP—keeping the 3 kHz USB passband clear of 0 Hz DC/1/f noise and 1 kHz USB frame spurs.
  * 127-tap causal FIR Hilbert transformer for USB demodulation and modulation.
  * Live TX and RX I/Q gain and phase image-null balance.
  * Non-blocking 2048-point Hann-windowed complex FFT tap for the panadapter.

* **Hamlib NET `rigctld` CAT Server (`g11_cat.py`)**
  * Built-in TCP CAT server on `127.0.0.1:4532` compatible with **WSJT-X**, **Fldigi**, and `rigctl`.
  * Supports frequency get/set (`f`/`F`), PTT (`t`/`T`), mode (`m`/`M`), VFO (`v`/`s`), and `\dump_state`.

* **Tkinter Operating GUI & Wideband Panadapter (`g11_gui.py`)**
  * **Main Operating Window**: Connection indicator, VFO frequency entry, 2x4 band presets (`160m`–`6m`), filter relay & front-end toggles, independent Tune Tone PTT with safety watchdog, and live Fwd Power / SWR readouts.
  * **48 kHz Live Panadapter & Waterfall**: Real-time FFT spectrum trace + scrolling waterfall with `+5 kHz` to `+8 kHz` passband highlight, contrast sliders (`Ref` / `Range`), and **Click-to-Tune**.
  * **Pop-Out Calibration & Setup Window**: Hidden by default; stores Si570 Xtal Hz, per-band power meter offsets, TX/RX I/Q image-null sliders, audio device selection, and independent **WSJT-X / Digital TX Gain (%)** in `g11_config.json`.

---

## Hardware & OS Requirements

* **Transceiver**: Genesis G11 SDR (connected via USB)
* **Audio Interface**: 2-channel stereo USB soundcard (e.g., StarTech / Speed Dragon USB Audio) wired to G11 I/Q Line-In and Line-Out
* **Computer**: Raspberry Pi 4 / 5 running Raspberry Pi OS (Bookworm/Trixie) with PipeWire/PulseAudio
  * *Desktop Note*: Running under **X11** (`sudo raspi-config` → *Advanced Options* → *Wayland* → *X11*) is recommended for smooth, low-latency waterfall rendering.

## Python Dependencies

```bash
python3 -m venv ~/projects/venv
source ~/projects/venv/bin/activate
pip install numpy scipy sounddevice
```

*(Ensure `python3-tk` and `pulseaudio-utils` / `pipewire-pulse` are installed via `apt`.)*
sudo apt update
sudo apt install -y pipewire pipewire-pulse pipewire-alsa wireplumber pulseaudio-utils libasound2-plugins
sudo apt install pavucontrol
systemctl --user enable --now pipewire pipewire-pulse wireplumber


## USB Permissions (`udev` rule)

To access `/dev/hidrawX` without `sudo`, create `/etc/udev/rules.d/99-genesis-g11.rules`:

```udev
KERNEL=="hidraw*", ATTRS{idVendor}=="fffe", ATTRS{idProduct}=="1971", MODE="0666"
```

Reload rules with:
```bash
sudo udevadm control --reload-rules && sudo udevadm trigger
```

## Quick Start

1. Launch the controller:
   ```bash
   python3 g11_gui.py
   ```
2. **WSJT-X Settings**:
   * **Radio**: `Hamlib NET rigctl` | **Network Server**: `127.0.0.1:4532` | **PTT Method**: `CAT` | **Mode**: `USB` | **Split**: `None`
   * **Audio**: Input = `G11_RX.monitor` (Mono) | Output = `WSJTX_TX` (Mono)
3. **Fldigi Settings**:
   * **Rig Control → Hamlib**: `Hamlib NET rigctl` | **Device**: `127.0.0.1:4532` | **PTT via Hamlib command** checked
   * **Soundcard → Devices**: Select **PulseAudio** (route Capture to `Monitor of G11_RX_Audio` and Playback to `WSJTX_TX_Audio` via `pavucontrol` if needed)

4. ** WS suite download:
   sudo dpkg -i <your-ws-package-name>.deb
