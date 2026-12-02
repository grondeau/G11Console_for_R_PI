## Project Context: Genesis G11 Raspberry Pi SDR Controller

### Hardware & OS Setup
- **Transceiver:** Genesis G11 multiband QRP SDR (160m–6m) controlled over USB (Si570 LO, 8x Bandpass Filter relays, RF Preamp, Attenuator, RX2 Ant, PTT).
- **Host:** Raspberry Pi running PipeWire / PulseAudio.
- **Audio Interface:** 2-channel stereo USB I/Q soundcard (StarTech / Speed_Dragon) at **48 kHz** sample rate (`blocksize=1024`).
- **Virtual Audio Routing:** PipeWire/PulseAudio virtual sinks (`G11_RX` / `G11_TX`) bridging the SDR DSP to WSJT-X, Fldigi, and `RXMonitorLoopback` (Pi headphone output).

### Software Architecture & Key Classes
1. **`g11_gui.py` (`GenesisG11App`)**
   - Tkinter GUI (`470x915`) with VFO control, USB/LSB mode switching, 8 band presets, RF front-end switches, RX Audio Passband Filter controls, live spectrum panadapter (`spec_canvas`), scrolling 1px-strip waterfall (`wf_canvas`), and a separate `Cal / Setup` window.
   - Holds `self.bridge` (`WSJTXAudioBridge`), `self.audio` (`IQAudioEngine`), `self.rx_monitor` (`RXMonitorLoopback`), and `self.cat_server` (`HamlibCATServer` on TCP port `4532`).
   - Persists all settings (frequency, mode, xtal_hz, I/Q gain/phase, per-band power offsets, monitor volume, and RX filter state/cutoffs) to `CONFIG_PATH` (`config.json`).

2. **`WSJTXAudioBridge` & DSP Pipeline (`48 kHz`)**
   - **IF Offset:** `+5000.0 Hz` (`self.if_offset_hz`) digital NCO shift on RX and TX to avoid the 0 Hz DC/1/f noise spike and 1 kHz USB frame spurs (hardware Si570 stays parked at `VFO - 5 kHz`).
   - **Demodulation:** `RealTimeHilbert` (127-tap FIR) for USB (`I + Q_90`) and LSB (`I - Q_90`) after live RX I/Q gain/phase balance (`rx_gain`, `rx_phase_deg`).
   - **RX Passband Filter (`AudioPassbandFilter`):** Thread-safe 385-tap FIR bandpass filter (`scipy.signal.firwin` + `lfilter` with persistent `zi` state) applied after Hilbert demodulation.
     - GUI Presets: `Dig 3.1k` (100–3200 Hz), `SSB 2.4k` (300–2700 Hz), `SSB 1.8k` (400–2200 Hz), `CW 500Hz` (400–900 Hz), `CW 250Hz` (525–775 Hz), plus custom Low/High spinboxes.
   - **Panadapter:** 1024-sample Hann-windowed complex FFT (`get_spectrum_db`) with max-hold pixel binning across `[-24 kHz, +24 kHz]` (`[::-1]` reversed) and shaded passband overlay (`pb_rect`, `pb_low_line`, `pb_high_line`) tracking USB/LSB and filter cutoffs.
   - **Drift Compensation:** 1-sample slip queue depth regulation (`rx_queue` target depth 6) between StarTech clock and PulseAudio output.

### Coding Preferences
- Provide direct, drop-in Python snippets matching existing Tkinter layout, variable names, and thread-safe DSP state patterns.
