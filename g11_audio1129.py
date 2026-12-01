import os
import queue
import numpy as np
import sounddevice as sd
from scipy.signal import firwin, lfilter
import subprocess

def ensure_virtual_sinks():
    """Creates G11_RX, WSJTX_TX, and a virtual mic source for Fldigi/PortAudio."""
    try:
        existing_sinks = subprocess.check_output(
            ["pactl", "list", "short", "sinks"], text=True, stderr=subprocess.DEVNULL
        )
        existing_sources = subprocess.check_output(
            ["pactl", "list", "short", "sources"], text=True, stderr=subprocess.DEVNULL
        )
    except Exception as e:
        print(f"Warning: pactl check failed ({e})")
        return

    for sink_name, desc in (
        ("G11_RX", "G11_RX_Audio"),
        ("WSJTX_TX", "WSJTX_TX_Audio"),
    ):
        if sink_name not in existing_sinks:
            try:
                subprocess.run(
                    [
                        "pactl",
                        "load-module",
                        "module-null-sink",
                        f"sink_name={sink_name}",
                        f"sink_properties=device.description={desc}",
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
                print(f"Created virtual audio sink: {sink_name}")
            except Exception as e:
                print(f"Failed to create {sink_name}: {e}")

    # Expose G11_RX.monitor as a true input source so PortAudio (Fldigi) lists it
    if "G11_RX_Mic" not in existing_sources:
        try:
            subprocess.run(
                [
                    "pactl",
                    "load-module",
                    "module-remap-source",
                    "master=G11_RX.monitor",
                    "source_name=G11_RX_Mic",
                    "source_properties=device.description=G11_RX_Mic",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            print("Created virtual audio input source: G11_RX_Mic")
        except Exception as e:
            print(f"Failed to create G11_RX_Mic: {e}")



class IQAudioEngine:

    def __init__(self):
        self.stream = None
        self.phase = 0.0
        self.sample_rate = 48000
        self.tone_hz = 1000.0
        self.drive_pct = 5.0

    @staticmethod
    def list_output_devices():
        """Returns (dict_of_label_to_idx, default_usb_label)."""
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            pass

        devices = {}
        usb_match = None
        for idx, dev in enumerate(sd.query_devices()):
            if dev["max_output_channels"] >= 2:
                label = f"({idx}) {dev['name']}"
                devices[label] = idx
                if usb_match is None and (
                    "USB" in dev["name"] or "StarTech" in dev["name"]
                ):
                    usb_match = label

        if usb_match is None and devices:
            usb_match = next(iter(devices))
        return devices, usb_match

    def _callback(self, outdata, frames, time_info, status):
        fs = self.sample_rate
        tone = self.tone_hz
        amp = (self.drive_pct / 100.0) * 32767.0

        # Phase-continuous quadrature wave generation
        n = np.arange(frames, dtype=np.float64)
        step = 2.0 * np.pi * tone / fs
        phases = self.phase + step * n
        self.phase = float((phases[-1] + step) % (2.0 * np.pi))

        # Left = I (cos), Right = Q (sin) -> Upper Sideband (LO + tone)
        outdata[:, 0] = np.clip(amp * np.cos(phases), -32767, 32767).astype(np.int16)
        outdata[:, 1] = np.clip(amp * np.sin(phases), -32767, 32767).astype(np.int16)

    def start(self, dev_idx, sample_rate=48000, tone_hz=1000.0, drive_pct=5.0):
        if dev_idx is None:
            raise RuntimeError("No audio device selected")
        self.stop()
        self.sample_rate = int(sample_rate)
        self.tone_hz = float(tone_hz)
        self.drive_pct = float(drive_pct)
        self.phase = 0.0

        self.stream = sd.OutputStream(
            samplerate=self.sample_rate,
            device=dev_idx,
            channels=2,
            dtype="int16",
            callback=self._callback,
        )
        self.stream.start()

    def update_params(self, tone_hz=None, drive_pct=None):
        if tone_hz is not None:
            self.tone_hz = float(tone_hz)
        if drive_pct is not None:
            self.drive_pct = float(drive_pct)

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None



class RealTimeHilbert:
    """Causal 127-tap FIR Hilbert transformer for real-time SSB I/Q DSP."""

    def __init__(self, num_taps=127):
        self.num_taps = num_taps
        self.delay = (num_taps - 1) // 2
        # Type-III FIR Hilbert filter coefficients
        n = np.arange(num_taps) - self.delay
        h = np.zeros(num_taps, dtype=np.float64)
        odd = (n % 2) != 0
        h[odd] = 2.0 / (np.pi * n[odd])
        h *= np.hamming(num_taps)
        self.h = h
        self.zi_hilb = np.zeros(num_taps - 1, dtype=np.float64)
        self.zi_delay = np.zeros(self.delay, dtype=np.float64)

    def process(self, x):
        """Returns (delayed_x, hilbert_x) aligned in time."""
        hilb, self.zi_hilb = lfilter(self.h, [1.0], x, zi=self.zi_hilb)
        # Pure integer sample delay for the I branch so I and Q stay 90 deg apart
        delayed = np.concatenate((self.zi_delay, x))
        self.zi_delay = delayed[-self.delay :]
        return delayed[: len(x)], hilb

class WSJTXAudioBridge:
    """Bridges StarTech I/Q <-> PipeWire/PulseAudio virtual sinks for WSJT-X."""

    def __init__(self, startech_idx=None):
        self.startech_idx = startech_idx
        self.hilb_i = RealTimeHilbert(127)
        self.hilb_q = RealTimeHilbert(127)
        self.rx_in = None
        self.rx_out = None
        self.tx_in = None
        self.tx_out = None
        self.running = False
        
        # Live I/Q Image Null Parameters
        self.rx_gain = 1.000
        self.rx_phase_deg = 0.0
        self.tx_gain = 1.000
        self.tx_phase_deg = 0.0

    @staticmethod
    def find_device(name_substr, is_input, min_ch=1):
        for idx, dev in enumerate(sd.query_devices()):
            if name_substr.lower() in dev["name"].lower():
                if is_input and dev["max_input_channels"] >= min_ch:
                    return idx
                if not is_input and dev["max_output_channels"] >= min_ch:
                    return idx
        return None

    def start_rx(self):
        in_idx = self.find_device("USB", is_input=True, min_ch=2)
        if in_idx is None:
            in_idx = self.find_device("StarTech", is_input=True, min_ch=2)
        if in_idx is None:
            in_idx = self.startech_idx

        rx_queue = queue.Queue(maxsize=16)

        def rx_in_cb(indata, frames, time_info, status):
            i_sig = indata[:, 0].astype(np.float64)
            q_sig = indata[:, 1].astype(np.float64)
            # Remove Zero-IF DC offset spike
            i_sig -= np.mean(i_sig)
            q_sig -= np.mean(q_sig)
            
            # Apply RX I/Q gain and phase balance
            phi = np.deg2rad(self.rx_phase_deg)
            q_bal = (q_sig * self.rx_gain) * np.cos(phi) + i_sig * np.sin(phi)
            
            i_del, _ = self.hilb_i.process(i_sig)
            _, q_90 = self.hilb_q.process(q_bal)
            # Upper Sideband demodulation with 12x sensitivity gain
            usb_mono = np.clip(12.0 * (i_del + q_90), -1.0, 1.0).astype(np.float32)
            try:
                rx_queue.put_nowait(usb_mono.reshape(-1, 1))
            except queue.Full:
                pass  # Drop oldest chunk if PipeWire lags slightly

        def rx_out_cb(outdata, frames, time_info, status):
            try:
                chunk = rx_queue.get_nowait()
                if len(chunk) == frames:
                    outdata[:] = chunk
                else:
                    outdata.fill(0)
            except queue.Empty:
                outdata.fill(0)  # Smooth silence instead of ALSA underrun

        os.environ["PULSE_SINK"] = "G11_RX"
        self.rx_out = sd.OutputStream(
            samplerate=48000,
            device="pulse",
            channels=1,
            dtype="float32",
            blocksize=2048,
            latency="high",
            callback=rx_out_cb,
        )
        self.rx_out.start()

        self.rx_in = sd.InputStream(
            samplerate=48000,
            device=in_idx,
            channels=2,
            dtype="float32",
            blocksize=2048,
            latency="high",
            callback=rx_in_cb,
        )
        self.rx_in.start()
        self.running = True
        print(f"RX Bridge running: StarTech In ({in_idx}) -> G11_RX")


    def stop(self):
        self.running = False
        for s in (self.rx_in, self.rx_out, self.tx_in, self.tx_out):
            if s is not None:
                try:
                    s.stop()
                    s.close()
                except Exception:
                    pass
                    
                    
    def start_tx_bridge(self, drive_pct=15.0):
        """Routes WSJTX_TX.monitor (mono) -> Hilbert I/Q -> StarTech Line-Out."""
        self.stop_tx_bridge()
        self.tx_hilb = RealTimeHilbert(127)
        tx_queue = queue.Queue(maxsize=16)
        
        def tx_in_cb(indata, frames, time_info, status):
          mono = indata[:, 0].astype(np.float64)
          i_sig, q_sig = self.tx_hilb.process(mono)
          
          # Apply TX I/Q gain and phase balance (with USB Q inversion)
          phi = np.deg2rad(self.tx_phase_deg)
          q_usb = -q_sig  #rid minus GR?
          q_bal = (q_usb * self.tx_gain) * np.cos(phi) + i_sig * np.sin(phi)
          
          scale = (drive_pct / 100.0) * 32767.0
          iq = np.column_stack((
              np.clip(scale * i_sig, -32767, 32767),
              np.clip(scale * q_bal, -32767, 32767),
          )).astype(np.int16)
          try:
            tx_queue.put_nowait(iq)
          except queue.Full:
            pass
        
        def tx_out_cb(outdata, frames, time_info, status):
          try:
            chunk = tx_queue.get_nowait()
            if len(chunk) == frames:
              outdata[:] = chunk
            else:
              outdata.fill(0)
          except queue.Empty:
            outdata.fill(0)
        
        self.tx_out = sd.OutputStream(
            samplerate=48000,
            device=self.startech_idx,
            channels=2,
            dtype="int16",
            blocksize=2048,
            latency="high",
            callback=tx_out_cb,
        )
        self.tx_out.start()
        
        os.environ["PULSE_SOURCE"] = "WSJTX_TX.monitor"
        self.tx_in = sd.InputStream(
            samplerate=48000,
            device="pulse",
            channels=1,
            dtype="float32",
            blocksize=2048,
            latency="high",
            callback=tx_in_cb,
        )
        self.tx_in.start()
        print("WSJT-X TX I/Q Modulator Active")

    def stop_tx_bridge(self):
        for s in (self.tx_in, self.tx_out):
          if s is not None:
            try:
              s.stop()
              s.close()
            except Exception:
              pass
        self.tx_in = None
        self.tx_out = None
        
    
               
