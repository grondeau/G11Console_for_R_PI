## Genesis G11 Raspberry Pi SDR Controller

A lightweight, Python-based SDR transceiver controller and real-time DSP audio bridge for the **Genesis G11** multiband QRP transceiver on Raspberry Pi.

### Key Features

* **Hardware & RF Front-End Control**
  * Direct USB control of the Si570 local oscillator with crystal frequency calibration and +5 kHz RX IF offset (avoiding 0 Hz DC/1/f noise and USB frame spurs).
  * Automatic and manual switching for all 8 multiband bandpass filters (160m–6m), RF Preamp, Attenuator, and RX2 antenna selection.
  * Per-band TX power offset calibration saved persistently across sessions.

* **Real-Time I/Q DSP & Audio Bridge (`WSJTXAudioBridge`)**
  * 48 kHz real-time Hilbert-transform SSB/CW demodulation and modulation routed seamlessly to PipeWire/PulseAudio virtual sinks (`G11_RX` / `G11_TX`) for WSJT-X, Fldigi, and headphone monitoring.
  * **Variable 385-Tap FIR Audio Passband Filter:** Thread-safe, low-latency selectivity with one-click presets (**Dig 3.1k**, **SSB 2.4k**, **SSB 1.8k**, **CW 500Hz**, **CW 250Hz**) plus custom Low/High cutoff tuning.
  * Live RX/TX I/Q gain and phase balance controls for carrier and opposite-sideband image nulling.

* **Live Panadapter, Waterfall & CAT Integration**
  * Real-time spectrum trace and scrolling waterfall display with a shaded passband overlay showing active USB/LSB filter edges.
  * Built-in **Hamlib-compatible TCP CAT server** (`port 4532`) for frequency, mode, and PTT sync with WSJT-X and logging software.
  * Full JSON configuration persistence for frequency, mode, calibration, audio monitor, and filter settings.
