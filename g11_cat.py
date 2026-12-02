import socket
import threading


class HamlibCATServer(threading.Thread):
    """Hamlib NET rigctld TCP server (port 4532) for WSJT-X."""

    def __init__(
        self,
        host="127.0.0.1",
        port=4532,
        on_freq=None,
        on_ptt=None,
        on_mode=None,
        get_freq=None,
        get_ptt=None,
        get_mode=None,
    ):
        super().__init__(daemon=True)
        self.host = host
        self.port = port
        self.on_freq = on_freq
        self.on_ptt = on_ptt
        self.on_mode = on_mode
        self.get_freq = get_freq
        self.get_ptt = get_ptt
        self.get_mode = get_mode
        self.running = True
        self.sock = None


    def run(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((self.host, self.port))
        self.sock.listen(5)
        self.sock.settimeout(0.5)
        print(f"CAT Server listening on {self.host}:{self.port}")

        while self.running:
            try:
                conn, addr = self.sock.accept()
                threading.Thread(
                    target=self._handle_client, args=(conn,), daemon=True
                ).start()
            except socket.timeout:
                continue
            except Exception as e:
                if self.running:
                    print(f"CAT Accept Err: {e}")
                break

    def _handle_client(self, conn):
        with conn:
            buf = b""
            while self.running:
                try:
                    data = conn.recv(1024)
                    if not data:
                        break
                    buf += data
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        cmd = line.decode("ascii", errors="ignore").strip()
                        resp = self._process_cmd(cmd)
                        if resp is not None:
                            conn.sendall(resp.encode("ascii"))
                except Exception as e:
                    print(f"CAT Client Err: {e}")
                    break

    def _process_cmd(self, cmd):
        if not cmd:
            return None
        parts = cmd.split()
        op = next(iter(parts), "")
        arg = next(iter(parts[1:2]), "0")

        if op in ("f", "\\get_freq"):
            hz = self.get_freq() if self.get_freq else 7074000
            return f"{int(hz)}\n"

        if op in ("F", "\\set_freq") and len(parts) >= 2:
            hz = int(float(arg))
            if self.on_freq:
                self.on_freq(hz)
            return "RPRT 0\n"

        if op in ("t", "\\get_ptt"):
            ptt = 1 if (self.get_ptt and self.get_ptt()) else 0
            return f"{ptt}\n"

        if op in ("T", "\\set_ptt") and len(parts) >= 2:
            ptt_on = int(arg) != 0
            if self.on_ptt:
                self.on_ptt(ptt_on)
            return "RPRT 0\n"

        if op in ("m", "\\get_mode"):
            mode = self.get_mode() if self.get_mode else "USB"
            return f"{mode}\n3000\n"

        if op in ("M", "\\set_mode") and len(parts) >= 2:
            new_mode = arg.upper()
            if new_mode in ("USB", "LSB") and self.on_mode:
                self.on_mode(new_mode)
            return "RPRT 0\n"

        if op in ("v", "\\get_vfo"):
            return "VFOA\n"

        if op in ("s", "\\get_split_vfo"):
            return "0\nVFOA\n"

        if op in ("\\chk_vfo",):
            return "0\n"

        if op in ("\\dump_state",):
            return (
                "0\n"
                "2\n"
                "2\n"
                "1800000.000000 54000000.000000 0x1ff -1 -1 0x3 0x3\n"
                "0 0 0 0 0 0 0\n"
                "1800000.000000 54000000.000000 0x1ff 5000 10000 0x3 0x3\n"
                "0 0 0 0 0 0 0\n"
                "0x1ff 1\n"
                "0 0\n"
                "0x1ff 3000\n"
                "0 0\n"
                "0\n"
                "0\n"
                "0\n"
                "0\n"
                "0\n"
                "0\n"
                "0\n"
                "0\n"
                "0\n"
                "0\n"
                "0\n"
                "0\n"
                "0\n"
            )

        if op in ("q", "Q", "\\quit"):
            return None

        return "RPRT 0\n"

    def stop(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
