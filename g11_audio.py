from collections import deque
from contextlib import contextmanager
import os
import time
import queue
import subprocess
import threading
import numpy as np
from scipy.signal import lfilter, firwin, butter, sosfilt, sosfilt_zi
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
            lines = out.splitlines()
            # 1. Prioritize CX31993 USB headphone dongle
            for line in lines:
                if "CX31993" in line:
                    parts = line.split()
                    if len(parts) >= 2:
                        return parts[1]
            # 2. Fallback to Pi onboard 3.5mm headphone jack
            for line in lines:
                if self.target_sink in line:
                    return self.target_sink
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
                    "latency_msec=30",
                    "max_latency_msec=70",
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
        try:
            out = subprocess.check_output(
                ["pactl", "list", "short", "modules"], text=True, stderr=subprocess.DEVNULL
            )
            for line in out.splitlines():
                if "module-loopback" in line and "G11_RX.monitor" in line:
                    mod_id = line.split()[0]
                    subprocess.run(
                        ["pactl", "unload-module", mod_id],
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
                # Prioritize StarTech / Speed_Dragon for TX I/Q, skipping CX31993 headphones
                if (
                    usb_match is None
                    and "CX31993" not in dev["name"]
                    and ("USB Advanced" in dev["name"] or "StarTech" in dev["name"] or "USB" in dev["name"])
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


class VoiceProcessor:
    """300-2700 Hz SSB bandpass filter + soft speech compressor."""
    def __init__(self, fs=48000):
        self.sos = butter(
            4, [300.0, 2700.0], btype="bandpass", fs=fs, output="sos"
        )
        self.zi = sosfilt_zi(self.sos) * 0.0

    def process(self, mono_f64, mic_gain=1.0):
        # 1. Bandpass filter (preserves state across audio blocks)
        filtered, self.zi = sosfilt(self.sos, mono_f64, zi=self.zi)
        # 2. Apply mic gain & gentle tanh soft-limiting to boost average SSB power
        driven = filtered * mic_gain
        return np.tanh(driven * 1.5) / np.tanh(1.5)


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
        self.cw_gen = CWShapedGenerator(fs=48000, pitch_hz=700.0, ramp_ms=5.0)
        self._cw_stream = None
        self._cw_running = False
        self.running = False
        self.mode = "USB"  # "USB" or "LSB"
        self._lock = threading.RLock()

        # Live I/Q Image Null & Audio Gain Parameters
        self.rx_muted = False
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

        # AM demodulator variables
        self._am_sos = butter(5, 4500.0, btype="low", fs=48000.0, output="sos")
        self._am_zi = sosfilt_zi(self._am_sos) * 0j  # Complex filter state!
        self._am_dc = 0.0  # Running DC carrier level tracker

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
        
    def _enforce_startech_mixer(self, in_pct=75):
        """Finds USB Advanced Audio Device (StarTech) dynamically and locks capture gain."""
        self.startech_card = "4"  # Default fallback
        try:
            with open("/proc/asound/cards", "r") as f:
                for line in f:
                    if "USB Advanced" in line or "USB Advance" in line:
                        card_idx = line.strip().split()[0]
                        self.startech_card = str(card_idx)
                        break
        except Exception:
            return


        if card_idx is None:
            return

        try:
            subprocess.run(
                ["amixer", "-c", str(card_idx), "sset", "Mic", f"{in_pct}%", "cap", "unmute"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            print(f"Locked StarTech ALSA card {card_idx} capture ('Mic'={in_pct}%)")
        except Exception as e:
            print(f"ALSA mixer lock warning: {e}")
        
    def start_rx(self):
        self._enforce_startech_mixer(in_pct=75)
        startup_mute_blocks = [12]  # Mute first ~250ms while StarTech ADC settles

        self._rx_pacat = subprocess.Popen(
            [
                "pacat",
                "--playback",
                "--device=G11_RX",
                "--rate=48000",
                "--channels=1",
                "--format=float32le",
                "--latency-msec=30",
            ],
            stdin=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

        def rx_in_cb(indata, frames, time_info, status):
            # Measure raw StarTech ADC peak before DC removal/filtering
            block_peak = float(np.max(np.abs(indata)))
            if block_peak >= 0.985:
                self.adc_clip_hold = 40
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

            # Digitally mix +5 kHz IF down to 0 Hz baseband before USB Hilbert demod
            if self.if_offset_hz != 0.0:
                n = np.arange(frames, dtype=np.float64)
                step = 2.0 * np.pi * self.if_offset_hz / 48000.0
                phases = self._rx_nco_phase + step * n
                self._rx_nco_phase = float((phases[-1] + step) % (2.0 * np.pi))
                iq_shifted = iq_base * np.exp(1j * phases)
                i_demod = iq_shifted.real
                q_demod = iq_shifted.imag
            else:
                i_demod = i_sig
                q_demod = q_bal

            i_del, _ = self.hilb_i.process(i_demod)
            _, q_90 = self.hilb_q.process(q_demod)

            # USB = I + Q_90 (dial .. dial+3kHz), LSB = I - Q_90 (dial-3kHz .. dial)
            demod = (i_del - q_90) if self.mode == "LSB" else (i_del + q_90)
            demod = self.rx_filter.process(demod)
            usb_mono = np.clip(self.rx_audio_gain * demod, -1.0, 1.0).astype(np.float32)

            if startup_mute_blocks[0] > 0:
                startup_mute_blocks[0] -= 1
                usb_mono.fill(0.0)
            elif getattr(self, "rx_muted", False):
                usb_mono.fill(0.0)
                
            if getattr(self, "_rx_pacat", None) is not None and self._rx_pacat.stdin is not None:
                try:
                    self._rx_pacat.stdin.write(usb_mono.tobytes())
                    self._rx_pacat.stdin.flush()
                except Exception:
                    pass

        alsa_dev = f"plughw:{getattr(self, 'startech_card', '4')},0"
        self.running = True
        self._rx_arec = subprocess.Popen(
            [
                "arecord",
                "-D", alsa_dev,
                "-f", "S16_LE",
                "-c", "2",
                "-r", "48000",
                "-t", "raw",
                "-q",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

        def _rx_arec_worker():
            bytes_per_block = 1024 * 2 * 2  # 1024 frames * 2 channels * 2 bytes (S16_LE)
            while self.running and self._rx_arec is not None:
                raw = self._rx_arec.stdout.read(bytes_per_block)
                if len(raw) < bytes_per_block:
                    err = self._rx_arec.stderr.read().decode(errors="ignore").strip()
                    if err:
                        print(f"arecord stopped: {err}")
                    break
                indata = np.frombuffer(raw, dtype=np.int16).reshape(-1, 2).astype(np.float32) / 32768.0
                rx_in_cb(indata, 1024, None, None)

        threading.Thread(target=_rx_arec_worker, daemon=True).start()
        print(f"RX Bridge running: StarTech arecord ({alsa_dev}) -> pacat (G11_RX)")

    def set_rx_filter(self, low_hz: float, high_hz: float, enabled: bool = True):
        self.rx_filter.set_passband(low_hz, high_hz, enabled)


    def stop(self):
        self.running = False
        self.stop_tx_bridge()

        for proc_attr in ("_rx_arec", "_rx_pacat"):
            proc = getattr(self, proc_attr, None)
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.2)
                except Exception:
                    pass
                setattr(self, proc_attr, None)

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


    def start_tx_bridge(
        self,
        drive_pct=15.0,
        tx_dev_idx=None,
        mic_dev_idx=None,
        voice_mode=False,
        mic_gain=1.0,
    ):
        """Routes either WSJTX_TX.monitor or CX31993 Mic -> Hilbert I/Q -> StarTech."""
        self.stop_tx_bridge()
        self.tx_hilb = RealTimeHilbert(127)
        self.voice_proc = VoiceProcessor(48000) if voice_mode else None
        self.mic_gain = float(mic_gain)
        self.tx_drive_pct = float(drive_pct)
        tx_queue = queue.Queue(maxsize=16)
        self._tx_nco_phase = 0.0

        out_idx = tx_dev_idx
        if out_idx is None or "CX31993" in sd.query_devices(out_idx)["name"]:
            out_idx = self.find_device("USB Advance", is_input=False, min_ch=2)
        if out_idx is None:
            out_idx = self.find_device("StarTech", is_input=False, min_ch=2)
        if out_idx is None:
            out_idx = self.startech_idx

        def tx_in_cb(indata, frames, time_info, status):
            mono = indata[:, 0].astype(np.float64)

            if self.voice_proc is not None:
                mono = self.voice_proc.process(mono, mic_gain=self.mic_gain)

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

            scale = (self.tx_drive_pct / 100.0) * 32767.0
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
            blocksize=1024,
            callback=tx_out_cb,
        )
        self.tx_out.start()

        if voice_mode:
            cx_source = None
            try:
                out = subprocess.check_output(
                    ["pactl", "list", "short", "sources"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                )
                for line in out.splitlines():
                    if "CX31993" in line and ".monitor" not in line:
                        cx_source = line.split()[1]
                        break
            except Exception:
                pass

            if cx_source:
                os.environ["PULSE_SOURCE"] = cx_source
                self.tx_in = sd.InputStream(
                    samplerate=48000,
                    device="pulse",
                    channels=1,
                    dtype="float32",
                    blocksize=1024,
                    latency="high",
                    callback=tx_in_cb,
                )
                self.tx_in.start()
                os.environ.pop("PULSE_SOURCE", None)
                print(f"SSB Voice TX Modulator Active (Pulse source={cx_source})")
            else:
                raise RuntimeError("CX31993 PulseAudio mic source not found")
        else:
            os.environ["PULSE_SOURCE"] = "WSJTX_TX.monitor"
            self.tx_in = sd.InputStream(
                samplerate=48000,
                device="pulse",
                channels=1,
                dtype="float32",
                blocksize=1024,
                latency="high",
                callback=tx_in_cb,
            )
            self.tx_in.start()
            os.environ.pop("PULSE_SOURCE", None)
            print("WSJT-X TX I/Q Modulator Active")
    
    def start_voice_bridge(self, drive_pct=35.0, tx_dev_idx=None, mic_gain=1.5):
        """Zero-timeout CX31993 Mic (parecord) -> Hilbert I/Q -> StarTech Out."""
        self.stop_tx_bridge()
        self.tx_hilb = RealTimeHilbert(127)
        self.voice_proc = VoiceProcessor(48000)
        self.mic_gain = float(mic_gain)
        self.tx_drive_pct = float(drive_pct)
        self._voice_running = True
        tx_queue = queue.Queue(maxsize=16)
        self._tx_nco_phase = 0.0

        out_idx = tx_dev_idx
        if out_idx is None or "CX31993" in sd.query_devices(out_idx)["name"]:
            out_idx = self.find_device("USB Advance", is_input=False, min_ch=2)
        if out_idx is None:
            out_idx = self.startech_idx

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
            blocksize=1024,
            callback=tx_out_cb,
        )
        self.tx_out.start()

        cx_source = None
        out = subprocess.check_output(["pactl", "list", "short", "sources"], text=True)
        for line in out.splitlines():
            if "CX31993" in line and ".monitor" not in line:
                cx_source = line.split()[1]
                break
        if not cx_source:
            raise RuntimeError("CX31993 mic source not found")

        self._parec_proc = subprocess.Popen(
            [
                "parecord",
                "--raw",
                f"--device={cx_source}",
                "--rate=48000",
                "--channels=1",
                "--format=float32le",
                "--latency-msec=20",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

        def _voice_dsp_worker():
            bytes_per_block = 1024 * 4
            while self._voice_running and self._parec_proc is not None:
                raw = self._parec_proc.stdout.read(bytes_per_block)
                if len(raw) < bytes_per_block:
                    break
                mono = np.frombuffer(raw, dtype=np.float32).astype(np.float64)
                mono = self.voice_proc.process(mono, mic_gain=self.mic_gain)
                i_sig, q_sig = self.tx_hilb.process(mono)

                q_mod = q_sig if self.mode == "LSB" else -q_sig
                if self.if_offset_hz != 0.0:
                    n = np.arange(1024, dtype=np.float64)
                    step = 2.0 * np.pi * self.if_offset_hz / 48000.0
                    phases = self._tx_nco_phase + step * n
                    self._tx_nco_phase = float((phases[-1] + step) % (2.0 * np.pi))
                    iq_tx = (i_sig - 1j * q_mod) * np.exp(1j * phases)
                    i_out, q_out = iq_tx.real, -iq_tx.imag
                else:
                    i_out, q_out = i_sig, q_mod

                phi = np.deg2rad(self.tx_phase_deg)
                q_bal = (q_out * self.tx_gain) * np.cos(phi) + i_out * np.sin(phi)
                scale = (self.tx_drive_pct / 100.0) * 32767.0
                iq = np.column_stack((
                    np.clip(scale * i_out, -32767, 32767),
                    np.clip(scale * q_bal, -32767, 32767),
                )).astype(np.int16)
                try:
                    tx_queue.put_nowait(iq)
                except queue.Full:
                    pass

        threading.Thread(target=_voice_dsp_worker, daemon=True).start()
        print(f"SSB Voice TX Active via parecord ({cx_source})")

    def stop_tx_bridge(self):
        for s in (self.tx_in, self.tx_out, getattr(self,"_cw_stream",None)):
            if s is not None:
                try:
                    s.stop()
                    s.close()
                except Exception:
                    pass
        self.tx_in = None
        self.tx_out = None
        self._cw_stream = None
        self._voice_running = False
        self._cw_running = False
        if getattr(self, "_parec_proc", None) is not None:
            try:
                self._parec_proc.terminate()
                self._parec_proc.wait(timeout=0.2)
            except Exception:
                pass
            self._parec_proc = None
        if getattr(self, "_cw_pacat", None) is not None:
            try:
                self._cw_pacat.terminate()
                self._cw_pacat.wait(timeout=0.2)
            except Exception:
                pass
        self._cw_pacat = None

            
    def start_cw_bridge(self, drive_pct=35.0, tx_dev_idx=None, pitch_hz=700.0):
        """Pre-warms StarTech I/Q TX stream + monotonic-paced G11_RX sidetone worker."""
        self.tx_drive_pct = float(drive_pct)
        if getattr(self, "cw_gen", None) is None:
            self.cw_gen = CWShapedGenerator(fs=48000, pitch_hz=pitch_hz, ramp_ms=5.0)
        self.cw_gen.pitch_hz = float(pitch_hz)
        if getattr(self, "_cw_running", False) and getattr(self, "_cw_stream", None) is not None:
            return

        self.stop_tx_bridge()
        self._cw_running = True

        out_idx = tx_dev_idx
        if out_idx is None or "CX31993" in sd.query_devices(out_idx)["name"]:
            out_idx = self.find_device("USB Advance", is_input=False, min_ch=2)
        if out_idx is None:
            out_idx = self.startech_idx

        def _cw_callback(outdata, frames, time_info, status):
            if not getattr(self, "_cw_running", False):
                outdata.fill(0)
                raise sd.CallbackStop()
            outdata[:] = self.cw_gen.render_iq(
                frames=frames,
                if_offset_hz=getattr(self, "if_offset_hz", 5000.0),
                drive_pct=self.tx_drive_pct,
                tx_gain=getattr(self, "tx_gain", 1.0),
                tx_phase_deg=getattr(self, "tx_phase_deg", 0.0),
            )

        self._cw_stream = sd.OutputStream(
            device=out_idx,
            samplerate=48000,
            channels=2,
            dtype="int16",
            blocksize=512,
            callback=_cw_callback,
        )
        self._cw_stream.start()

        self._cw_pacat = subprocess.Popen(
            [
                "pacat",
                "--playback",
                "--device=G11_RX",
                "--rate=48000",
                "--channels=1",
                "--format=float32le",
                "--latency-msec=15",
            ],
            stdin=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

        def _cw_sidetone_worker():
            step_sec = 256.0 / 48000.0
            next_tick = time.monotonic()
            while getattr(self, "_cw_running", False) and getattr(self, "_cw_pacat", None) is not None:
                try:
                    tone = self.cw_gen.render_sidetone(256).ravel().tobytes()
                    self._cw_pacat.stdin.write(tone)
                    self._cw_pacat.stdin.flush()
                except Exception:
                    break
                next_tick += step_sec
                delay = next_tick - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_tick = time.monotonic()

        threading.Thread(target=_cw_sidetone_worker, daemon=True).start()
        print(f"CW Shaped I/Q + Sidetone Bridge Active ({pitch_hz:.0f} Hz)")


class CWShapedGenerator:
    """Generates click-free 5ms raised-cosine shaped CW I/Q + local headphone sidetone."""

    def __init__(self, fs=48000, pitch_hz=700.0, ramp_ms=5.0):
        self.fs = float(fs)
        self.pitch_hz = float(pitch_hz)
        self.ramp_step = 1.0 / max(1.0, (ramp_ms / 1000.0) * self.fs)
        self.env = 0.0
        self.key_down = False
        self.phase = 0.0
        self.sidetone_phase = 0.0

    def render_iq(self, frames, if_offset_hz, drive_pct, tx_gain, tx_phase_deg):
        # Smooth 5ms raised-cosine envelope per sample
        target = 1.0 if self.key_down else 0.0
        env_arr = np.empty(frames, dtype=np.float64)
        e = self.env
        step_e = self.ramp_step
        for idx in range(frames):
            if e < target:
                e = min(target, e + step_e)
            elif e > target:
                e = max(target, e - step_e)
            # Raised-cosine shaping: 0.5 * (1 - cos(pi * e))
            env_arr[idx] = 0.5 * (1.0 - np.cos(np.pi * e))
        self.env = e

        # Total offset = IF offset + CW pitch (USB convention: carrier + 700 Hz)
        total_hz = float(if_offset_hz) + self.pitch_hz
        n = np.arange(frames, dtype=np.float64)
        w = 2.0 * np.pi * total_hz / self.fs
        phases = self.phase + w * n
        self.phase = float((phases[-1] + w) % (2.0 * np.pi))

        i_out = env_arr * np.cos(phases)
        q_out = env_arr * np.sin(phases)

        phi = np.deg2rad(tx_phase_deg)
        q_bal = (q_out * tx_gain) * np.cos(phi) + i_out * np.sin(phi)
        scale = (float(drive_pct) / 100.0) * 32767.0
        return np.column_stack((
            np.clip(scale * i_out, -32767, 32767),
            np.clip(scale * q_bal, -32767, 32767),
        )).astype(np.int16)

    def render_sidetone(self, frames, vol=0.25):
        if self.env <= 0.001 and not self.key_down:
            return np.zeros((frames, 1), dtype=np.float32)
        n = np.arange(frames, dtype=np.float64)
        w = 2.0 * np.pi * self.pitch_hz / self.fs
        phases = self.sidetone_phase + w * n
        self.sidetone_phase = float((phases[-1] + w) % (2.0 * np.pi))
        ramp = 0.5 * (1.0 - np.cos(np.pi * self.env))
        tone = (vol * ramp * np.sin(phases)).astype(np.float32)
        return tone.reshape(-1, 1)


class IambicKeyer(threading.Thread):
    """Mode A/B Iambic CW keyer reading GPIO dit/dah paddles with QSK break-in timer."""

    def __init__(self, dit_pin=17, dah_pin=27, wpm=20, mode_b=True,
                 on_key_change=None, on_ptt_change=None, hang_ms=250):
        super().__init__(daemon=True)
        self.wpm = int(wpm)
        self.mode_b = bool(mode_b)
        self.on_key_change = on_key_change
        self.on_ptt_change = on_ptt_change
        self.hang_sec = hang_ms / 1000.0
        self.enabled = False
        self.running = True
        self._tx_active = False
        self._last_element_end = 0.0

        from gpiozero import Button
        self.dit_btn = Button(dit_pin, pull_up=True, bounce_time=None)
        self.dah_btn = Button(dah_pin, pull_up=True, bounce_time=None)

    def _set_ptt(self, state):
        if state != self._tx_active:
            self._tx_active = state
            if self.on_ptt_change:
                self.on_ptt_change(state)

    def _send_element(self, is_dah):
        dit_sec = 1.2 / max(5, self.wpm)
        elem_sec = dit_sec * (3.0 if is_dah else 1.0)
        self._set_ptt(True)
        if self.on_key_change:
            self.on_key_change(True)
        time.sleep(elem_sec)
        if self.on_key_change:
            self.on_key_change(False)
        self._last_element_end = time.time()
        # Inter-element space (1 dit), sampling opposite paddle for iambic memory
        alt_mem = False
        t_end = time.time() + dit_sec
        while time.time() < t_end:
            if is_dah and self.dit_btn.is_pressed:
                alt_mem = True
            elif not is_dah and self.dah_btn.is_pressed:
                alt_mem = True
            time.sleep(0.002)
        return alt_mem

    def run(self):
        last_was_dah = False
        queued_alt = False
        while self.running:
            if not self.enabled:
                if self._tx_active:
                    if self.on_key_change:
                        self.on_key_change(False)
                    self._set_ptt(False)
                time.sleep(0.02)
                continue

            dit = self.dit_btn.is_pressed
            dah = self.dah_btn.is_pressed

            if dit or dah or queued_alt:
                if queued_alt:
                    next_dah = not last_was_dah
                    queued_alt = False
                elif dit and dah:
                    next_dah = not last_was_dah
                else:
                    next_dah = dah
                last_was_dah = next_dah
                queued_alt = self._send_element(next_dah)
            else:
                if self._tx_active and (time.time() - self._last_element_end) >= self.hang_sec:
                    self._set_ptt(False)
                time.sleep(0.003)

    def stop(self):
        self.running = False
        
    
