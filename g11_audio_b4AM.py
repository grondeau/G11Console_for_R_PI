from collections import deque
from contextlib import contextmanager
import os
import queue
import subprocess
import threading
import numpy as np
from scipy.signal import lfilter, firwin
import sounddevice as sd


@contextmanager
def _pulse_env(sink=None, source=None):
    """Temporarily binds PULSE_SINK / PULSE_SOURCE only while opening a stream."""
    old_sink = os.environ.get("PULSE_SINK")
    old_source = os.environ.get("PULSE_SOURCE")
    try:
        if sink is not None:
            os.environ["PULSE_SINK"] = sink
        if source is not None:
            os.environ["PULSE_SOURCE"] = source
        yield
    finally:
        if old_sink is None:
            os.environ.pop("PULSE_SINK", None)
        else:
            os.environ["PULSE_SINK"] = old_sink

        if old_source is None:
            os.environ.pop("PULSE_SOURCE", None)
        else:
            os.environ["PULSE_SOURCE"] = old_source


def enforce_pipewire_quantum(quantum=2048):
    """Locks PipeWire quantum so browsers/apps cannot force low-latency glitches."""
    try:
        subprocess.run(
            ["pw-metadata", "-n", "settings", "0", "clock.force-quantum", str(quantum)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def ensure_virtual_sinks():
    """Creates isolated 48kHz G11_RX, WSJTX_TX, and G11_RX_Mic virtual devices."""
    enforce_pipewire_quantum(2048)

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
                        "rate=48000",
                        "channels=1",
                        f"sink_properties=device.description={desc} node.dont-fallback=true session.suspend-on-idle=false",
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
                print(f"Created isolated virtual sink: {sink_name}")
            except Exception as e:
                print(f"Failed to create {sink_name}: {e}")

    if "G11_RX_Mic" not in existing_sources:
        try:
            subprocess.run(
                [
                    "pactl",
                    "load-module",
                    "module-remap-source",
                    "master=G11_RX.monitor",
                    "source_name=G11_RX_Mic",
                    "rate=48000",
                    "channels=1",
                    "source_properties=device.description=G11_RX_Mic node.dont-fallback=true",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            print("Created isolated virtual input source: G11_RX_Mic")
        except Exception as e:
            print(f"Failed to create G11_RX_Mic: {e}")
            print(f"Failed to create G11_RX_Mic: {e}")

class RXMonitorLoopback:
    """Routes G11_RX.monitor -> Pi headphone jack via PulseAudio/PipeWire module-loopback."""

    def __init__(self, target_sink="alsa_output.platform-fe00b840.mailbox.stereo-fallback"):
        self.target_sink = target_sink
        self.module_id = None
        self.enabled = False
        self.muted_for_tx = False
        self.volume_pct = 70

    def _find_headphone_sink(self):
        try:
            out = subprocess.check_output(
                ["pactl", "list", "short", "sinks"], text=True, stderr=subprocess.DEVNULL
            )
            for line in out.splitlines():
                if self.target_sink in line:
                    return self.target_sink
            for line in out.splitlines():
                if "stereo-fallback" in line or "analog-stereo" in line:
                    parts = line.split()
                    if len(parts) >= 2 and "Speed_Dragon" not in parts[1]:
                        return parts[1]
        except Exception:
            pass
        return self.target_sink

    def start(self):
        self.stop()
        sink = self._find_headphone_sink()
        try:
            out = subprocess.check_output(
                [
                    "pactl",
                    "load-module",
                    "module-loopback",
                    "source=G11_RX.monitor",
                    f"sink={sink}",
                    "latency_msec=180",
                    "max_latency_msec=250",
                    "adjust_time=2",
                    "sink_dont_move=true",
                    "source_dont_move=true",
                ],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            self.module_id = out
            self.enabled = True
            self.set_volume(self.volume_pct)
            self.set_tx_mute(self.muted_for_tx)
            print(f"RX Headphone Monitor started -> {sink} (mod {self.module_id})")
        except Exception as e:
            print(f"RX Monitor start failed: {e}")
            self.module_id = None
            self.enabled = False

    def stop(self):
        if self.module_id is not None:
            try:
                subprocess.run(
                    ["pactl", "unload-module", str(self.module_id)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass
            self.module_id = None
        self.enabled = False

    def set_volume(self, pct):
        self.volume_pct = int(max(0, min(100, pct)))
        if self.enabled:
            try:
                subprocess.run(
                    ["pactl", "set-sink-volume", self._find_headphone_sink(), f"{self.volume_pct}%"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass

    def set_tx_mute(self, mute):
        self.muted_for_tx = bool(mute)
        if self.enabled:
            try:
                subprocess.run(
                    ["pactl", "set-sink-mute", self._find_headphone_sink(), "1" if mute else "0"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass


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
        delayed = np.concatenate((self.zi_delay, x))
        self.zi_delay = delayed[-self.delay :]
        return delayed[: len(x)], hilb

class AudioPassbandFilter:
    """Real-time variable FIR audio passband filter (48 kHz)."""

    def __init__(self, sample_rate=48000.0, num_taps=385):
        self.fs = sample_rate
        self.num_taps = num_taps  # 385 taps gives sharp skirts for CW on RPi
        self._lock = threading.Lock()
        self.taps = np.zeros(num_taps, dtype=np.float64)
        self.zi = np.zeros(num_taps - 1, dtype=np.float64)
        self.enabled = True
        self.low_hz = 250.0
        self.high_hz = 2800.0
        self.set_passband(self.low_hz, self.high_hz)

    def set_passband(self, low_hz: float, high_hz: float, enabled: bool = True):
        nyq = 0.5 * self.fs
        low = max(50.0, min(float(low_hz), nyq - 100.0))
        high = max(low + 50.0, min(float(high_hz), nyq - 50.0))
        new_taps = firwin(
            self.num_taps,
            [low / nyq, high / nyq],
            pass_zero=False,
            window="hamming",
        )
        with self._lock:
            self.low_hz = low
            self.high_hz = high
            self.enabled = enabled
            self.taps = new_taps
            self.zi = np.zeros(self.num_taps - 1, dtype=np.float64)

    def process(self, audio: np.ndarray) -> np.ndarray:
        with self._lock:
            if not self.enabled:
                return audio
            filtered, self.zi = lfilter(self.taps, [1.0], audio, zi=self.zi)
            return filtered


class WSJTXAudioBridge:
    """Bridges StarTech I/Q <-> PipeWire/PulseAudio virtual sinks & FFT tap."""

    def __init__(self, startech_idx=None):
        self.startech_idx = startech_idx
        self.hilb_i = RealTimeHilbert(127)
        self.hilb_q = RealTimeHilbert(127)
        self.rx_filter = AudioPassbandFilter(sample_rate=48000.0, num_taps=385)
        self.rx_in = None
        self.rx_out = None
        self.tx_in = None
        self.tx_out = None
        self.running = False
        self.mode = "USB"  # "USB" or "LSB"
        self._lock = threading.RLock()

        # Live I/Q Image Null & Audio Gain Parameters
        self.rx_gain = 1.000
        self.rx_phase_deg = 0.0
        self.rx_audio_gain = 12.0
        self.tx_gain = 1.000
        self.tx_phase_deg = 0.0
        
        # Raw ADC Headroom / Clipping Telemetry
        self.adc_peak = 0.0
        self.adc_clip_hold = 0
        
        # +5 kHz IF offset to avoid 0 Hz DC/1/f noise and 1 kHz USB frame spurs
        self.if_offset_hz =  5000.0
        self._rx_nco_phase = 0.0
        self._tx_nco_phase = 0.0
        
        # AM Demodulator Filters (4.5 kHz complex LPF + 15 Hz DC blocker)
        self._am_sos = signal.butter(5, 4500.0, btype="low", fs=48000.0, output="sos")
        self._am_zi = signal.sosfilt_zi(self._am_sos) * 0j
        self._am_dc_b, self._am_dc_a = signal.butter(1, 15.0, btype="high", fs=48000.0)
        self._am_dc_zi = signal.lfilter_zi(self._am_dc_b, self._am_dc_a) * 0.0

        # Non-blocking 2048-sample complex I/Q buffer for GUI Panadapter/Waterfall
        self.fft_size = 1024
        self.fft_window = np.hanning(self.fft_size)
        self.fft_win_sum = np.sum(self.fft_window)
        self.fft_deque = deque(maxlen=2)

    @staticmethod
    def find_device(name_substr, is_input, min_ch=1):
        for idx, dev in enumerate(sd.query_devices()):
            if name_substr.lower() in dev["name"].lower():
                if is_input and dev["max_input_channels"] >= min_ch:
                    return idx
                if not is_input and dev["max_output_channels"] >= min_ch:
                    return idx
        return None

    def get_spectrum_db(self, out_bins=420):
        """Returns 1D float array of dBFS levels across [-24 kHz, +24 kHz]."""
        if not self.fft_deque:
            return None
        try:
            iq = self.fft_deque[-1]
        except IndexError:
            return None
        if len(iq) != self.fft_size:
            return None

        spec = np.fft.fftshift(np.fft.fft(iq * self.fft_window))[::-1]
        mag = np.abs(spec) / (self.fft_win_sum * 0.5)
        db = 20.0 * np.log10(np.maximum(mag, 1e-7))

        # Resample 2048 bins down to out_bins using max-hold per pixel bucket
        # so narrowband carriers (FT8/CW) never disappear between pixels
        edges = np.linspace(0, self.fft_size, out_bins + 1, dtype=int)
        binned = np.array(
            [np.max(db[edges[i] : edges[i + 1]]) for i in range(out_bins)],
            dtype=np.float32,
        )
        return binned
            
    def start_rx(self):
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            pass

        in_idx = self.find_device("USB", is_input=True, min_ch=2)
        if in_idx is None:
            in_idx = self.find_device("StarTech", is_input=True, min_ch=2)
        if in_idx is None:
            in_idx = self.find_device("Speed_Dragon", is_input=True, min_ch=2)
        if in_idx is None:
            # Fallback: pick the first available stereo input device
            for idx, dev in enumerate(sd.query_devices()):
                if dev["max_input_channels"] >= 2 and "pulse" not in dev["name"].lower():
                    in_idx = idx
                    break
        if in_idx is None:
            raise RuntimeError("No 2-channel stereo USB I/Q input device found")

        rx_queue = queue.Queue(maxsize=12)
        rx_primed = [False]

        def rx_in_cb(indata, frames, time_info, status):
            
            # Measure raw StarTech ADC peak before DC removal/filtering
            block_peak = float(np.max(np.abs(indata)))
            if block_peak >= 0.985:
                self.adc_clip_hold = 40  # Hold clip flag ~0.85s
            elif self.adc_clip_hold > 0:
                self.adc_clip_hold -= 1
            self.adc_peak = max(block_peak, self.adc_peak * 0.88)
            
            i_sig = indata[:, 0].astype(np.float64)
            q_sig = indata[:, 1].astype(np.float64)
            
            # Remove Zero-IF DC offset spike
            i_sig -= np.mean(i_sig)
            q_sig -= np.mean(q_sig)

            # Apply RX I/Q gain and phase balance
            phi = np.deg2rad(self.rx_phase_deg)
            q_bal = (q_sig * self.rx_gain) * np.cos(phi) + i_sig * np.sin(phi)

            # Push balanced complex baseband block to FFT tap (centered at hardware LO)
            iq_base = i_sig + 1j * q_bal
            if frames == self.fft_size:
                self.fft_deque.append(iq_base)


            # Digitally mix +5 kHz IF down to 0 Hz baseband
            if self.if_offset_hz != 0.0:
                n = np.arange(frames, dtype=np.float64)
                step = 2.0 * np.pi * self.if_offset_hz / 48000.0
                phases = self._rx_nco_phase + step * n
                self._rx_nco_phase = float((phases[-1] + step) % (2.0 * np.pi))
                iq_bb = iq_base * np.exp(1j * phases)
            else:
                iq_bb = iq_base

            if self.mode == "AM":  #AM
                # 1. Complex low-pass filter (+/- 4.5 kHz around AM carrier)
                iq_lp, self._am_zi = signal.sosfilt(self._am_sos, iq_bb, zi=self._am_zi)
                # 2. Envelope detector + vectorized 15 Hz high-pass DC carrier removal
                env = np.abs(iq_lp)
                demod, self._am_dc_zi = signal.lfilter(
                    self._am_dc_b, self._am_dc_a, env, zi=self._am_dc_zi
                )
            else:  #USB or LSB
                i_del, _ = self.hilb_i.process(iq_bb.real)
                _, q_90 = self.hilb_q.process(iq_bb.imag)
                # USB = I + Q_90 (dial .. dial+3kHz), LSB = I - Q_90 (dial-3kHz .. dial)
                demod = (i_del - q_90) if self.mode == "LSB" else (i_del + q_90)
                demod = self.rx_filter.process(demod)

            usb_mono = np.clip(self.rx_audio_gain * demod, -1.0, 1.0).astype(np.float32)

            
            if rx_queue.full():
                try:
                    rx_queue.get_nowait()
                except queue.Empty:
                    pass
            try:
                # Keep rx_queue parked at target depth (6) via 1-sample slip
                q_len = rx_queue.qsize()
                if q_len < 4 and len(usb_mono) > 1:
                    # StarTech slightly slower than output: duplicate 1 sample
                    usb_mono = np.append(usb_mono, usb_mono[-1])
                elif q_len > 8 and len(usb_mono) > 1:
                    # StarTech slightly faster than output: drop 1 sample
                    usb_mono = usb_mono[:-1]
                rx_queue.put_nowait(usb_mono.reshape(-1, 1))
            except queue.Full:
                pass


        out_buf = np.empty(0, dtype=np.float32)

        def rx_out_cb(outdata, frames, time_info, status):
            nonlocal out_buf
            if not rx_primed[0]:
                if rx_queue.qsize() < 6:
                    outdata.fill(0)
                    return
                rx_primed[0] = True

            while len(out_buf) < frames:
                try:
                    chunk = rx_queue.get_nowait().ravel()
                    out_buf = np.concatenate((out_buf, chunk))
                except queue.Empty:
                    break

            if len(out_buf) >= frames:
                outdata[:, 0] = out_buf[:frames]
                out_buf = out_buf[frames:]
            else:
                outdata.fill(0)


        os.environ["PULSE_SINK"] = "G11_RX"
        self.rx_out = sd.OutputStream(
          samplerate=48000,
          device="pulse",
          channels=1,
          dtype="float32",
          blocksize=1024,
          callback=rx_out_cb,
        )
        self.rx_out.start()
        
        self.rx_in = sd.InputStream(
          samplerate=48000,
          device=in_idx,
          channels=2,
          dtype="float32",
          blocksize=1024,
          callback=rx_in_cb,
        )
        self.rx_in.start()
        self.running = True
        print(f"RX Bridge running: StarTech In ({in_idx}) -> G11_RX")
        

    def set_rx_filter(self, low_hz: float, high_hz: float, enabled: bool = True):
        self.rx_filter.set_passband(low_hz, high_hz, enabled)


    def stop(self):
        self.running = False
        for s in (self.rx_in, self.rx_out, self.tx_in, self.tx_out):
            if s is not None:
                try:
                    s.stop()
                    s.close()
                except Exception:
                    pass
        self.rx_in = None
        self.rx_out = None
        self.tx_in = None
        self.tx_out = None

    def start_tx_bridge(self, drive_pct=15.0, tx_dev_idx=None):
        """Routes WSJTX_TX.monitor (mono) -> Hilbert I/Q -> StarTech Line-Out."""
        self.stop_tx_bridge()
        self.tx_hilb = RealTimeHilbert(127)
        tx_queue = queue.Queue(maxsize=16)
        self._tx_nco_phase = 0.0
        
        out_idx = tx_dev_idx
        if out_idx is None:
            out_idx = self.find_device("CX31993", is_input=False, min_ch=2)
        if out_idx is None:
            out_idx = self.startech_idx
        
        def tx_in_cb(indata, frames, time_info, status):
            mono = indata[:, 0].astype(np.float64)
            i_sig, q_sig = self.tx_hilb.process(mono)

            # USB uses -q_sig, LSB uses +q_sig for G11 TX mixer polarity
            q_mod = q_sig if self.mode == "LSB" else -q_sig
            if self.if_offset_hz != 0.0:
                n = np.arange(frames, dtype=np.float64)
                step = 2.0 * np.pi * self.if_offset_hz / 48000.0
                phases = self._tx_nco_phase + step * n
                self._tx_nco_phase = float((phases[-1] + step) % (2.0 * np.pi))
                iq_tx = (i_sig - 1j * q_mod) * np.exp(1j * phases)
                i_out = iq_tx.real
                q_out = -iq_tx.imag
            else:
                i_out = i_sig
                q_out = q_mod


            # Apply TX I/Q gain and phase balance
            phi = np.deg2rad(self.tx_phase_deg)
            q_bal = (q_out * self.tx_gain) * np.cos(phi) + i_out * np.sin(phi)

            scale = (drive_pct / 100.0) * 32767.0
            iq = np.column_stack((
                np.clip(scale * i_out, -32767, 32767),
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
            device=out_idx,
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
