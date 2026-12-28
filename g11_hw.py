from datetime import datetime
import glob
import os
import select
import threading
import time

G11_VID = 0xFFFE
G11_PID = 0x1971
SI570_I2C_ADDR = 0xAA
VERBOSE_USB = False  # Set True to log routine USB IN/OUT and PWR_SWR packets


_usb_lock = threading.Lock()


def _ts():
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def find_g11_hidraw():
    """Finds /dev/hidrawX matching FFFE:1971 without detaching kernel usbhid."""
    for uevent in glob.glob("/sys/class/hidraw/hidraw*/device/uevent"):
        try:
            with open(uevent, "r") as f:
                txt = f.read().upper()
            if "0000FFFE:00001971" in txt:
                dev_name = os.path.basename(os.path.dirname(os.path.dirname(uevent)))
                return f"/dev/{dev_name}"
        except Exception:
            pass
    return None


def is_g11_present():
    return find_g11_hidraw() is not None


class HidrawDevice:
    """Native Linux /dev/hidrawX wrapper using the kernel usbhid driver."""

    def __init__(self, path):
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)

    def write(self, data):
        return os.write(self.fd, bytes(data))

    def read(self, size=64, timeout_ms=100):
        if self.fd is None:
            return []
        r, _, _ = select.select([self.fd], [], [], timeout_ms / 1000.0)
        if r:
            try:
                return list(os.read(self.fd, size))
            except (BlockingIOError, OSError):
                return []
        return []

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except Exception:
                pass
            self.fd = None


def open_g11():
    path = find_g11_hidraw()
    if not path:
        raise IOError("G11 /dev/hidraw device not found")
    print(f"[{_ts()}] Opening native kernel {path}")
    return HidrawDevice(path)


HS_DIV_VALUES = (11, 9, 7, 6, 5, 4)

BAND_FILTERS = (
    (0, "160m", 1.5e6, 2.5e6),
    (1, "80m", 2.5e6, 4.7e6),
    (2, "60/40m", 4.7e6, 8.0e6),
    (3, "30m", 8.0e6, 12.0e6),
    (4, "20/17m", 12.0e6, 19.0e6),
    (5, "15/12/10m", 19.0e6, 34.0e6),
    (6, "6m", 34.0e6, 59.0e6),
)

DEFAULT_BAND_POWER_OFFSETS = {
    0: 2.68,  # 160m
    1: 2.21,  # 80m
    2: 2.68,  # 60/40m
    3: 2.68,  # 30m
    4: 2.68,  # 20/17m
    5: 2.68,  # 15/12/10m
    6: 2.68,  # 6m
}


class G11ReaderThread(threading.Thread):

    def __init__(self, dev, on_hw_ptt=None):
        super().__init__(daemon=True)
        self.dev = dev
        self.on_hw_ptt = on_hw_ptt
        self.running = True
        self.last_rx_time = time.time()
        self.adc_fwd = 0
        self.adc_ref = 0
        self.hw_ptt_active = False

    def _update_hw_ptt(self, active):
        if active != self.hw_ptt_active:
            self.hw_ptt_active = active
            if VERBOSE_USB: 
                print(f"[{_ts()}] HW PTT STATE CHANGED -> {active}")
            if self.on_hw_ptt is not None:
                try:
                    self.on_hw_ptt(active)
                except Exception as e:
                    print(f"[{_ts()}] HW PTT CALLBACK ERROR: {e}")


    def run(self):
        print(f"[{_ts()}] Reader thread started")
        last_pwr_print = 0.0
        while self.running and self.dev is not None:
            try:
                data = self.dev.read(64, 100)
                if data:
                    self.last_rx_time = time.time()
                    cmd = bytes(data[:8]).decode("ascii", errors="ignore").strip()

                    if cmd == "PWR_SWR" and len(data) >= 44:
                        self.adc_fwd = int.from_bytes(bytes(data[40:42]), "little")
                        self.adc_ref = int.from_bytes(bytes(data[42:44]), "little")
                        
                        if VERBOSE_USB and time.time() - last_pwr_print >= 0.25:
                            print(f"[{_ts()}] PWR_SWR full[8..64]: {list(data[8:64])}")
                            last_pwr_print = time.time()

                    elif cmd in ("TX_ON", "DOT_ON"):
                        self._update_hw_ptt(True)

                    elif cmd in ("TX_OFF", "DOT_OFF"):
                        self._update_hw_ptt(False)

                    elif cmd and VERBOSE_USB:
                        print(f"[{_ts()}] USB IN  <- '{cmd}' {list(data[:16])}")
            except Exception as e:
                if self.running:
                    print(f"[{_ts()}] USB IN ERROR: {e}")
                break
        print(f"[{_ts()}] Reader thread exited")

    def stop(self):
        self.running = False
    


def get_filter_for_freq(rf_hz):
    for idx, name, f_min, f_max in BAND_FILTERS:
        if f_min <= rf_hz <= f_max:
            return idx, name
    return 1, "160m"


def calc_si570_registers(target_rf_hz, xtal_freq_hz=114285000.0):
    f_out = target_rf_hz * 4.0
    fdco_min, fdco_max = 4.85e9, 5.67e9
    best_hs = best_n1 = best_fdco = None

    valid_n1 = (1,) + tuple(range(2, 130, 2))
    for hs in HS_DIV_VALUES:
        for n1 in valid_n1:
            fdco = f_out * hs * n1
            if fdco_min <= fdco <= fdco_max:
                best_hs, best_n1, best_fdco = hs, n1, fdco
                break
        if best_hs is not None:
            break

    if best_hs is None:
        raise ValueError(f"Frequency {target_rf_hz} Hz out of Si570 DCO range.")

    rfreq_int = int(round((best_fdco / xtal_freq_hz) * (1 << 28)))
    hs_bits = (best_hs - 4) & 0x07
    n1_bits = (best_n1 - 1) & 0x7F

    reg7 = (hs_bits << 5) | (n1_bits >> 2)
    reg8 = ((n1_bits & 0x03) << 6) | ((rfreq_int >> 32) & 0x3F)
    reg9 = (rfreq_int >> 24) & 0xFF
    reg10 = (rfreq_int >> 16) & 0xFF
    reg11 = (rfreq_int >> 8) & 0xFF
    reg12 = rfreq_int & 0xFF

    return int(f_out), (reg7, reg8, reg9, reg10, reg11, reg12)


def send_hid_cmd(dev, cmd_str, lo_hz=0, val=0, regs=None):
    if dev is None:
        return
    buf = bytearray(65)
    idx_report = 0
    idx_i2c = 19  # Wire byte 18: Si570 I2C address (0xAA)

    buf[idx_report] = 0x00
    buf[1:9] = cmd_str.ljust(8, "\x00").encode("ascii")[:8]
    if lo_hz > 0:
        buf[9:17] = f"{int(lo_hz):08d}".encode("ascii")[:8]
    if regs is not None:
        buf[idx_i2c] = SI570_I2C_ADDR
        buf[21:27] = bytes(regs)
    else:
        buf[21] = val & 0xFF
        buf[22] = val & 0xFF

    label = cmd_str.strip()
    t0 = time.time()
    acquired = _usb_lock.acquire(timeout=1.0)
    if not acquired:
        print(
            f"[{_ts()}] LOCK TIMEOUT waiting to send '{label}'! (Another USB call is hung)"
        )
        return

    try:
        res = dev.write(buf)
        dt_ms = (time.time() - t0) * 1000.0
        if VERBOSE_USB:
            print(f"[{_ts()}] USB OUT -> '{label}' val={val} (wrote {res}B in {dt_ms:.1f}ms)")
        time.sleep(0.015)
    except Exception as e:
        print(f"[{_ts()}] USB OUT ERROR on '{label}': {e}")
    finally:
        _usb_lock.release()


def init_g11(dev):
    """Matches GSDR's exact Wireshark-captured USB startup sequence."""
    send_hid_cmd(dev, "LINE", val=0)
    time.sleep(0.01)

    buf = bytearray(65)
    buf[0] = 0x00
    buf[1:9] = b"SET_NAME"
    buf[9:16] = b"Genesis"
    dev.write(buf)
    time.sleep(0.01)

    for cmd, val in (
        ("TX_OFF  ", 0),
        ("LINE/MIC", 0),
        ("MONITOR ", 0),
        ("PTT_INV ", 0),
        ("SET_FILT", 1),
        ("AUTO_COR", 0),
        ("SEC_RX2 ", 0),
        ("TRV_OFF ", 0),
        ("ATT_OFF ", 0),
        ("RF_OFF  ", 0),
        ("K_MODE  ", 4),  #  0 = straight Key;  1 = iambic
        ("READ_CFG", 0),
        ("AF_ON   ", 0),
        ("AF_OFF  ", 0)
    ):
        send_hid_cmd(dev, cmd, val=val)
        time.sleep(0.03)


def set_ptt(dev, tx_on):
    """Keys or unkeys the G11 transmitter."""
    if dev is None:
        return
    if tx_on:
        send_hid_cmd(dev, "TX_ON   ", val=1)
    else:
        send_hid_cmd(dev, "TX_OFF  ", val=0)


def send_keepalive(dev, filter_idx=0):
    if dev is None or filter_idx < 0:
        return
    send_hid_cmd(dev, "MONITOR", val=filter_idx)


def set_preamp(dev, on):
    """Enables or disables the G11 RF preamplifier (RF_ON / RF_OFF)."""
    if dev is None:
        return
    cmd = "RF_ON   " if on else "RF_OFF  "
    send_hid_cmd(dev, cmd, val=1 if on else 0)
    print(f"Sent {cmd.strip()}")

def set_afamp(dev, on):
    """Enables or disables the G11 AF amplifier (AF_ON / AF_OFF)."""
    if dev is None:
        return
    cmd = "AF_ON   " if on else "AF_OFF  "
    send_hid_cmd(dev, cmd, val=1 if on else 0)
    print(f"Sent {cmd.strip()}")

def set_attenuator(dev, on):
    """Enables or disables the G11 input attenuator (ATT_ON / ATT_OFF)."""
    if dev is None:
        return
    cmd = "ATT_ON  " if on else "ATT_OFF "
    send_hid_cmd(dev, cmd, val=1 if on else 0)
    print(f"Sent {cmd.strip()}")


def set_rx_antenna(dev, use_rx2):
    """Switches RX path between Main Ant (0) and secondary RX2 jack (1)."""
    if dev is None:
        return
    val = 1 if use_rx2 else 0
    send_hid_cmd(dev, "SEC_RX2 ", val=val)
    print(f"Sent SEC_RX2 ({'RX2 Ant' if use_rx2 else 'Main Ant'})")


def calc_pa_power_watts(adc_fwd, band_offset=2.21):
    """Exact GSDR PAPower(int adc) conversion from console.cs."""
    if adc_fwd <= 0:
        return 0.0
    v_det = adc_fwd * 0.062963
    v_out = v_det * 10.39853 * band_offset
    pow_mw = (v_out * v_out) / 50.0
    return max(0.0, pow_mw / 1000.0)


def calc_swr(adc_fwd, adc_rev, band_offset=2.21):
    """Exact GSDR SWR(int adc_fwd, int adc_rev) conversion from console.cs."""
    if adc_fwd <= 0 and adc_rev <= 0:
        return 1.0
    adc_rev = max(adc_rev, 1)
    if adc_rev > adc_fwd:
        return 50.0
    if adc_rev == adc_fwd:
        return 1.0
    ef = adc_fwd * 0.062963 * 10.39853 * band_offset
    er = adc_rev * 0.062963 * 10.39853 * band_offset
    if ef <= er:
        return 50.0
    return min(50.0, (ef + er) / (ef - er))
