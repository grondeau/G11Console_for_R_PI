import json
import os
import psutil
import time
import tkinter as tk
from tkinter import ttk
import numpy as np
from g11_audio import (
    IQAudioEngine,
    IambicKeyer,
    RXMonitorLoopback,
    WSJTXAudioBridge,
    ensure_virtual_sinks,
)
from g11_cat import HamlibCATServer
import g11_hw as hw


CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "g11_config.json"
)


class GenesisG11App:

    def __init__(self, root):
        self.root = root
        self.root.title("Genesis G11 Control")
        self.root.geometry("500x750")
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.device = None
        self.monitoring = True
        self.initialized = False
        self.current_filter = -1
        self.reader = None
        self.bridge = None

        self.audio = IQAudioEngine()
        self.rx_monitor = RXMonitorLoopback()
        self.audio_devices = {}
        self.is_transmitting = False
        self.tx_timeout_id = None
        self.setup_win = None
        self.filter_status = None
        self.filter_buttons = []

        # 1. Load saved config and create all Tk variables FIRST
        self._load_config()
        self._init_vars()

        # 2. Now build the main UI (so every slider/checkbox binds to its real Tk var!)
        ensure_virtual_sinks()
        self._build_main_ui()
        try:
            from gpiozero import Button
            self.gpio_ptt = Button(22, pull_up=True, bounce_time=0.02)
            self.gpio_ptt.when_pressed = lambda: self.root.after(0, self._on_gpio_ptt_press)
            self.gpio_ptt.when_released = lambda: self.root.after(0, self._on_gpio_ptt_release)

            self.cw_keyer = IambicKeyer(
                dit_pin=17,
                dah_pin=27,
                wpm=20,
                mode_b=True,
                on_key_change=self._on_cw_key_edge,
                on_ptt_change=lambda st: self.root.after(0, lambda: self._on_cw_breakin(st)),
                hang_ms=250,
            )
            self.cw_keyer.start()

        except Exception as e:
            print(f"GPIO init warning: {e}")
            self.cw_keyer = None
        
        self.refresh_audio_devices()
        self.set_mode(self.mode_var.get())
        self.rx_monitor.volume_pct = int(self.mon_vol_var.get())
        self.rx_monitor.start()

        self.btn.config(text="Disconnect")

        # 3. Start CAT server, USB check, and background UI timers LAST
        self.cat_server = HamlibCATServer(
            port=4532,
            on_freq=lambda hz: self.root.after(0, self._cat_set_freq, hz),
            on_ptt=lambda on: self.root.after(0, self._cat_set_ptt, on),
            on_mode=lambda m: self.root.after(0, self.set_mode, m),
            get_freq=lambda: int(round(float(self.freq_var.get()) * 1e6)),
            get_ptt=lambda: self.is_transmitting,
            get_mode=lambda: self.mode_var.get(),
        )
        self.cat_server.start()
        self.check_usb()
        #self._keepalive_loop()
        self._update_tx_meters()
        self._update_panadapter()

    def _init_vars(self):
        """Initializes all Tk variables so main and Cal/Setup windows share state."""
        self.freq_var = tk.StringVar(value=self.saved_freq)
        self.xtal_var = tk.StringVar(value=f"{self.xtal_hz:.1f}")

        self.afamp_var = tk.BooleanVar(value=self.saved_afamp)
        self.preamp_var = tk.BooleanVar(value=self.saved_preamp)
        self.att_var = tk.BooleanVar(value=self.saved_att)
        self.rx2_var = tk.BooleanVar(value=self.saved_rx2)

        #self.audio_var = tk.StringVar(value=self.saved_audio_device)
        self.audio_var = tk.StringVar(value=getattr(self, "saved_audio_device", ""))
        self.rate_var = tk.StringVar(value="48000")
        self.tone_var = tk.StringVar(value="1000")
        
        # Operating Mode & Pi Headphone Monitor
        self.mode_var = tk.StringVar(value=self.saved_mode)
        self.mon_enabled_var = tk.BooleanVar(value=self.saved_mon_enabled)
        self.mon_vol_var = tk.DoubleVar(value=self.saved_mon_vol)

        # Separate Tune Tone Drive vs. WSJT-X / Digital TX Gain
        self.tune_drive_var = tk.DoubleVar(value=self.saved_tune_drive)
        self.dig_drive_var = tk.DoubleVar(value=self.saved_dig_drive)
        self.rx_audio_gain_var = tk.DoubleVar(value=5.0)
        
        #  voice gain settings
        self.mic_gain_var = tk.DoubleVar(value=getattr(self, "saved_mic_gain", 1.5))
        self.voice_drive_var = tk.DoubleVar(value=getattr(self, "saved_voice_drive", 35.0))
        self.mic_ptt_enabled_var = tk.BooleanVar(value=getattr(self, "saved_mic_ptt", False))
        self.cw_wpm_var = tk.IntVar(value=getattr(self, "saved_cw_wpm", 20))

        # I/Q Balance
        self.tx_gain_var = tk.DoubleVar(value=self.tx_gain)
        self.tx_phase_var = tk.DoubleVar(value=self.tx_phase)
        self.rx_gain_var = tk.DoubleVar(value=self.rx_gain)
        self.rx_phase_var = tk.DoubleVar(value=self.rx_phase)
        
        # RX Audio Passband Filter State
        self.rx_filt_enabled_var = tk.BooleanVar(value=self.saved_filt_enabled)
        self.rx_filt_low_var = tk.IntVar(value=self.saved_filt_low)
        self.rx_filt_high_var = tk.IntVar(value=self.saved_filt_high)
        self.rx_filt_preset_var = tk.StringVar(value=self.saved_filt_preset)

        # Per-Band Power Calibration UI state
        self.cal_band_var = tk.StringVar(value="F2: 60/40m")
        self.cal_offset_var = tk.StringVar(
            value=f"{self.band_power_offsets.get(2, 2.21):.2f}"
        )

    # --- Main Operating UI ---
    def _build_main_ui(self):
        # 1. Connection Header & Cal/Setup Button
        top = tk.Frame(self.root)
        top.pack(fill="x", padx=18, pady=(5, 3))

        self.canvas = tk.Canvas(top, width=32, height=32, highlightthickness=0)
        self.canvas.pack(side=tk.LEFT, padx=(0, 8))
        self.light = self.canvas.create_oval(
            3, 3, 29, 29, fill="#cc3333", outline="#333333", width=2
        )
        self.status_label = tk.Label(
            top, text="Disconnected", font=("Sans", 10, "bold"), anchor="w"
        )
        self.status_label.pack(side=tk.LEFT, fill="x", expand=True)

        self.setup_btn = tk.Button(
            top, text="Cal / Setup", width=11, command=self.open_setup_window
        )
        self.setup_btn.pack(side=tk.RIGHT, padx=(4, 0))

        self.btn = tk.Button(
            top, text="Connect G11", width=11, command=self.toggle_connection
        )
        self.btn.pack(side=tk.RIGHT)

        ttk.Separator(self.root, orient="horizontal").pack(fill="x", padx=18, pady=2)

        # 2. VFO Frequency Control & 2x4 Band Presets (including 6m)
        ff = tk.LabelFrame(self.root, text="VFO Frequency Control", padx=12, pady=2)
        ff.pack(fill="x", padx=18, pady=2)

        self.active_freq_label = tk.Label(
            ff,
            text=f"{float(self.saved_freq):.6f} MHz",
            font=("Monospace", 14, "bold"),
            fg="#1a5fb4",
        )
        
        #self.active_freq_label.pack(pady=(0, 4))
        self.active_freq_label.pack(pady=(0,2))#, side=tk.LEFT)

        row = tk.Frame(ff)
        row.pack(pady=1)
        tk.Label(row, text="Freq (MHz):").pack(side=tk.LEFT)
        entry = tk.Entry(
            row, textvariable=self.freq_var, width=10, font=("Monospace", 11)
        )
        entry.pack(side=tk.LEFT, padx=6)
        entry.bind("<Return>", lambda e: self.apply_frequency())
        
        self.tune_btn = tk.Button(
            row, text="Set Freq", command=self.apply_frequency, state=tk.DISABLED
        )
        self.tune_btn.pack(side=tk.LEFT)

        # Compact 2x2 Mode Grid (USB/LSB top, AM/CW bottom)
        mode_grid = tk.Frame(row)
        mode_grid.pack(side=tk.LEFT, padx=(10, 2))

        self.usb_btn = tk.Button(
            mode_grid,
            text="USB",
            width=4,
            pady=0,
            font=("Sans", 8, "bold"),
            command=lambda: self.set_mode("USB"),
        )
        self.usb_btn.grid(row=0, column=0, padx=1, pady=1)

        self.lsb_btn = tk.Button(
            mode_grid,
            text="LSB",
            width=4,
            pady=0,
            font=("Sans", 8, "bold"),
            command=lambda: self.set_mode("LSB"),
        )
        self.lsb_btn.grid(row=0, column=1, padx=1, pady=1)

        self.am_btn = tk.Button(
            mode_grid,
            text="AM",
            width=4,
            pady=0,
            font=("Sans", 8, "bold"),
            command=lambda: self.set_mode("AM"),
        )
        self.am_btn.grid(row=1, column=0, padx=1, pady=1)

        self.cw_btn = tk.Button(
            mode_grid,
            text="CW",
            width=4,
            pady=0,
            font=("Sans", 8, "bold"),
            command=lambda: self.set_mode("CW"),
        )
        self.cw_btn.grid(row=1, column=1, padx=1, pady=1)

        self._update_mode_ui()

        pf1, pf2 = tk.Frame(ff), tk.Frame(ff)
        pf1.pack(pady=(2, 1))
        pf2.pack(pady=(1, 0))
        presets = (
            ("160m", "1.840"),
            ("80m", "3.573"),
            ("40m", "7.074"),
            ("30m", "10.136"),
            ("20m", "14.074"),
            ("17m", "18.100"),
            ("15m", "21.074"),
            ("12m", "24.915"),
            ("10m", "28.074"),
            ("6m", "50.313"),
        )
        self.preset_buttons = []
        for idx, (label, mhz) in enumerate(presets):
            b = tk.Button(
                pf1 if idx < 5 else pf2,
                text=label,
                width=7,
                font=("Sans", 8, "bold"),
                state=tk.DISABLED,
                command=lambda f=mhz: self.select_preset(f),
            )
            b.pack(side=tk.LEFT, padx=3)
            self.preset_buttons.append(b)
            
        self.filter_buttons = []    
        
        # 3. RX Front End and Audio Passband Filters (CW / SSB / Digital)
        af_frame = tk.LabelFrame(
            self.root, text="RX Front-End and Audio Passband Filters", padx=12, pady=2
        )
        af_frame.pack(fill="x", padx=18)

        r1, r2 = tk.Frame(af_frame), tk.Frame(af_frame)
        r1.pack(pady=1)
        r2.pack(pady=1)

        fe_row = tk.Frame(af_frame)
        fe_row.pack(pady=(2, 0))
        
        self.afamp_chk = tk.Checkbutton(
            fe_row,
            text="AF amp",
            variable=self.afamp_var,
            command=self._on_frontend_change,
        )
        self.afamp_chk.pack(side=tk.LEFT, padx=10)
        
        self.preamp_chk = tk.Checkbutton(
            fe_row,
            text="RF Preamp",
            variable=self.preamp_var,
            command=self._on_frontend_change,
        )
        self.preamp_chk.pack(side=tk.LEFT, padx=10)

        self.att_chk = tk.Checkbutton(
            fe_row,
            text="Atten",
            variable=self.att_var,
            command=self._on_frontend_change,
        )
        self.att_chk.pack(side=tk.LEFT, padx=10)

        self.rx2_chk = tk.Checkbutton(
            fe_row,
            text="RX2 Ant",
            variable=self.rx2_var,
            command=self._on_frontend_change,
        )
        self.rx2_chk.pack(side=tk.LEFT, padx=10)
        
        af_presets_row = tk.Frame(af_frame)
        af_presets_row.pack(pady=(0, 2))

        self.af_presets = (
            ("Dig 3.5k", 100, 3600),
            ("SSB 2.4k", 300, 2700),
            ("SSB 1.8k", 400, 2200),
            ("CW 500Hz", 400, 900),
            ("CW 250Hz", 525, 775),
            ("AM 4.2k" , 30, 4200),
        )
        self.af_preset_buttons = {}
        for label, low_hz, high_hz in self.af_presets:
            b = tk.Button(
                af_presets_row,
                text=label,
                width=6,
                font=("Sans", 8, "bold"),
                command=lambda l=label, lo=low_hz, hi=high_hz: self._select_rx_filter_preset(l, lo, hi),
            )
            b.pack(side=tk.LEFT, padx=2)
            self.af_preset_buttons[label] = b

        af_tune_row = tk.Frame(af_frame)
        af_tune_row.pack(pady=(2, 0))

        self.af_enable_chk = tk.Checkbutton(
            af_tune_row,
            text="Active",
            variable=self.rx_filt_enabled_var,
            command=self._apply_rx_filter,
        )
        self.af_enable_chk.pack(side=tk.LEFT, padx=(0, 8))

        tk.Label(af_tune_row, text="Low (Hz):", font=("Sans", 8)).pack(side=tk.LEFT)
        self.af_low_spin = tk.Spinbox(
            af_tune_row,
            from_=50,
            to=4000,
            increment=25,
            width=5,
            textvariable=self.rx_filt_low_var,
            command=self._on_rx_filter_manual,
        )
        self.af_low_spin.pack(side=tk.LEFT, padx=(2, 8))
        self.af_low_spin.bind("<Return>", lambda e: self._on_rx_filter_manual())

        tk.Label(af_tune_row, text="High (Hz):", font=("Sans", 8)).pack(side=tk.LEFT)
        self.af_high_spin = tk.Spinbox(
            af_tune_row,
            from_=150,
            to=6000,
            increment=25,
            width=5,
            textvariable=self.rx_filt_high_var,
            command=self._on_rx_filter_manual,
        )
        self.af_high_spin.pack(side=tk.LEFT, padx=2)
        self.af_high_spin.bind("<Return>", lambda e: self._on_rx_filter_manual())

        self._update_rx_filter_ui()
 
        # 4. Split Row: Audio & Drive Levels (Left) + Pi System Monitor (Right)
        mid_container = tk.Frame(self.root)
        mid_container.pack(fill="x", padx=18, pady=1)

        # --- LEFT BLOCK: Audio & Drive Levels ---
        gain_frame = tk.LabelFrame(
            mid_container, text="Audio & Drive Levels", padx=8, pady=1
        )
        gain_frame.pack(side=tk.LEFT, fill="both", expand=True, padx=(0, 2))

        # Row 1: Digital TX Gain + Compact Tune % Spinbox
        tx_row = tk.Frame(gain_frame)
        tx_row.pack(fill="x", pady=0)
        tk.Label(tx_row, text="Dig TX (%):", width=10, anchor="w").pack(side=tk.LEFT)

        tk.Label(tx_row, text="Tune:").pack(side=tk.LEFT, padx=(2, 2))
        self.tune_pct_spin = tk.Spinbox(
            tx_row,
            from_=1,
            to=100,
            width=3,
            textvariable=self.tune_drive_var,
            command=self._save_config,
        )
        self.tune_pct_spin.pack(side=tk.LEFT)
        self.tune_pct_spin.bind("<Return>", lambda _e: self._save_config())
        self.tune_pct_spin.bind("<FocusOut>", lambda _e: self._save_config())

        tk.Scale(
            tx_row,
            from_=0,
            to=100,
            orient=tk.HORIZONTAL,
            variable=self.dig_drive_var,
            length=130,
            resolution=1,
            command=self._on_dig_drive_change,
        ).pack(side=tk.RIGHT)

        # Row 2: RX Audio Gain + Live ADC Meter
        rx_row = tk.Frame(gain_frame)
        rx_row.pack(fill="x", pady=1)
        tk.Label(rx_row, text="RX Gain (x):", width=10, anchor="w").pack(side=tk.LEFT)
        self.adc_meter_lbl = tk.Label(
            rx_row, text="ADC: -- dBFS", width=13, anchor="e", fg="#2e7d32"
        )
        self.adc_meter_lbl.pack(side=tk.LEFT, padx=(2, 0))
        tk.Scale(
            rx_row,
            from_=0.1,
            to=20.0,
            orient=tk.HORIZONTAL,
            variable=self.rx_audio_gain_var,
            length=130,
            resolution=0.1,
            command=self._on_rx_gain_change,
        ).pack(side=tk.RIGHT)

        # Row 2.5: SSB Voice Drive (%) + Mic Gain (x) Spinbox + Hardware PTT Checkbox
        voice_row = tk.Frame(gain_frame)
        voice_row.pack(fill="x", pady=1)
        tk.Label(voice_row, text="Voice (%):", width=10, anchor="w").pack(side=tk.LEFT)

        tk.Label(voice_row, text="Mic:").pack(side=tk.LEFT, padx=(2, 2))
        self.mic_gain_spin = tk.Spinbox(
            voice_row,
            from_=0.5,
            to=5.0,
            increment=0.1,
            width=4,
            textvariable=self.mic_gain_var,
            command=self._on_mic_gain_change,
        )
        self.mic_gain_spin.pack(side=tk.LEFT)
        self.mic_gain_spin.bind("<Return>", lambda _e: self._on_mic_gain_change())
        self.mic_gain_spin.bind("<FocusOut>", lambda _e: self._on_mic_gain_change())

        self.mic_ptt_chk = tk.Checkbutton(
            voice_row,
            text="PTT",
            variable=self.mic_ptt_enabled_var,
            command=self._on_mic_ptt_toggle,
        )
        self.mic_ptt_chk.pack(side=tk.LEFT, padx=(4, 0))

        tk.Scale(
            voice_row,
            from_=0,
            to=100,
            orient=tk.HORIZONTAL,
            variable=self.voice_drive_var,
            length=130,
            resolution=1,
            command=self._on_voice_drive_change,
        ).pack(side=tk.RIGHT)

        # Row 3: Pi Headphone Monitor Volume + CW WPM Spinbox
        ph_row = tk.Frame(gain_frame)
        ph_row.pack(fill="x", pady=1)       
        tk.Label(ph_row, text="Keyer WPM:").pack(side=tk.LEFT, padx=(2, 2))
        self.wpm_spin = tk.Spinbox(
            ph_row,
            from_=8,
            to=45,
            width=3,
            textvariable=self.cw_wpm_var,
            command=self._on_wpm_change,
        )
        self.wpm_spin.pack(side=tk.LEFT)
        self.wpm_spin.bind("<Return>", lambda _e: self._on_wpm_change())
        self.wpm_spin.bind("<FocusOut>", lambda _e: self._on_wpm_change())

        tk.Scale(
            ph_row,
            from_=0,
            to=100,
            orient=tk.HORIZONTAL,
            variable=self.mon_vol_var,
            length=130,
            resolution=1,
            command=self._on_monitor_vol_change,
        ).pack(side=tk.RIGHT)
        

        tk.Label(
            ph_row,
            text="Volume:",
            width=10,
            anchor="w",
        ).pack(side=tk.RIGHT)

        # --- RIGHT BLOCK: Raspberry Pi Telemetry ---
        sys_frame = tk.LabelFrame(
            mid_container, text="Pi Status", padx=8, pady=2
        )
        sys_frame.pack(side=tk.RIGHT, fill="both", padx=(4, 0))

        # CPU Usage Row
        tk.Label(sys_frame, text="CPU Load:", font=("TkDefaultFont", 8)).pack(
            anchor="w", pady=(2, 0)
        )
        self.cpu_lbl = tk.Label(
            sys_frame,
            text="-- %",
            font=("TkDefaultFont", 11, "bold"),
            fg="#2e7d32",
            width=8,
            anchor="w",
        )
        self.cpu_lbl.pack(anchor="w", pady=(0, 4))

        # CPU Temp Row
        tk.Label(sys_frame, text="Core Temp:", font=("TkDefaultFont", 8)).pack(
            anchor="w"
        )
        self.temp_lbl = tk.Label(
            sys_frame,
            text="--.- °C",
            font=("TkDefaultFont", 11, "bold"),
            fg="#2e7d32",
            width=8,
            anchor="w",
        )
        self.temp_lbl.pack(anchor="w")

        # Start the non-blocking telemetry loop
        self._update_pi_stats()        

        # 5. Micro-Power Transmitter, PTT & Bridge Status
        tf = tk.LabelFrame(
            self.root, text="TX Control & Bridge Status", padx=12, pady=1
        )
        tf.pack(fill="x", padx=18, pady=1)

        ptt_row = tk.Frame(tf)
        ptt_row.pack(fill="x", pady=1)
        self.ptt_btn = tk.Button(
            ptt_row,
            text="KEY TX (Tune Tone)",
            width=22,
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

        # TX Forward / Reflected / SWR Readout
        meter_row = tk.Frame(tf)
        meter_row.pack(fill="x", pady=(2, 2))
        self.pwr_label = tk.Label(meter_row, text="FWD: -- W", font=("Monospace", 9))
        self.pwr_label.pack(side=tk.LEFT, padx=(0, 12))
        self.swr_label = tk.Label(meter_row, text="SWR: --", font=("Monospace", 9))
        self.swr_label.pack(side=tk.LEFT, padx=(0,12))

        self.audio_status = tk.Label(
            tf, text="Audio Bridge: Idle", font=("Sans", 9), fg="#555555", anchor="w"
        )
        self.audio_status.pack(fill="x", pady=(1, 0))
        
        # 6. Wideband 48 kHz I/Q Panadapter & Waterfall
        wf_frame = tk.LabelFrame(
            self.root, text="48 kHz I/Q Panadapter (Click to Tune)", padx=8, pady=2
        )
        wf_frame.pack(fill="x", padx=18, pady=(1, 1))

        self.wf_w = 450
        self.spec_h = 50
        self.wf_h = 60

        self._wf_lut = self._build_waterfall_lut()
        self._wf_tick = 0

        # Top Canvas: Live FFT Spectrum + Frequency Scale + Passband Overlay
        self.spec_canvas = tk.Canvas(
            wf_frame,
            width=self.wf_w,
            height=self.spec_h,
            bg="#0b101a",
            highlightthickness=1,
            highlightbackground="#333333",
            cursor="crosshair",
        )
        self.spec_canvas.pack()

        x_lo = self.wf_w // 2
        self.spec_canvas.create_line(
            x_lo, 0, x_lo, self.spec_h, fill="#4fc3f7", dash=(2, 2)
        )

        for y_grid in (18, 35, 52):
            self.spec_canvas.create_line(
                0, y_grid, self.wf_w, y_grid, fill="#1c2638"
            )
        for khz in (-20, -10, 0, 10, 20):
            xg = int(round(((khz * 1000.0 + 24000.0) / 48000.0) * self.wf_w))
            lbl = "LO" if khz == 0 else f"{khz:+d}k"
            self.spec_canvas.create_text(
                xg, 8, text=lbl, fill="#8fa3bf", font=("Sans", 7)
            )

        self.spec_line = self.spec_canvas.create_line(
            0, self.spec_h - 1, self.wf_w, self.spec_h - 1, fill="#ffd54f", width=1.2
        )

        # Shaded RX passband region + crisp low/high cutoff lines
        self.pb_rect = self.spec_canvas.create_rectangle(
            0, 0, 0, self.spec_h,
            fill="#1a5fb4",
            outline="",
            stipple="gray25",
        )
        self.pb_low_line = self.spec_canvas.create_line(
            0, 0, 0, self.spec_h, fill="#4da3ff", width=1, dash=(3, 2)
        )
        self.pb_high_line = self.spec_canvas.create_line(
            0, 0, 0, self.spec_h, fill="#4da3ff", width=1, dash=(3, 2)
        )
        # Position passband overlay now that all 3 canvas items exist, and keep trace on top
        self._update_passband_overlay()
        self.spec_canvas.tag_raise(self.spec_line)

        # Bottom Canvas: Ring-buffer of 1px-tall PhotoImage strips (zero memory leak)
        self.wf_canvas = tk.Canvas(
            wf_frame,
            width=self.wf_w,
            height=self.wf_h,
            bg="#000018",
            highlightthickness=1,
            highlightbackground="#333333",
            cursor="crosshair",
        )
        self.wf_canvas.pack(pady=(2, 2))

        blank_row = "{" + " ".join(["#000018"] * self.wf_w) + "}"
        self._wf_strips = []
        for y in range(self.wf_h):
            img = tk.PhotoImage(width=self.wf_w, height=1)
            img.put(blank_row)
            item_id = self.wf_canvas.create_image(
                0, y, anchor=tk.NW, image=img, tags="wf_row"
            )
            self._wf_strips.append((img, item_id))

        self.spec_canvas.bind("<Button-1>", self._on_panadapter_click)
        self.wf_canvas.bind("<Button-1>", self._on_panadapter_click)

        ctrl_row = tk.Frame(wf_frame)
        ctrl_row.pack(fill="x")

        self.wf_ref_var = tk.DoubleVar(value=-20.0)
        self.wf_rng_var = tk.DoubleVar(value=55.0)

        tk.Label(ctrl_row, text="Ref (dB):", font=("Sans", 8)).pack(side=tk.LEFT)
        tk.Scale(
            ctrl_row,
            from_=-50,
            to=10,
            resolution=5,
            orient=tk.HORIZONTAL,
            variable=self.wf_ref_var,
            length=115,
            showvalue=True,
            font=("Sans", 7),
        ).pack(side=tk.LEFT, padx=(2, 10))

        tk.Label(ctrl_row, text="Range:", font=("Sans", 8)).pack(side=tk.LEFT)
        tk.Scale(
            ctrl_row,
            from_=20,
            to=100,
            resolution=5,
            orient=tk.HORIZONTAL,
            variable=self.wf_rng_var,
            length=115,
            showvalue=True,
            font=("Sans", 7),
        ).pack(side=tk.LEFT, padx=2)
      
    def _update_passband_overlay(self):
        """Draws the active RX audio passband edges on the spectrum canvas."""
        if not hasattr(self, "spec_canvas") or not hasattr(self, "pb_high_line"):
            return
            
        if not self.rx_filt_enabled_var.get():
            self.spec_canvas.itemconfigure(self.pb_rect, state="hidden")
            self.spec_canvas.itemconfigure(self.pb_low_line, state="hidden")
            self.spec_canvas.itemconfigure(self.pb_high_line, state="hidden")
            return

        try:
            low_hz = float(self.rx_filt_low_var.get())
            high_hz = float(self.rx_filt_high_var.get())
        except (ValueError, tk.TclError):
            return

        fs = 48000.0
        if_hz = self.bridge.if_offset_hz if self.bridge is not None else 5000.0

        # Calculate baseband RF offsets relative to the hardware LO
        if self.mode_var.get() == "LSB":
            f1 = if_hz - high_hz
            f2 = if_hz - low_hz
        elif self.mode_var.get() == "USB":  # USB
            f1 = if_hz + low_hz
            f2 = if_hz + high_hz
        else: #AM
            f1 = if_hz - high_hz
            f2 = if_hz + high_hz
            

        # Map [-24 kHz .. +24 kHz] onto [0 .. self.wf_w]
        x1 = ((f1 + (fs / 2.0)) / fs) * self.wf_w
        x2 = ((f2 + (fs / 2.0)) / fs) * self.wf_w

        x1 = max(0.0, min(float(self.wf_w), x1))
        x2 = max(0.0, min(float(self.wf_w), x2))

        self.spec_canvas.itemconfigure(self.pb_rect, state="normal")
        self.spec_canvas.itemconfigure(self.pb_low_line, state="normal")
        self.spec_canvas.itemconfigure(self.pb_high_line, state="normal")

        self.spec_canvas.coords(self.pb_rect, x1, 0, x2, self.spec_h)
        self.spec_canvas.coords(self.pb_low_line, x1, 0, x1, self.spec_h)
        self.spec_canvas.coords(self.pb_high_line, x2, 0, x2, self.spec_h)
    

    # --- Pop-Out Calibration & Setup Window ---
    def open_setup_window(self):
        if self.setup_win is not None and self.setup_win.winfo_exists():
            self._sync_cal_band_to_active()
            self.setup_win.deiconify()
            self.setup_win.lift()
            self._refresh_filter_ui()
            return

        win = tk.Toplevel(self.root)
        win.title("Genesis G11 — Calibration & Setup")
        win.geometry("460x650")
        win.resizable(False, False)
        win.protocol("WM_DELETE_WINDOW", win.withdraw)
        self.setup_win = win
        
        #A1 band filters
        rf_frame = tk.LabelFrame(
            win, text="Band Filters", padx=12, pady=6
        )
        rf_frame.pack(fill="x", padx=18, pady=4)

        self.filter_status = tk.Label(
            rf_frame, text="Active Filter: None", font=("Sans", 9, "bold")
        )
        self.filter_status.pack(pady=(0, 3))

        r1, r2 = tk.Frame(rf_frame), tk.Frame(rf_frame)
        r1.pack(pady=1)
        r2.pack(pady=1)

        self.filter_buttons.clear()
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
        self._refresh_filter_ui()

        # A. Si570 Crystal Calibration
        cal_frame = tk.LabelFrame(
            win, text="Si570 Crystal Calibration", padx=10, pady=6
        )
        cal_frame.pack(fill="x", padx=14, pady=(10, 5))

        cal_row = tk.Frame(cal_frame)
        cal_row.pack(fill="x")
        tk.Label(cal_row, text="Xtal (Hz):").pack(side=tk.LEFT)
        xtal_entry = tk.Entry(
            cal_row, textvariable=self.xtal_var, width=13, font=("Monospace", 10)
        )
        xtal_entry.pack(side=tk.LEFT, padx=4)
        xtal_entry.bind("<Return>", lambda e: self.apply_xtal_cal(0))

        for delta_lbl, delta_hz in (
            ("-500", -500),
            ("-50", -50),
            ("+50", 50),
            ("+500", 500),
        ):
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
        self.ppm_label.pack(anchor="w", pady=(3, 0))

        # B. Per-Band Power Meter Calibration
        pwr_cal_frame = tk.LabelFrame(
            win, text="Per-Band Forward Power Calibration", padx=10, pady=6
        )
        pwr_cal_frame.pack(fill="x", padx=14, pady=5)

        band_choices = [f"F{idx}: {name}" for idx, name, _, _ in hw.BAND_FILTERS]
        p_row1 = tk.Frame(pwr_cal_frame)
        p_row1.pack(fill="x", pady=2)
        tk.Label(p_row1, text="Band Filter:").pack(side=tk.LEFT)
        band_combo = ttk.Combobox(
            p_row1,
            textvariable=self.cal_band_var,
            values=band_choices,
            state="readonly",
            width=13,
        )
        band_combo.pack(side=tk.LEFT, padx=6)
        band_combo.bind("<<ComboboxSelected>>", lambda e: self._on_cal_band_selected())

        tk.Label(p_row1, text="Offset Factor:").pack(side=tk.LEFT, padx=(8, 4))
        tk.Label(
            p_row1,
            textvariable=self.cal_offset_var,
            font=("Monospace", 10, "bold"),
            fg="#1b5e20",
            width=6,
        ).pack(side=tk.LEFT)

        p_row2 = tk.Frame(pwr_cal_frame)
        p_row2.pack(fill="x", pady=(4, 0))
        tk.Label(p_row2, text="Adjust:", font=("Sans", 8)).pack(side=tk.LEFT, padx=(0, 6))
        for step_lbl, step_val in (
            ("-0.05", -0.05),
            ("-0.01", -0.01),
            ("+0.01", 0.01),
            ("+0.05", 0.05),
        ):
            tk.Button(
                p_row2,
                text=step_lbl,
                width=6,
                font=("Sans", 8),
                command=lambda dv=step_val: self._adjust_band_power_offset(dv),
            ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            p_row2,
            text="Reset",
            width=6,
            font=("Sans", 8),
            command=self._reset_band_power_offset,
        ).pack(side=tk.RIGHT)

        # C. TX & RX I/Q Image Null Balance
        iq_frame = tk.LabelFrame(
            win, text="I/Q Image Null Balance", padx=10, pady=6
        )
        iq_frame.pack(fill="x", padx=14, pady=5)

        sliders = (
            ("TX Gain:", self.tx_gain_var, 0.85, 1.15, 0.002),
            ("TX Phase (°):", self.tx_phase_var, -10.0, 10.0, 0.1),
            ("RX Gain:", self.rx_gain_var, 0.85, 1.15, 0.002),
            ("RX Phase (°):", self.rx_phase_var, -10.0, 10.0, 0.1),
        )
        for lbl, var, lo, hi, res in sliders:
            r = tk.Frame(iq_frame)
            r.pack(fill="x", pady=1)
            tk.Label(r, text=lbl, width=11, anchor="w", font=("Sans", 8)).pack(
                side=tk.LEFT
            )
            tk.Scale(
                r,
                from_=lo,
                to=hi,
                resolution=res,
                orient=tk.HORIZONTAL,
                variable=var,
                length=275,
                showvalue=True,
                font=("Sans", 8),
                command=self._on_iq_bal_change,
            ).pack(side=tk.RIGHT)

        # D. Audio Device, Tune Tone & WSJT-X Gain
        af = tk.LabelFrame(
            win, text="Audio I/Q Device Setup", padx=10, pady=6
        )
        af.pack(fill="x", padx=14, pady=5)

        d_row = tk.Frame(af)
        d_row.pack(fill="x", pady=2)
        self.audio_combo = ttk.Combobox(
            d_row, textvariable=self.audio_var, state="readonly", width=36
        )
        self.audio_combo["values"] = list(self.audio_devices.keys())
        self.audio_combo.pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(
            d_row, text="↻", width=3, command=self.refresh_audio_devices
        ).pack(side=tk.LEFT)
        
        self.audio_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._save_config()
        )
        

        r_row = tk.Frame(af)
        r_row.pack(fill="x", pady=(4, 2))
        tk.Label(r_row, text="Rate:").pack(side=tk.LEFT)
        ttk.Combobox(
            r_row,
            textvariable=self.rate_var,
            values=("48000", "96000"),
            state="readonly",
            width=7,
        ).pack(side=tk.LEFT, padx=4)
        tk.Label(r_row, text="Tune Hz:").pack(side=tk.LEFT, padx=(6, 0))
        tk.Entry(r_row, textvariable=self.tone_var, width=6).pack(side=tk.LEFT, padx=4)
        tk.Button(
            r_row, text="Audio Test (No TX)", command=self.test_stereo_audio
        ).pack(side=tk.RIGHT)

        self._sync_cal_band_to_active()
        
    def _apply_saved_audio_device(self, saved_config):
        saved_dev = saved_config.get("audio_device", "")
        if saved_dev and saved_dev in self.audio_devices:
            self.audio_var.set(saved_dev)
        elif self.audio_devices:
            # Fallback to the first available device if the saved one is unplugged
            first_dev = next(iter(self.audio_devices))
            self.audio_var.set(first_dev)

    def _on_mic_gain_change(self):
        if self.bridge is not None:
            self.bridge.mic_gain = float(self.mic_gain_var.get())
        self._save_config()

    def _on_voice_drive_change(self, _val=None):
        if self.bridge is not None and getattr(self, "_hw_voice_active", False):
            self.bridge.tx_drive_pct = float(self.voice_drive_var.get())
        self._save_config()
    
    def _on_wpm_change(self):
        if getattr(self, "cw_keyer", None) is not None:
            self.cw_keyer.wpm = int(self.cw_wpm_var.get())
        self._save_config()
         
    def _on_rx_gain_change(self, val):
        try:
            gain = float(val)
            if self.bridge is not None:
                self.bridge.rx_audio_gain = self.rx_audio_gain_var.get()
            self._save_config()
        except Exception:
            pass

    def _update_pi_stats(self):
        # 1. Read CPU Usage
        cpu_pct = psutil.cpu_percent(interval=None)
        self.cpu_lbl.config(text=f"{cpu_pct:.0f} %")

        # 2. Read Pi Core Temperature
        try:
            with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
                temp_c = float(f.read().strip()) / 1000.0
            
            # Color-code for thermal safety above the G11 board
            if temp_c >= 75.0:
                temp_color = "#c62828"  # Red warning
            elif temp_c >= 65.0:
                temp_color = "#ef6c00"  # Orange caution
            else:
                temp_color = "#2e7d32"  # Green normal

            self.temp_lbl.config(text=f"{temp_c:.1f} °C", fg=temp_color)
        except FileNotFoundError:
            # Fallback if testing the UI on Windows/macOS
            self.temp_lbl.config(text="N/A", fg="#666666")

        # Repeat every 2000 ms
        self.root.after(2000, self._update_pi_stats)

    # --- Per-Band Power Calibration Helpers ---
    def _get_selected_cal_band_idx(self):
        try:
            prefix = self.cal_band_var.get().split(":")[0]
            return int(prefix.replace("F", ""))
        except Exception:
            return 2

    def _sync_cal_band_to_active(self):
        idx = self.current_filter if self.current_filter >= 0 else 2
        name = hw.BAND_FILTERS[idx][1]
        self.cal_band_var.set(f"F{idx}: {name}")
        offset = self.band_power_offsets.get(
            idx, hw.DEFAULT_BAND_POWER_OFFSETS.get(idx, 2.68)
        )
        self.cal_offset_var.set(f"{offset:.2f}")

    def _on_cal_band_selected(self):
        idx = self._get_selected_cal_band_idx()
        offset = self.band_power_offsets.get(
            idx, hw.DEFAULT_BAND_POWER_OFFSETS.get(idx, 2.68)
        )
        self.cal_offset_var.set(f"{offset:.2f}")

    def _adjust_band_power_offset(self, delta):
        idx = self._get_selected_cal_band_idx()
        cur = self.band_power_offsets.get(
            idx, hw.DEFAULT_BAND_POWER_OFFSETS.get(idx, 2.68)
        )
        new_val = round(max(0.10, min(10.0, cur + delta)), 3)
        self.band_power_offsets[idx] = new_val
        self.cal_offset_var.set(f"{new_val:.2f}")
        self._save_config()

    def _reset_band_power_offset(self):
        idx = self._get_selected_cal_band_idx()
        default_val = hw.DEFAULT_BAND_POWER_OFFSETS.get(idx, 2.68)
        self.band_power_offsets[idx] = default_val
        self.cal_offset_var.set(f"{default_val:.2f}")
        self._save_config()
        
        # --- Panadapter & Waterfall Methods ---
    @staticmethod
    def _build_waterfall_lut():
        """Builds a 256-entry hex RGB palette (dark blue -> cyan -> yellow -> red)."""
        lut = []
        for i in range(256):
            if i < 64:
                r, g, b = 0, 0, 24 + i * 3
            elif i < 128:
                t = i - 64
                r, g, b = 0, t * 4, 216 - t
            elif i < 192:
                t = i - 128
                r, g, b = t * 4, 255, max(0, 152 - t * 2)
            else:
                t = i - 192
                r, g, b = 255, max(0, 255 - t * 4), 0
            lut.append(f"#{r:02x}{g:02x}{b:02x}")
        return lut

    def _update_panadapter(self):
        """Updates spectrum trace (~8 FPS) and scrolls 1px waterfall strip (~2.7 FPS)."""
        if self.bridge is not None and self.bridge.running:
            spec_db = self.bridge.get_spectrum_db(out_bins=self.wf_w)
            if spec_db is not None and len(spec_db) == self.wf_w:
                ref_db = float(self.wf_ref_var.get())
                rng_db = max(10.0, float(self.wf_rng_var.get()))
                floor_db = ref_db - rng_db

                norm = np.clip((spec_db - floor_db) / rng_db, 0.0, 1.0)

                # 1. Update Spectrum Line
                ys = (self.spec_h - 2) - norm * (self.spec_h - 14)
                coords = np.empty(self.wf_w * 2, dtype=np.float64)
                coords[0::2] = np.arange(self.wf_w)
                coords[1::2] = ys
                self.spec_canvas.coords(self.spec_line, *coords.tolist())

                # 2. Recycle bottom 1px PhotoImage strip to top row (zero allocation)
                self._wf_tick = (self._wf_tick + 1) % 3
                if self._wf_tick == 0:
                    color_indices = (norm * 255.0).astype(np.int32)
                    row_str = "{" + " ".join(self._wf_lut[idx] for idx in color_indices) + "}"
                    img, item_id = self._wf_strips.pop()
                    img.put(row_str)
                    self.wf_canvas.move("wf_row", 0, 1)
                    self.wf_canvas.coords(item_id, 0, 0)
                    self._wf_strips.insert(0, (img, item_id))
                    
                # 3. Update Raw ADC Headroom / Clipping Indicator
                if hasattr(self, "adc_meter_lbl") and self.adc_meter_lbl.winfo_exists():
                    pk = self.bridge.adc_peak
                    clipped = self.bridge.adc_clip_hold > 0
                    dbfs = 20.0 * np.log10(max(pk, 1e-6))
                    default_bg = self.root.cget("bg")

                    if clipped:
                        self.adc_meter_lbl.config(
                            text=f"ADC: CLIP! ({dbfs:.1f})", fg="#ffffff", bg="#c62828"
                        )
                    elif dbfs > -6.0:
                        self.adc_meter_lbl.config(
                            text=f"ADC: {dbfs:.1f} dBFS", fg="#ef6c00", bg=default_bg
                        )
                    else:
                        self.adc_meter_lbl.config(
                            text=f"ADC: {dbfs:.1f} dBFS", fg="#2e7d32", bg=default_bg
                        )
    
        self.root.after(120, self._update_panadapter)

        
    # --- TX Meters Loop ---
    def _update_tx_meters(self):
        if self.is_transmitting and self.reader is not None:
            fwd_adc = self.reader.adc_fwd
            ref_adc = self.reader.adc_ref
            if fwd_adc > 0:
                offset = self.band_power_offsets.get(self.current_filter, 2.68)
                watts = hw.calc_pa_power_watts(fwd_adc, band_offset=offset)
                swr = hw.calc_swr(fwd_adc, ref_adc, band_offset=offset)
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

    # --- Audio & TX Handlers ---            
    def refresh_audio_devices(self):
        # Capture whatever is currently loaded from config (or selected in the UI)
        preferred = self.audio_var.get()

        self.audio_devices, default_label = self.audio.list_output_devices()
        if hasattr(self, "audio_combo") and self.audio_combo.winfo_exists():
            self.audio_combo["values"] = list(self.audio_devices.keys())

        # Keep the saved/selected device if it's still plugged in
        if preferred and preferred in self.audio_devices:
            self.audio_var.set(preferred)
        elif default_label:
            self.audio_var.set(default_label)
            
            

    def _on_tune_drive_change(self, val):
        self.audio.update_params(drive_pct=float(val))
        self._save_config()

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
            self.audio.start(
                dev_idx, fs, self._get_tone_hz(), self.tune_drive_var.get()
            )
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
         if_offset = self.bridge.if_offset_hz if self.bridge else 5000.0
         tx_tone_hz = self._get_tone_hz() + if_offset
         self.audio.start(
             dev_idx,
             int(self.rate_var.get()),
             tx_tone_hz,
             self.tune_drive_var.get(),
         )
         time.sleep(0.03)
         if getattr(self, "_unmute_after_id", None) is not None:
            self.root.after_cancel(self._unmute_after_id)
            self._unmute_after_id = None
         self.rx_monitor.set_tx_mute(True)
         hw.set_ptt(self.device, True)
         self.is_transmitting = True
         self.ptt_btn.config(text="UNKEY TX (STOP)", bg="#ffcccc")
         self.tx_badge.config(text="TUNE TX", bg="#cc2222")
         self.audio_status.config(
             text=f"Transmitting tune tone ({self.tune_drive_var.get():.0f}% drive)...",
             fg="#cc2222",
         )
         self.tx_timeout_id = self.root.after(10000, self.stop_tx)
     except Exception as e:
         self.stop_tx()
         self.audio_status.config(text=f"TX Start Err: {e}", fg="#cc3333")    
    
    def start_voice_tx(self):
        if self.device is None or self.is_transmitting:
            return
        try:
            self.is_transmitting = True
            if getattr(self, "_unmute_after_id", None) is not None:
                self.root.after_cancel(self._unmute_after_id)
                self._unmute_after_id = None
            self.rx_monitor.set_tx_mute(True)
            self.ptt_btn.config(text="UNKEY TX (STOP)", bg="#ffcccc")
            self.tx_badge.config(text=f"VOICE TX ({self.mode_var.get()})", bg="#cc2222")
            self.audio_status.config(
                text="Transmitting SSB Voice (CX31993 Mic)...",
                fg="#cc2222",
            )
            self.root.update_idletasks()

            dev_idx = self.audio_devices.get(self.audio_var.get())
            if self.bridge is not None:
                self.bridge.start_tx_bridge(
                    drive_pct=self.voice_drive_var.get(),
                    voice_mode=True,
                    mic_gain=self.mic_gain_var.get(),
                )
            hw.set_ptt(self.device, True)    
            self.tx_timeout_id = self.root.after(180000, self.stop_tx)
        except Exception as e:
            import traceback
            traceback.print_exc()
            self.stop_tx()
            self.audio_status.config(text=f"Voice TX Err: {e}", fg="#cc3333")
            
    def _schedule_rx_unmute(self, delay_ms=250):
        if getattr(self, "_unmute_after_id", None) is not None:
            try:
                self.root.after_cancel(self._unmute_after_id)
            except Exception:
                pass
        self._unmute_after_id = self.root.after(delay_ms, self._do_rx_unmute)

    def _do_rx_unmute(self):
        self._unmute_after_id = None
        if not self.is_transmitting:
            self.rx_monitor.set_tx_mute(False)

    def stop_tx(self):
        self.is_transmitting = False
        if getattr(self, "tx_timeout_id", None) is not None:
            try:
                self.root.after_cancel(self.tx_timeout_id)
            except Exception:
                pass
            self.tx_timeout_id = None
        if self.device is not None:
            try:
                hw.set_ptt(self.device, False)
            except Exception:
                pass
        if self.bridge is not None:
            self.bridge.stop_tx_bridge()
        self._schedule_rx_unmute(250)
        if hasattr(self, "tx_badge"):
            self.tx_badge.config(text="RX STANDBY", bg="#555555")
        if hasattr(self, "ptt_btn"):
            self.ptt_btn.config(text="KEY TX (VOICE / TUNE)", bg="#e0e0e0")
        if hasattr(self, "audio_status"):
            self.audio_status.config(
                text="Audio Bridge Active (RX -> G11_RX)",
                fg="#2e7d32",
            )

    # --- Filter, Frequency & USB Handlers ---
    def _refresh_filter_ui(self):
        if self.filter_status is None or not self.filter_status.winfo_exists():
            return

        btn_state = tk.NORMAL if self.device is not None else tk.DISABLED
        if self.current_filter is not None:
            band_name = hw.BAND_FILTERS[self.current_filter][1]
            self.filter_status.config(
                text=f"Active Filter: F{self.current_filter} ({band_name})",
                fg="#28a745",
            )
        else:
            self.filter_status.config(text="Active Filter: None", fg="black")

        for i, btn in enumerate(self.filter_buttons):
            if btn.winfo_exists():
                btn.config(
                    state=btn_state,
                    relief=tk.SUNKEN if i == self.current_filter else tk.RAISED,
                )

    def set_band_filter(self, filter_idx):
        if self.device is None or self.is_transmitting:
            return
        hw.send_hid_cmd(self.device, "B_FILTER", val=filter_idx)  # AF7NX
        self.current_filter = filter_idx
        self._refresh_filter_ui()
        if self.setup_win is not None and self.setup_win.winfo_exists():
            self._sync_cal_band_to_active()


    def select_preset(self, mhz_str):
        self.freq_var.set(mhz_str)
        self.apply_frequency()

    def _refresh_filter_ui(self):
        if self.filter_status is None or not self.filter_status.winfo_exists():
            return
    
        idx = self.current_filter
        name = next((n for i, n, _, _ in hw.BAND_FILTERS if i == idx), "None")
        self.filter_status.config(
            text=f"Active Filter: F{idx} ({name})" if idx is not None else "Active Filter: None"
        )

        btn_state = tk.NORMAL if self.device is not None else tk.DISABLED
        for i, btn in enumerate(self.filter_buttons):
            if btn.winfo_exists():
                btn.config(
                    state=btn_state,
                    relief=tk.SUNKEN if i == idx else tk.RAISED,
                    bg="#4CAF50" if i == idx else "#d9d9d9",
                )
    
    def apply_frequency(self):
        if self.device is None or self.is_transmitting:
            return
        try:
            rf_hz = int(round(float(self.freq_var.get()) * 1e6))
            target_filt, _ = hw.get_filter_for_freq(rf_hz)
            if target_filt != self.current_filter:
                self.set_band_filter(target_filt)
                time.sleep(0.06)
            if_offset = int(round(getattr(self.bridge, "if_offset_hz", 5000.0)))
            hw_lo_rf_hz = rf_hz - if_offset
            lo_hz, regs = hw.calc_si570_registers(hw_lo_rf_hz, self.xtal_hz)
            hw.send_hid_cmd(self.device, "SET_FREQ", lo_hz=lo_hz, regs=regs)
            self.active_freq_label.config(text=f"{rf_hz / 1e6:.6f} MHz")
            self._save_config()
        except Exception as e:
            print(f"apply_frequency error: {e}")
            self.status_label.config(text=f"Err: {e}")

    def _on_panadapter_click(self, event):
        """Tunes dial VFO so clicked RF signal lands at passband center (+/-1.5 kHz)."""
        if self.device is None or self.is_transmitting:
            return
        try:
            x = max(0, min(self.wf_w - 1, event.x))
            offset_from_lo_hz = ((x / float(self.wf_w)) - 0.5) * 48000.0
            if_offset = float(getattr(self.bridge, "if_offset_hz", 5000.0))
            cur_dial_hz = float(self.freq_var.get()) * 1e6
            cur_hw_lo_hz = cur_dial_hz - if_offset
            clicked_rf_hz = cur_hw_lo_hz + offset_from_lo_hz
            audio_center = -1500.0 if self.mode_var.get() == "LSB" else 1500.0
            new_dial_mhz = (clicked_rf_hz - audio_center) / 1e6
            self.freq_var.set(f"{new_dial_mhz:.6f}")
            self.apply_frequency()
        except Exception as e:
            print(f"_on_panadapter_click error: {e}")
            self.status_label.config(text=f"Tune Err: {e}")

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
                self.reader = hw.G11ReaderThread(self.device, on_hw_ptt=self._on_hw_ptt_event)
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
                    self._apply_rx_filter()
                    self.bridge.start_rx()
                    self.bridge.mode = self.mode_var.get()
                    self._on_iq_bal_change()
                    self.root.after(250, lambda: self.set_mode(self.mode_var.get()))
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
            hw.send_keepalive(self.device, max(0, self.current_filter))
        self.root.after(1000, self._keepalive_loop)

    def disconnect_device(self):
        if self.is_transmitting:
            self.stop_tx()
        if self.bridge is not None:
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
        for chk in (self.preamp_chk, self.att_chk, self.rx2_chk):
            chk.config(state=state)

    def on_close(self):
        self.monitoring = False
        self.rx_monitor.stop()
        self.disconnect_device()
        self.cat_server.stop()
        self.root.destroy()

    def _cat_set_freq(self, hz):
        self.freq_var.set(f"{hz / 1e6:.6f}")
        self.apply_frequency()

    def _cat_set_ptt(self, tx_on):
        if self.device is None:
            return
        tx_state = bool(tx_on)
        if tx_state:
            self.is_transmitting = True
            if getattr(self, "_unmute_after_id", None) is not None:
                self.root.after_cancel(self._unmute_after_id)
                self._unmute_after_id = None
            self.rx_monitor.set_tx_mute(True)
            hw.set_ptt(self.device, True)
            self.tx_badge.config(text="CAT TX ACTIVE", bg="#cc2222")
            if self.bridge is not None:
                self.bridge.start_tx_bridge(
                    drive_pct=self.dig_drive_var.get(),
                    voice_mode=False,
                )
            if getattr(self, "tx_timeout_id", None) is not None:
                self.root.after_cancel(self.tx_timeout_id)
            self.tx_timeout_id = self.root.after(300000, self.stop_tx)
        else:
            self.stop_tx()



    def _on_hw_ptt_event(self, tx_on):
        self.root.after(0, lambda: self._handle_hw_ptt(tx_on))

    def _handle_hw_ptt(self, tx_on):
        if tx_on:
            # Ignore stale TX_ON packets buffered right after unkeying
            if time.time() < getattr(self, "_ptt_cooldown_until", 0.0):
                return
            if not self.is_transmitting:
                self._hw_voice_active = True
                self.start_voice_tx()
        else:
            if getattr(self, "_hw_voice_active", False):
                self._hw_voice_active = False
                self.stop_tx()
                
    def _on_gpio_ptt_press(self):
        self.root.after(0, self._handle_gpio_ptt_press)

    def _handle_gpio_ptt_press(self):
        if self.mode_var.get().upper() in ("USB", "LSB") and self.mic_ptt_enabled_var.get():
            if not self.is_transmitting:
                self._hw_voice_active = True
                self.start_voice_tx()
                self.root.after(25, self._poll_voice_ptt)

    def _on_gpio_ptt_release(self):
        self.root.after(0, self._handle_gpio_ptt_release)

    def _handle_gpio_ptt_release(self):
        if getattr(self, "_hw_voice_active", False):
            self._hw_voice_active = False
            self.stop_tx()

    def _poll_voice_ptt(self):
        if not getattr(self, "_hw_voice_active", False) or not self.is_transmitting:
            return
        if getattr(self, "gpio_ptt", None) is not None and not self.gpio_ptt.is_pressed:
            self._hw_voice_active = False
            self.stop_tx()
            return
        self.root.after(25, self._poll_voice_ptt)


    def _on_cw_key_edge(self, key_down):
        if self.bridge is not None and getattr(self.bridge, "cw_gen", None) is not None:
            self.bridge.cw_gen.key_down = key_down

    def _on_cw_breakin(self, tx_on):
        if self.device is None:
            return
        if tx_on:
            self.is_transmitting = True
            if self.bridge is not None:
                self.bridge.tx_drive_pct = float(self.dig_drive_var.get())
                self.bridge.rx_muted = True
            hw.set_ptt(self.device, True)
            self.tx_badge.config(text="CW QSK TX", bg="#cc2222")
        else:
            hw.set_ptt(self.device, False)
            self.is_transmitting = False
            self.tx_badge.config(text="RX STANDBY", bg="#555555")
            if self.bridge is not None:
                self.root.after(150, lambda: setattr(self.bridge, "rx_muted", False))
             
        # --- Persistence & Calibration Callbacks ---
    def _load_config(self):
        self.band_power_offsets = dict(hw.DEFAULT_BAND_POWER_OFFSETS)
        try:
            with open(CONFIG_PATH, "r") as f:
                cfg = json.load(f)
            self.xtal_hz = float(cfg.get("xtal_hz", 114285000.0))
            self.saved_tune_drive = float(
                cfg.get("tune_drive_pct", cfg.get("drive_pct", 15.0))
            )
            self.saved_dig_drive = float(cfg.get("dig_drive_pct", 100.0))
            self.saved_audio_device = cfg.get("audio_device", "")
            self.saved_freq = str(cfg.get("freq_mhz", "14.074"))
            self.rx_gain = float(cfg.get("rx_gain", 1.0))
            self.rx_phase = float(cfg.get("rx_phase", 0.0))
            self.tx_gain = float(cfg.get("tx_gain", 1.0))
            self.tx_phase = float(cfg.get("tx_phase", 0.0))
            self.saved_afamp = bool(cfg.get("afamp_on", False))
            self.saved_preamp = bool(cfg.get("preamp_on", False))
            self.saved_att = bool(cfg.get("att_on", False))
            self.saved_rx2 = bool(cfg.get("rx2_on", False))
            self.saved_mode = str(cfg.get("mode", "USB"))
            self.saved_mon_enabled = bool(cfg.get("mon_enabled", True))
            self.saved_mon_vol = float(cfg.get("mon_vol", 70.0))
            self.saved_filt_enabled = bool(cfg.get("rx_filt_enabled", True))
            self.saved_filt_low = int(cfg.get("rx_filt_low", 100))
            self.saved_filt_high = int(cfg.get("rx_filt_high", 3200))
            self.saved_filt_preset = str(cfg.get("rx_filt_preset", "Dig 3.1k"))
            self.saved_mic_gain = float(cfg.get("mic_gain", 1.5))
            self.saved_voice_drive = float(cfg.get("voice_drive", 35.0))
            self.saved_cw_wpm = int(cfg.get("cw_wpm", 20))
            self.saved_mic_ptt = bool(cfg.get("mic_ptt_enabled", False))

            #self.audio_var.set(cfg.get("audio_device", ""))
           



            saved_offsets = cfg.get("band_power_offsets", {})
            for k, v in saved_offsets.items():
                self.band_power_offsets[int(k)] = float(v)
        except Exception:
            self.xtal_hz = 114285000.0
            self.saved_tune_drive = 15.0
            self.saved_dig_drive = 100.0
            self.saved_freq = "14.074"
            self.rx_gain = 1.0
            self.rx_phase = 0.0
            self.tx_gain = 1.0
            self.tx_phase = 0.0
            self.saved_afamp = False
            self.saved_preamp = False
            self.saved_att = False
            self.saved_rx2 = False
            self.saved_mode = "USB"
            self.saved_mon_enabled = True
            self.saved_mon_vol = 70.0
            self.saved_filt_enabled = True
            self.saved_filt_low = 100
            self.saved_filt_high = 3200
            self.saved_filt_preset = "Dig 3.1k"

    def _save_config(self):
        try:
            cfg = {
                "xtal_hz": float(self.xtal_hz),
                "tune_drive_pct": float(self.tune_drive_var.get()),
                "dig_drive_pct": float(self.dig_drive_var.get()),
                "mic_gain": self.mic_gain_var.get(),
                "voice_drive": self.voice_drive_var.get(),
                "cw_wpm": self.cw_wpm_var.get(),
                "mic_ptt_enabled": self.mic_ptt_enabled_var.get(),
                "freq_mhz": str(self.freq_var.get()),
                "rx_gain": float(self.rx_gain_var.get()),
                "rx_phase": float(self.rx_phase_var.get()),
                "tx_gain": float(self.tx_gain_var.get()),
                "tx_phase": float(self.tx_phase_var.get()),
                "preamp_on": bool(self.preamp_var.get()),
                "att_on": bool(self.att_var.get()),
                "rx2_on": bool(self.rx2_var.get()),
                "af_on": bool(self.afamp_var.get()),
                "mode": str(self.mode_var.get()),
                "mon_enabled": bool(self.mon_enabled_var.get()),
                "mon_vol": float(self.mon_vol_var.get()),
                "audio_device": self.audio_var.get(),
                "rx_filt_enabled": bool(self.rx_filt_enabled_var.get()),
                "rx_filt_low": int(self.rx_filt_low_var.get()),
                "rx_filt_high": int(self.rx_filt_high_var.get()),
                "rx_filt_preset": str(self.rx_filt_preset_var.get()),
                "band_power_offsets": {
                    str(k): float(v) for k, v in self.band_power_offsets.items()    
                },
            }
            with open(CONFIG_PATH, "w") as f:
                json.dump(cfg, f, indent=2)
        except Exception as e:
            print(f"Config save err: {e}")

    def _on_frontend_change(self):
        if self.device is not None:
            hw.set_afamp(self.device, self.afamp_var.get())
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
            if hasattr(self, "ppm_label") and self.ppm_label.winfo_exists():
                self.ppm_label.config(text=self._format_ppm())
            self._save_config()
            self.apply_frequency()
        except ValueError:
            self.status_label.config(text="Invalid Xtal Hz")

    def _on_iq_bal_change(self, _val=None):
        if self.bridge is not None:
            self.bridge.tx_gain = float(self.tx_gain_var.get())
            self.bridge.tx_phase_deg = float(self.tx_phase_var.get())
            self.bridge.rx_gain = float(self.rx_gain_var.get())
            self.bridge.rx_phase_deg = float(self.rx_phase_var.get())
        self._save_config()
        
    def set_mode(self, mode_str):
        mode = mode_str.upper()
        if mode not in ("USB", "LSB", "AM", "CW"):
            return
        self.mode_var.set(mode)
        if self.bridge is not None:
            self.bridge.mode = mode

        if getattr(self, "cw_keyer", None) is not None:
            if mode == "CW":
                dev_idx = self.audio_devices.get(self.audio_var.get())
                if self.bridge is not None:
                    self.bridge.start_cw_bridge(
                        drive_pct=self.dig_drive_var.get(),
                        tx_dev_idx=dev_idx,
                        pitch_hz=700.0,
                    )
                self.cw_keyer.enabled = True
            else:
                self.cw_keyer.enabled = False
                if self.bridge is not None and not self.is_transmitting:
                    self.bridge.stop_tx_bridge()

        self._update_mode_ui()
        self._save_config()

    def _on_mic_ptt_toggle(self):
        self._sync_keyer_mode()
        self._save_config()

    def _on_dig_drive_change(self, _val=None):
        if self.bridge is not None and self.mode_var.get().upper() == "CW":
            self.bridge.tx_drive_pct = float(self.dig_drive_var.get())
        self._save_config()


    def _sync_keyer_mode(self):
        if self.device is None:
            return
        mode = self.mode_var.get().upper()
        if mode == "CW":
            hw.send_hid_cmd(self.device, "K_MODE  ", val=2)  # Iambic CW paddles
        elif mode in ("USB", "LSB") and self.mic_ptt_enabled_var.get():
            hw.send_hid_cmd(self.device, "K_MODE  ", val=4)  # SSB Phone PTT
        else:
            hw.send_hid_cmd(self.device, "K_MODE  ", val=0)  # Safe lockout (FT8 / idle)

    def _update_mode_ui(self):
        cur = self.mode_var.get().upper()
        for mode_name, btn in (
            ("USB", self.usb_btn),
            ("LSB", self.lsb_btn),
            ("AM", self.am_btn),
            ("CW", self.cw_btn),
        ):
            if cur == mode_name:
                btn.config(bg="#1a5fb4", fg="#ffffff")
            else:
                btn.config(bg="#e0e0e0", fg="#000000")

        if hasattr(self, "pb_rect") and hasattr(self, "spec_canvas"):
            x_lo = self.wf_w // 2
            if cur == "LSB":
                # LSB passband: dial-3kHz .. dial -> +2kHz .. +5kHz above LO
                x0 = int(round(x_lo + (2000.0 / 48000.0) * self.wf_w))
                x1 = int(round(x_lo + (5000.0 / 48000.0) * self.wf_w))
            elif cur == "CW":
                # CW passband: +300Hz .. +1100Hz above dial -> +5.3kHz .. +6.1kHz above LO
                x0 = int(round(x_lo + (5300.0 / 48000.0) * self.wf_w))
                x1 = int(round(x_lo + (6100.0 / 48000.0) * self.wf_w))
            else:
                # USB / AM passband: dial .. dial+3kHz -> +5kHz .. +8kHz above LO
                x0 = int(round(x_lo + (5000.0 / 48000.0) * self.wf_w))
                x1 = int(round(x_lo + (8000.0 / 48000.0) * self.wf_w))
            self.spec_canvas.coords(self.pb_rect, x0, 0, x1, self.spec_h)
        self._update_passband_overlay()

    def _on_monitor_toggle(self):
        if self.mon_enabled_var.get():
            self.rx_monitor.volume_pct = int(self.mon_vol_var.get())
            self.rx_monitor.muted_for_tx = self.is_transmitting
            self.rx_monitor.start()
        else:
            self.rx_monitor.stop()
        self._save_config()

    def _on_monitor_vol_change(self, val):
        self.rx_monitor.set_volume(float(val))
        self._save_config()
        
    def _select_rx_filter_preset(self, label, low_hz, high_hz):
        self.rx_filt_preset_var.set(label)
        self.rx_filt_low_var.set(low_hz)
        self.rx_filt_high_var.set(high_hz)
        self.rx_filt_enabled_var.set(True)
        self._apply_rx_filter()

    def _on_rx_filter_manual(self):
        self.rx_filt_preset_var.set("Custom")
        self._apply_rx_filter()

    def _apply_rx_filter(self):
        try:
            low = int(self.rx_filt_low_var.get())
            high = int(self.rx_filt_high_var.get())
        except (ValueError, tk.TclError):
            return

        # Keep at least 50 Hz passband width
        if high < low + 50:
            high = low + 50
            self.rx_filt_high_var.set(high)

        self._update_rx_filter_ui()
        if self.bridge is not None:
            self.bridge.set_rx_filter(low, high, enabled=self.rx_filt_enabled_var.get())
        self._update_passband_overlay()

    def _update_rx_filter_ui(self):
        active_preset = self.rx_filt_preset_var.get()
        enabled = self.rx_filt_enabled_var.get()
        for label, btn in self.af_preset_buttons.items():
            if enabled and label == active_preset:
                btn.config(bg="#1a5fb4", fg="white", activebackground="#1a5fb4")
            else:
                btn.config(bg="#e0e0e0", fg="black", activebackground="#d0d0d0")
                
    
if __name__ == "__main__":
    root = tk.Tk(className="g11control")
    
    icon_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "G11icon.png"
    )
    if os.path.exists(icon_path):
        icon_img = tk.PhotoImage(file=icon_path)
        root.iconphoto(True, icon_img)
        
    app = GenesisG11App(root)
    root.mainloop()

