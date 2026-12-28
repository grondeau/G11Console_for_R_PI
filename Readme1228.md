Genesis G11 SDR Control Software (Raspberry Pi)

Python control software for the Genesis G11 SDR Transceiver running on a Raspberry Pi. This application handles USB HID hardware control, real-time I/Q DSP demodulation and modulation (USB, LSB, AM, CW), a live panadapter/waterfall display, Hamlib CAT server emulation (rigctld compatible on TCP port 4532), and hardware GPIO keying for CW paddles and voice PTT.

Quick Start & Setup


1. System Packages (apt)

Install Python Tkinter, ALSA/PulseAudio utilities, and Raspberry Pi GPIO libraries:
bash
sudo apt update
sudo apt install -y python3-tk python3-venv alsa-utils pulseaudio-utils libportaudio2 python3-lgpio
Use code with caution.

2. Python Virtual Environment (pip)

Create and activate a virtual environment (inheriting system packages so tkinter and lgpio are available) and install the DSP and audio libraries:
bash
cd ~/projects/G11
python3 -m venv --system-site-packages ../.venv
source ../.venv/bin/activate
pip install numpy scipy sounddevice gpiozero
Use code with caution.

3. USB HID Permissions (/dev/hidraw)

To allow the Genesis G11 USB HID interface to open without running as root, add a udev rule for the G11's Vendor/Product ID (check yours with lsusb if needed) and reload udev:
bash
echo 'SUBSYSTEM=="hidraw", ATTRS{idVendor}=="16c0", ATTRS{idProduct}=="05df", MODE="0666"' | sudo tee /etc/udev/rules.d/99-genesis-g11.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
Use code with caution.

4. Isolate the StarTech I/Q Dongle from PipeWire

To keep the StarTech USB sound card dedicated to raw ALSA (plughw:X,0) without PipeWire resampling your I/Q stream, disable it in WirePlumber (optional if already configured):
• In pavucontrol (or wpctl), set the USB Advanced Audio Device profile to Off so PipeWire leaves hw:X,0 available exclusively for arecord and sounddevice TX I/Q.

5. Launch the Control Software

bash
cd ~/projects/G11
source ../.venv/bin/activate
python3 g11_gui.py
Use code with caution.

Hardware & Audio Architecture

To prevent sample-rate resampling, USB endpoint contention, and PortAudio/ALSA real-time thread timeouts (PaErrorCode -9987), the audio system is split across two dedicated sound interfaces:
1. StarTech USB Sound Card (Raw ALSA): Dedicated exclusively to the G11's 48 kHz Stereo I/Q baseband lines (isolated from PipeWire/PulseAudio so the OS never alters I/Q phase or gain).
2. CX31993 USB Audio Dongle (PipeWire / PulseAudio): Dedicated to operator audio (headphone monitor and SSB electret/dynamic microphone) alongside virtual PipeWire null-sinks (G11_RX and WSJTX_TX) for digital mode integration (WSJT-X / JS8Call).

Audio Signal Flow


Receive (RX) Path

Show Code
Download diagram SVG

Transmit (TX) Path — By Mode

• CW (Iambic QSK):Show Code
Download diagram SVG
• SSB Voice (USB / LSB):Show Code
Download diagram SVG
• Digital Modes (FT8 / JS8):Show Code
Download diagram SVG

Audio Libraries & Tools Used (and Why)


Library / CLI Tool	Role in Project	Why It Was Chosen
arecord (alsa-utils)
	Captures 48 kHz stereo I/Q from StarTech (plughw:X,0)	Bypasses PortAudio's pa_linux_alsa.c real-time thread creation (SCHED_FIFO), eliminating PaErrorCode -9987 timeouts when opening raw ALSA USB 1.1 capture devices.
pacat & parecord (pulseaudio-utils)
	Streams mono audio to G11_RX and captures CX31993 mic	Provides non-blocking, clock-stable PCM pipes directly into PipeWire/PulseAudio without PortAudio ALSA-Pulse plugin deadlocks.
pactl (pulseaudio-utils)
	Creates virtual sinks (G11_RX, WSJTX_TX) and manages module-loopback	Dynamically routes demodulated RX audio to the CX31993 headphone sink and enforces single-instance loopback cleanup on startup/exit.
sounddevice (PortAudio)
	Drives the StarTech stereo I/Q output stream for CW, SSB, and Digital TX	Provides low-latency int16 stereo callback buffers (CWShapedGenerator.render_iq) with pre-warmed zero-output idle streaming for instant QSK break-in.
numpy & scipy.signal
	Real-time I/Q DSP, FFT panadapter, Hilbert transforms, and FIR/IIR filtering	Vectorized array math processes 1024-sample stereo blocks at 48 kHz with minimal Raspberry Pi CPU load.


Raspberry Pi GPIO Pinout

All GPIO inputs use gpiozero with internal pull-up resistors enabled (pull_up=True). Active keying occurs when a pin is pulled to Ground (0V).

Signal	BCM GPIO	Physical Header Pin	Pull State	Active Logic	Function
CW Dit Paddle
	GPIO 17	Pin 11	Internal Pull-Up (3.3V)	Active Low (GND)	Iambic keyer Dit input
CW Dah Paddle
	GPIO 27	Pin 13	Internal Pull-Up (3.3V)	Active Low (GND)	Iambic keyer Dah input
Voice Mic PTT
	GPIO 22	Pin 15	Internal Pull-Up (3.3V)	Active Low (GND)	Hardware PTT for USB/LSB voice (when PTT checkbox enabled)
Ground (GND)
	—	Pin 9 or Pin 14	—	Common Ground	Common return for paddle jack and mic PTT switch

Hardware Note: Never apply 5V to any Raspberry Pi GPIO pin. In high-RF shack environments, optional external 4.7 kΩ pull-up resistors to 3.3V (Pin 1) and 0.01 µF ceramic bypass capacitors to GND can be added at the header for extra RF immunity.

Project File Overview

• g11_gui.py — Main Tkinter user interface, panadapter/waterfall renderer, mode/filter controls, and GPIO event bindings.
• g11_audio.py — WSJTXAudioBridge, CWShapedGenerator, IambicKeyer, RXMonitorLoopback, and DSP filter/Hilbert classes.
• g11_hw.py — Native Linux /dev/hidraw USB HID communication with the Genesis G11 synthesizer, relays, and SWR/power telemetry.
• g11_cat.py — TCP Hamlib rigctld-compatible CAT server (127.0.0.1:4532) for WSJT-X, JS8Call, and logging software.
