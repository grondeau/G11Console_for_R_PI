import time
import tkinter as tk
from tkinter import ttk
from g11_audio import IQAudioEngine
import g11_hw as hw
from g11_audio import IQAudioEngine, WSJTXAudioBridge, ensure_virtual_sinks
from g11_cat import HamlibCATServer
import json
import os

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "g11_config.json")


class GenesisG11App:

    def __init__(self, root):
        self.root = root
        self.root.title("Genesis G11 Control")
        self.root.geometry("470x900")
        self.root.resizable(False, False)

        self.device = None
        self.monitoring = False
        self.initialized = False
        self.last_full_tune_hz = 0
        self.current_filter = -1
        self.xtal_hz = 114285000.0

        self.audio = IQAudioEngine()
        self.audio_devices = {}
        self.is_transmitting = False
        self.tx_timeout_id = None

        self.reader = None
        self.monitoring = True
        self._load_config()
        self._build_ui()
        ensure_virtual_sinks()
        self.refresh_audio_devices()
        self.btn.config(text="Disconnect")
        self.bridge = None
        self.cat_server = HamlibCATServer(
            port=4532,
            on_freq=lambda hz: self.root.after(0, self._cat_set_freq, hz),
            on_ptt=lambda on: self.root.after(0, self._cat_set_ptt, on),
            get_freq=lambda: int(round(float(self.freq_var.get()) * 1e6)),
            get_ptt=lambda: self.is_transmitting,
        )
        self.cat_server.start()
        self.check_usb()
        self._keepalive_loop()
        self._update_tx_meters()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        
    def _update_tx_meters(self):
      if (
          self.is_transmitting
          and hasattr(self, "reader")
          and self.reader is not None
      ):
        fwd_adc = self.reader.adc_fwd
        ref_adc = self.reader.adc_ref
        if fwd_adc > 0:
          offset = hw.BAND_POWER_OFFSETS.get(self.current_filter, 2.68)
          watts = hw.calc_pa_power_watts(fwd_adc, band_offset=offset)
          swr = hw.calc_swr(fwd_adc, ref_adc, band_offset=offset)
          #watts = hw.calc_pa_power_watts(fwd_adc)
          #swr = hw.calc_swr(fwd_adc, ref_adc)
          self.pwr_label.config(text=f"Fwd Pwr: {watts:.2f} W")
          self.swr_label.config(
              text=f"SWR: {swr:.2f} : 1",
              fg="#cc2222" if swr > 2.5 else "#0d47a1",
          )
        else:
          self.pwr_label.config(text="Fwd Pwr: 0.00 W (ADC 0)")
          self.swr_label.config(text="SWR: -- : 1", fg="#0d47a1")
      else:
        self.pwr_label.config(text="Fwd Pwr: -- W")
        self.swr_label.config(text="SWR: -- : 1", fg="#0d47a1")
      self.root.after(200, self._update_tx_meters)
      

    def _build_ui(self):
        # 1. Connection Header
        top = tk.Frame(self.root)
        top.pack(pady=(10, 6))
        self.canvas = tk.Canvas(top, width=36, height=36, highlightthickness=0)
        self.canvas.pack(side=tk.LEFT, padx=(0, 10))
        self.light = self.canvas.create_oval(
            4, 4, 32, 32, fill="#cc3333", outline="#333333", width=2
        )
        self.status_label = tk.Label(
            top, text="Disconnected", font=("Sans", 11, "bold"), width=22, anchor="w"
        )
        self.status_label.pack(side=tk.LEFT)
        self.btn = tk.Button(
            self.root, text="Connect G11", width=16, command=self.toggle_connection
        )
        self.btn.pack(pady=(0, 8))
        ttk.Separator(self.root, orient="horizontal").pack(
            fill="x", padx=20, pady=4
        )

        # 2. VFO Frequency Control
        ff = tk.LabelFrame(self.root, text="VFO Frequency Control", padx=12, pady=6)
        ff.pack(fill="x", padx=20, pady=5)
        self.active_freq_label = tk.Label(
            ff, text="7.074000 MHz", font=("Monospace", 15, "bold"), fg="#1a5fb4"
        )
        self.active_freq_label.pack(pady=(0, 4))

        row = tk.Frame(ff)
        row.pack(pady=3)
        tk.Label(row, text="Freq (MHz):").pack(side=tk.LEFT)
        self.saved_freq = tk.StringVar(value="7.074")
        entry = tk.Entry(
            row, textvariable=self.saved_freq, width=12, font=("Monospace", 11)
        )
        entry.pack(side=tk.LEFT, padx=6)
        entry.bind("<Return>", lambda e: self.apply_frequency())
        self.tune_btn = tk.Button(
            row, text="Set Freq", command=self.apply_frequency, state=tk.DISABLED
        )
        self.tune_btn.pack(side=tk.LEFT)

        pf = tk.Frame(ff)
        pf.pack(pady=(6, 0))
        presets = (
            ("160m", "1.840"),
            ("80m", "3.573"),
            ("40m", "7.074"),
            ("30m", "10.136"),
            ("20m", "14.074"),
            ("15m", "21.074"),
            ("10m", "28.074"),
            ("6m", "50.313"),
        )
        self.preset_buttons = []
        for label, mhz in presets:
            b = tk.Button(
                pf,
                text=label,
                width=4,
                font=("Sans", 8),
                state=tk.DISABLED,
                command=lambda f=mhz: self.select_preset(f),
            )
            b.pack(side=tk.LEFT, padx=1)
            self.preset_buttons.append(b)

        # 2b. Si570 Crystal Frequency Calibration
        cal_frame = tk.LabelFrame(
            self.root, text="Si570 Crystal Calibration (Saved Automatically)", padx=12, pady=5
        )
        cal_frame.pack(fill="x", padx=20, pady=4)
    
        cal_row = tk.Frame(cal_frame)
        cal_row.pack(fill="x")
        tk.Label(cal_row, text="Xtal (Hz):").pack(side=tk.LEFT)
        self.xtal_var = tk.StringVar(value=f"{self.xtal_hz:.1f}")
        xtal_entry = tk.Entry(
            cal_row, textvariable=self.xtal_var, width=13, font=("Monospace", 10)
        )
        xtal_entry.pack(side=tk.LEFT, padx=4)
        xtal_entry.bind("<Return>", lambda e: self.apply_xtal_cal(0))
    
        for delta_lbl, delta_hz in (("-500", -500), ("-50", -50), ("+50", 50), ("+500", 500)):
          tk.Button(
              cal_row,
              text=delta_lbl,
              width=4,
              font=("Sans", 8),
              command=lambda d=delta_hz: self.apply_xtal_cal(d),
          ).pack(side=tk.LEFT, padx=1)
    
        self.ppm_label = tk.Label(
            cal_frame,
            text=self._format_ppm(),
            font=("Sans", 8),
            fg="#555555",
        )
        self.ppm_label.pack(anchor="w", pady=(2, 0))



        # 3. Multiband Filter Relays
        rf_frame = tk.LabelFrame(
            self.root, text="Multiband Filter Relays (B_FILTER)", padx=12, pady=6
        )
        rf_frame.pack(fill="x", padx=20, pady=5)
        self.filter_status = tk.Label(
            rf_frame, text="Active Filter: None", font=("Sans", 9, "bold")
        )
        self.filter_status.pack(pady=(0, 4))
        r1, r2 = tk.Frame(rf_frame), tk.Frame(rf_frame)
        r1.pack(pady=2)
        r2.pack(pady=2)

        self.filter_buttons = []
        for idx, name, _, _ in hw.BAND_FILTERS:
            fb = tk.Button(
                r1 if idx < 4 else r2,
                text=f"F{idx}: {name}",
                width=9,
                font=("Sans", 8),
                state=tk.DISABLED,
                command=lambda i=idx: self.set_band_filter(i),
            )
            fb.pack(side=tk.LEFT, padx=2)
            self.filter_buttons.append(fb)


        # 3b. RX Front-End (Preamp, Attenuator, RX2 Antenna)
        fe_frame = tk.LabelFrame(
            self.root, text="RX Front-End & Antenna", padx=12, pady=5
        )
        fe_frame.pack(fill="x", padx=20, pady=4)        
        
        self.preamp_var = tk.BooleanVar(value=self.saved_preamp)
        self.att_var = tk.BooleanVar(value=self.saved_att)
        self.rx2_var = tk.BooleanVar(value=self.saved_rx2)
    
        tk.Checkbutton(
            fe_frame,
            text="RF Preamp",
            variable=self.preamp_var,
            command=self._on_frontend_change,
        ).pack(side=tk.LEFT, padx=8)
    
        tk.Checkbutton(
            fe_frame,
            text="Attenuator",
            variable=self.att_var,
            command=self._on_frontend_change,
        ).pack(side=tk.LEFT, padx=8)
    
        tk.Checkbutton(
            fe_frame,
            text="RX2 Ant",
            variable=self.rx2_var,
            command=self._on_frontend_change,
        ).pack(side=tk.LEFT, padx=8)


        # 4. StarTech USB Audio Selector
        af = tk.LabelFrame(
            self.root, text="Audio I/Q Output (StarTech 16-bit PCM)", padx=12, pady=6
        )
        af.pack(fill="x", padx=20, pady=5)
        d_row = tk.Frame(af)
        d_row.pack(fill="x", pady=2)
        self.audio_var = tk.StringVar()
        self.audio_combo = ttk.Combobox(
            d_row, textvariable=self.audio_var, state="readonly", width=37
        )
        self.audio_combo.pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            d_row, text="↻", width=3, command=self.refresh_audio_devices
        ).pack(side=tk.LEFT)

        r_row = tk.Frame(af)
        r_row.pack(fill="x", pady=(4, 2))
        tk.Label(r_row, text="Rate:").pack(side=tk.LEFT)
        self.rate_var = tk.StringVar(value="48000")
        ttk.Combobox(
            r_row,
            textvariable=self.rate_var,
            values=("48000", "96000"),
            state="readonly",
            width=7,
        ).pack(side=tk.LEFT, padx=4)
        tk.Label(r_row, text="Tone (Hz):").pack(side=tk.LEFT, padx=(6, 0))
        self.tone_var = tk.StringVar(value="1000")
        tk.Entry(r_row, textvariable=self.tone_var, width=6).pack(
            side=tk.LEFT, padx=4
        )
        tk.Button(
            r_row, text="Audio Test (No TX)", command=self.test_stereo_audio
        ).pack(side=tk.RIGHT)

        self.audio_status = tk.Label(
            af, text="Select USB stereo output", font=("Sans", 9)
        )
        self.audio_status.pack(anchor="w", pady=(2, 0))

        # 5. Micro-Power Transmitter & PTT Control
        tf = tk.LabelFrame(
            self.root, text="Micro-Power TX & PTT (Dummy Load Only!)", padx=12, pady=8
        )
        tf.pack(fill="x", padx=20, pady=5)

        drive_row = tk.Frame(tf)
        drive_row.pack(fill="x", pady=(0, 6))
        tk.Label(drive_row, text="I/Q Drive Level (%):").pack(side=tk.LEFT)
        self.saved_drive = tk.DoubleVar(value=5.0)
        tk.Scale(
            drive_row,
            from_=0,
            to=100,
            orient=tk.HORIZONTAL,
            variable=self.saved_drive,
            length=220,
            resolution=1,
            command=self._on_drive_change,
        ).pack(side=tk.RIGHT)

        ptt_row = tk.Frame(tf)
        ptt_row.pack(fill="x", pady=2)
        self.ptt_btn = tk.Button(
            ptt_row,
            text="KEY TX (1 kHz USB Tone)",
            width=24,
            font=("Sans", 10, "bold"),
            bg="#e0e0e0",
            state=tk.DISABLED,
            command=self.toggle_tx,
        )
        self.ptt_btn.pack(side=tk.LEFT)
        self.tx_badge = tk.Label(
            ptt_row,
            text="RX STANDBY",
            font=("Sans", 10, "bold"),
            fg="#ffffff",
            bg="#555555",
            width=14,
            pady=4,
        )
        self.tx_badge.pack(side=tk.RIGHT)
        
        # 6. TX & RX I/Q Image Null Balance
        iq_frame = tk.LabelFrame(
           self.root, text="I/Q Image Null Balance (Saved Automatically)", padx=10, pady=5
        )
        iq_frame.pack(fill="x", padx=20, pady=4)

        self.tx_gain_var = tk.DoubleVar(value=self.tx_gain)
        self.tx_phase_var = tk.DoubleVar(value=self.tx_phase)
        self.rx_gain_var = tk.DoubleVar(value=self.rx_gain)
        self.rx_phase_var = tk.DoubleVar(value=self.rx_phase)

        sliders = (
           ("TX Gain:", self.tx_gain_var, 0.85, 1.15, 0.002),
           ("TX Phase (°):", self.tx_phase_var, -10.0, 10.0, 0.1),
           ("RX Gain:", self.rx_gain_var, 0.85, 1.15, 0.002),
           ("RX Phase (°):", self.rx_phase_var, -10.0, 10.0, 0.1),
        )
        for lbl, var, lo, hi, res in sliders:
         r = tk.Frame(iq_frame)
         r.pack(fill="x", pady=1)
         tk.Label(r, text=lbl, width=11, anchor="w", font=("Sans", 8)).pack(side=tk.LEFT)
         tk.Scale(
             r,
             from_=lo,
             to=hi,
             resolution=res,
             orient=tk.HORIZONTAL,
             variable=var,
             length=280,
             showvalue=True,
             font=("Sans", 8),
             command=self._on_iq_bal_change,
         ).pack(side=tk.RIGHT)        
        
        # Inside _build_ui(self), under the Micro-Power TX & PTT frame (tf):
        mtr_row = tk.Frame(tf)
        mtr_row.pack(fill="x", pady=(4, 0))
        self.pwr_label = tk.Label(
            mtr_row,
            text="Fwd Pwr: -- W",
            font=("Monospace", 10, "bold"),
            fg="#1b5e20",
        )
        self.pwr_label.pack(side=tk.LEFT, padx=8)
        self.swr_label = tk.Label(
            mtr_row,
            text="SWR: -- : 1",
            font=("Monospace", 10, "bold"),
            fg="#0d47a1",
        )
        self.swr_label.pack(side=tk.RIGHT, padx=8)


    # --- Audio & TX Handlers ---
    def refresh_audio_devices(self):
        self.audio_devices, default_label = self.audio.list_output_devices()
        self.audio_combo["values"] = list(self.audio_devices.keys())
        if default_label:
            self.audio_var.set(default_label)

    def _on_drive_change(self, val):
        self.audio.update_params(drive_pct=float(val))

    def _get_tone_hz(self):
        try:
            return float(self.tone_var.get())
        except ValueError:
            return 1000.0

    def test_stereo_audio(self):
        if self.is_transmitting:
            return
        try:
            dev_idx = self.audio_devices.get(self.audio_var.get())
            fs = int(self.rate_var.get())
            self.audio.start(dev_idx, fs, self._get_tone_hz(), self.drive_var.get())
            self.audio_status.config(
                text=f"Playing 16-bit I/Q @ {fs} Hz (PTT OFF)...", fg="#28a745"
            )
            self.root.after(1500, self._end_audio_test)
        except Exception as e:
            self.audio_status.config(text=f"Audio Err: {e}", fg="#cc3333")

    def _end_audio_test(self):
        if not self.is_transmitting:
            self.audio.stop()
            self.audio_status.config(text="Audio test complete", fg="#333333")

    def toggle_tx(self):
        self.stop_tx() if self.is_transmitting else self.start_tx()

    def start_tx(self):
        if self.device is None:
            return
        try:
            dev_idx = self.audio_devices.get(self.audio_var.get())
            self.audio.start(
                dev_idx,
                int(self.rate_var.get()),
                self._get_tone_hz(),
                self.drive_var.get(),
            )
            time.sleep(0.03)
            hw.set_ptt(self.device, True)
            #probe_pwr_swr(self.device)
            self.is_transmitting = True
            self.ptt_btn.config(text="UNKEY TX (STOP)", bg="#ffcccc")
            self.tx_badge.config(text="ON AIR (TX)", bg="#cc2222")
            self.audio_status.config(text="Transmitting I/Q carrier...", fg="#cc2222")
            self.tx_timeout_id = self.root.after(10000, self.stop_tx)
        except Exception as e:
            self.stop_tx()
            self.audio_status.config(text=f"TX Start Err: {e}", fg="#cc3333")

    def stop_tx(self):
        if self.tx_timeout_id is not None:
            self.root.after_cancel(self.tx_timeout_id)
            self.tx_timeout_id = None
        if self.device is not None:
            try:
                hw.set_ptt(self.device, False)
            except Exception:
                pass
        time.sleep(0.02)
        self.audio.stop()
        self.is_transmitting = False
        self.ptt_btn.config(text="KEY TX (1 kHz USB Tone)", bg="#e0e0e0")
        self.tx_badge.config(text="RX STANDBY", bg="#555555")
        self.audio_status.config(text="TX unkeyed cleanly", fg="#333333")
        self.bridge.stop_tx_bridge()

    # --- Filter, Frequency & USB Handlers ---
    def set_band_filter(self, filter_idx):
        if self.device is None or self.is_transmitting:
            return
        hw.send_hid_cmd(self.device, "B_FILTER", val=filter_idx)
        self.current_filter = filter_idx
        idx_name = 1
        band_name = hw.BAND_FILTERS[filter_idx][idx_name]
        self.filter_status.config(
            text=f"Active Filter: F{filter_idx} ({band_name})", fg="#28a745"
        )
        for i, btn in enumerate(self.filter_buttons):
            btn.config(relief=tk.SUNKEN if i == filter_idx else tk.RAISED)

    def select_preset(self, mhz_str):
        self.freq_var.set(mhz_str)
        self.apply_frequency()

    def was_apply_frequency(self):
        if self.device is None or self.is_transmitting:
            return
        try:
            rf_hz = int(round(float(self.freq_var.get()) * 1e6))
            target_filt, _ = hw.get_filter_for_freq(rf_hz)
            if target_filt != self.current_filter:
                self.set_band_filter(target_filt)
                time.sleep(0.01)
            lo_hz, regs = hw.calc_si570_registers(rf_hz, self.xtal_hz)
            is_smooth = (
                self.last_full_tune_hz > 0
                and abs(rf_hz - self.last_full_tune_hz) / self.last_full_tune_hz
                < 0.005
            )
            cmd = "SMOOTH" if is_smooth else "SET_FREQ"
            if not is_smooth:
                self.last_full_tune_hz = rf_hz
            hw.send_hid_cmd(self.device, cmd, lo_hz=lo_hz, regs=regs)
            if cmd == "SET_FREQ":
                self.root.after(
                    130,
                    lambda h=lo_hz, r=regs: hw.send_hid_cmd(
                        self.device, "SMOOTH", lo_hz=h, regs=r
                    ),
                )
            self.active_freq_label.config(text=f"{rf_hz / 1e6:.6f} MHz")
        except Exception as e:
            self.status_label.config(text=f"Err: {e}")
            
    def apply_frequency(self):
      if self.device is None or self.is_transmitting:
        return
      try:
        rf_hz = int(round(float(self.freq_var.get()) * 1e6))
        target_filt, _ = hw.get_filter_for_freq(rf_hz)
        if target_filt != self.current_filter:
          self.set_band_filter(target_filt)
          time.sleep(0.06)
        lo_hz, regs = hw.calc_si570_registers(rf_hz, self.xtal_hz)
        hw.send_hid_cmd(self.device, "SET_FREQ", lo_hz=lo_hz, regs=regs)
        self.active_freq_label.config(text=f"{rf_hz / 1e6:.6f} MHz")
      except Exception as e:
        self.status_label.config(text=f"Err: {e}")
        

    def toggle_connection(self):
        if not self.monitoring:
            self.monitoring = True
            self.btn.config(text="Disconnect")
            self.check_usb()
        else:
            self.monitoring = False
            self.disconnect_device()
            self.btn.config(text="Connect G11")
            self.set_indicator(False, "Disconnected")

    def check_usb(self):
        if not self.monitoring:
            return
        found = hw.is_g11_present()
        if found and self.device is None:
            try:
                self.device = hw.open_g11()
                self.reader = hw.G11ReaderThread(self.device)
                self.reader.start()
                self.set_indicator(True, "G11 Connected")
                if not self.initialized:
                    hw.init_g11(self.device)
                    self._on_frontend_change()
                    self.initialized = True
                    self.apply_frequency()
                try:
                    dev_idx = self.audio_devices.get(self.audio_var.get())
                    self.bridge = WSJTXAudioBridge(dev_idx)
                    self.bridge.start_rx()
                    self._on_iq_bal_change()
                    self.audio_status.config(
                        text="WSJT-X RX Waterfall Bridge Active", fg="#28a745"
                    )
                except Exception as e:
                    self.audio_status.config(text=f"RX Bridge Err: {e}", fg="#cc3333")
            except IOError as e:
                self.set_indicator(False, f"USB Error: {e}")
        elif not found:
            if self.device is not None:
                self.disconnect_device()
            self.set_indicator(False, "Waiting for G11 power-on...")
        self.root.after(150, self.check_usb)

    def _keepalive_loop(self):
        if self.device is not None and self.initialized and not self.is_transmitting:
            hw.send_keepalive(self.device)
        self.root.after(1000, self._keepalive_loop)

    def disconnect_device(self):
        if self.is_transmitting:
            self.stop_tx()
        if hasattr(self, "bridge") and self.bridge is not None:
            self.bridge.stop()
            self.bridge = None
        if self.reader is not None:
            self.reader.stop()
            self.reader = None
        if self.device is not None:
            try:
                self.device.close()
            except Exception:
                pass
            self.device = None
        self.initialized = False
        self.last_full_tune_hz = 0
        self.current_filter = -1


    def set_indicator(self, connected, msg):
        self.canvas.itemconfig(
            self.light, fill="#28a745" if connected else "#cc3333"
        )
        self.status_label.config(text=msg)
        state = tk.NORMAL if connected else tk.DISABLED
        self.tune_btn.config(state=state)
        self.ptt_btn.config(state=state)
        for b in self.preset_buttons + self.filter_buttons:
            b.config(state=state)
        #for chk in (self.preamp_chk, self.att_chk, self.rx2_chk):
            #chk.config(state=state)
    def on_close(self):
        self.monitoring = False
        self.disconnect_device()
        self.root.destroy()

    def _cat_set_freq(self, hz):
        self.freq_var.set(f"{hz / 1e6:.6f}")
        self.apply_frequency()


    def _cat_set_ptt(self, ptt_on):
      if ptt_on and not self.is_transmitting:
        if self.device is None:
          return
        try:
          if self.bridge is not None:
            self._on_iq_bal_change()
            self.bridge.start_tx_bridge(drive_pct=self.drive_var.get())
          time.sleep(0.03)
          hw.set_ptt(self.device, True)
          self.is_transmitting = True
          self.tx_badge.config(text="WSJT-X TX", bg="#cc2222")
          # 20-second safety watchdog for 15s FT8 transmissions
          self.tx_timeout_id = self.root.after(20000, self.stop_tx)
        except Exception as e:
          self.stop_tx()
          self.audio_status.config(text=f"WSJT-X TX Err: {e}", fg="#cc3333")
      elif not ptt_on and self.is_transmitting:
        if self.bridge is not None:
          self.bridge.stop_tx_bridge()
        self.stop_tx()

    def _load_config(self):
      try:
        with open(CONFIG_PATH, "r") as f:
          cfg = json.load(f)
        self.xtal_hz = float(cfg.get("xtal_hz", 114285000.0))
        self.saved_drive = float(cfg.get("drive_pct", 15.0))
        self.saved_freq = str(cfg.get("freq_mhz", "14.074"))
        self.rx_gain = float(cfg.get("rx_gain", 1.0))
        self.rx_phase = float(cfg.get("rx_phase", 0.0))
        self.tx_gain = float(cfg.get("tx_gain", 1.0))
        self.tx_phase = float(cfg.get("tx_phase", 0.0))
        self.saved_preamp = bool(cfg.get("preamp_on", False))
        self.saved_att = bool(cfg.get("att_on", False))
        self.saved_rx2 = bool(cfg.get("rx2_on", False))
      except Exception:
        self.xtal_hz = 114285000.0
        self.saved_drive = 15.0
        self.saved_freq = "14.074"
        self.rx_gain = 1.0
        self.rx_phase = 0.0
        self.tx_gain = 1.0
        self.tx_phase = 0.0
        self.saved_preamp = False
        self.saved_att = False
        self.saved_rx2 = False

    def _save_config(self):
      try:
        cfg = {
            "xtal_hz": float(self.xtal_hz),
            "drive_pct": float(self.drive_var.get()),
            "freq_mhz": str(self.freq_var.get()),
            "rx_gain": float(self.rx_gain_var.get()),
            "rx_phase": float(self.rx_phase_var.get()),
            "tx_gain": float(self.tx_gain_var.get()),
            "tx_phase": float(self.tx_phase_var.get()),
            "preamp_on": bool(self.preamp_var.get()),
            "att_on": bool(self.att_var.get()),
            "rx2_on": bool(self.rx2_var.get()),
        }
        with open(CONFIG_PATH, "w") as f:
          json.dump(cfg, f, indent=2)
      except Exception as e:
        print(f"Config save err: {e}")

    def _on_frontend_change(self):
      if self.device is not None:
        hw.set_preamp(self.device, self.preamp_var.get())
        hw.set_attenuator(self.device, self.att_var.get())
        hw.set_rx_antenna(self.device, self.rx2_var.get())
      self._save_config()

    

    def _format_ppm(self):
      ppm = ((self.xtal_hz - 114285000.0) / 114285000.0) * 1e6
      return f"Offset from nominal 114.285 MHz: {ppm:+.2f} ppm"

    def apply_xtal_cal(self, delta_xtal_hz=0.0):
      try:
        base = float(self.xtal_var.get())
        self.xtal_hz = base + float(delta_xtal_hz)
        self.xtal_var.set(f"{self.xtal_hz:.1f}")
        self.ppm_label.config(text=self._format_ppm())
        self._save_config()
        self.apply_frequency()
      except ValueError:
        self.status_label.config(text="Invalid Xtal Hz")

    def _on_iq_bal_change(self, _val=None):
      if hasattr(self, "bridge") and self.bridge is not None:
        self.bridge.tx_gain = float(self.tx_gain_var.get())
        self.bridge.tx_phase_deg = float(self.tx_phase_var.get())
        self.bridge.rx_gain = float(self.rx_gain_var.get())
        self.bridge.rx_phase_deg = float(self.rx_phase_var.get())
      self._save_config()

if __name__ == "__main__":
    root = tk.Tk()
    GenesisG11App(root)
    root.mainloop()




