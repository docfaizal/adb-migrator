"""Official ADB wrapper + pure-Python local ADB server `shell,v2,raw` binary transport.

Why `shell,v2,raw`? On Windows Platform Tools, `adb shell -T` can convert LF->CRLF on binary
TAR streams. Connecting directly to the already-authorized local ADB server (`127.0.0.1:5037`)
using shell v2 keeps stdin, stdout, stderr, and exit code strictly separate and byte-exact.
"""

from __future__ import annotations

import shutil
import socket
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .naming import sh_quote

REPO_ROOT = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent.parent
)


def find_adb() -> Optional[str]:
    """Prefers bundled tools/adb.exe or tools/platform-tools/adb.exe, then system PATH."""
    for rel in (Path("tools/platform-tools/adb.exe"), Path("tools/adb.exe"), Path("tools/platform-tools/adb"), Path("tools/adb")):
        cand = REPO_ROOT / rel
        if cand.exists():
            return str(cand)
    return shutil.which("adb")

ID_STDIN = 0
ID_STDOUT = 1
ID_STDERR = 2
ID_EXIT = 3
ID_CLOSE_STDIN = 4

ADB_HOST = "127.0.0.1"
ADB_PORT = 5037


def encode_v2_packet(pkt_id: int, data: bytes) -> bytes:
    return struct.pack("<BI", pkt_id, len(data)) + data


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Unexpected EOF from local ADB server.")
        buf.extend(chunk)
    return bytes(buf)


def _send_adb_req(sock: socket.socket, payload: str) -> None:
    raw = payload.encode("utf-8")
    sock.sendall(f"{len(raw):04x}".encode("ascii") + raw)
    status = _recv_exact(sock, 4)
    if status == b"OKAY":
        return
    if status == b"FAIL":
        err_len = int(_recv_exact(sock, 4).decode("ascii"), 16)
        msg = _recv_exact(sock, err_len).decode("utf-8", errors="replace")
        raise RuntimeError(f"ADB server rejected '{payload}': {msg}")
    raise RuntimeError(f"Unexpected ADB server status: {status!r}")


def parse_adb_devices(output: str) -> List[Tuple[str, str, str]]:
    devices: List[Tuple[str, str, str]] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        model = ""
        for tok in parts[2:]:
            if tok.startswith("model:"):
                model = tok.split(":", 1)[1].replace("_", " ")
        devices.append((serial, state, model))
    return devices


@dataclass
class DeviceInfo:
    serial: str
    model: str
    device: str
    android: str
    root_mode: str  # "adbd-root", "su", or "none"
    free_bytes: int
    total_bytes: int
    transport_type: str  # "USB", "Wi-Fi", or "Unknown"

    @property
    def storage_root(self) -> str:
        return "/data/media/0" if self.root_mode != "none" else "/sdcard"


class AdbTransport:
    def __init__(self, serial: Optional[str] = None) -> None:
        self.adb_bin = find_adb()
        if not self.adb_bin:
            raise RuntimeError("adb not found. Use the portable release zip (includes tools/platform-tools/adb.exe) or install Android Platform Tools.")
        self.serial = serial
        self.root_mode = "none"

    def base_cmd(self) -> List[str]:
        return [self.adb_bin, "-s", self.serial] if self.serial else [self.adb_bin]

    def ensure_server(self) -> None:
        subprocess.run([self.adb_bin, "start-server"], capture_output=True, timeout=15)

    def list_devices(self) -> List[Tuple[str, str, str]]:
        proc = subprocess.run([self.adb_bin, "devices", "-l"], capture_output=True, text=True, timeout=15)
        return parse_adb_devices(proc.stdout)

    def probe(self, choose_fn: Optional[Callable[[List[Tuple[str, str, str]]], int]] = None) -> DeviceInfo:
        self.ensure_server()
        devs = [d for d in self.list_devices() if d[1] == "device"]
        if self.serial:
            if not any(d[0] == self.serial for d in devs):
                raise RuntimeError(f"Serial '{self.serial}' not connected/authorized.")
        elif not devs:
            raise RuntimeError("No authorized ADB device found. Connect USB or Wireless ADB.")
        elif len(devs) == 1:
            self.serial = devs[0][0]
        else:
            idx = choose_fn(devs) if choose_fn else 0
            self.serial = devs[max(0, min(len(devs) - 1, idx))][0]

        rc, out, _ = self.shell("id -u", root=False, timeout=15)
        if rc == 0 and out.strip() == "0":
            self.root_mode = "adbd-root"
        else:
            rc2, out2, _ = self.shell("su -c 'id -u'", root=False, timeout=15)
            self.root_mode = "su" if (rc2 == 0 and out2.strip().splitlines()[-1:] == ["0"]) else "none"

        use_root = self.root_mode != "none"
        cmd = (
            'echo "MODEL=$(getprop ro.product.marketname)"; '
            'echo "MODEL2=$(getprop ro.product.model)"; '
            'echo "DEV=$(getprop ro.product.device)"; '
            'echo "AND=$(getprop ro.build.version.release)"; '
            'echo "DF=$(df -k /data 2>/dev/null | tail -n 1)"'
        )
        _, raw, _ = self.shell(cmd, root=use_root, timeout=15)
        kv = {}
        for line in raw.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
        df_parts = kv.get("DF", "").split()
        total_b = int(df_parts[1]) * 1024 if len(df_parts) >= 4 and df_parts[1].isdigit() else 0
        free_b = int(df_parts[3]) * 1024 if len(df_parts) >= 4 and df_parts[3].isdigit() else 0
        ser = self.serial or ""
        t_type = "Wi-Fi" if (":" in ser or "_adb-tls-connect" in ser) else "USB"
        return DeviceInfo(
            serial=ser,
            model=kv.get("MODEL") or kv.get("MODEL2") or "Android Device",
            device=kv.get("DEV", "unknown"),
            android=kv.get("AND", "?"),
            root_mode=self.root_mode,
            free_bytes=free_b,
            total_bytes=total_b,
            transport_type=t_type,
        )

    def _wrap_root(self, command: str, root: bool) -> str:
        if not root:
            return command
        if self.root_mode == "adbd-root":
            return command
        if self.root_mode == "su":
            return f"su -c {sh_quote(command)}"
        raise RuntimeError("Root access (adbd root or su) is required.")

    def open_v2_shell(self, command: str, root: bool = False, timeout: float = 120.0) -> socket.socket:
        """Opens a byte-exact shell,v2,raw socket to the authorized local ADB server."""
        if not self.serial:
            raise RuntimeError("No device selected.")
        full_cmd = self._wrap_root(command, root)
        sock = socket.create_connection((ADB_HOST, ADB_PORT), timeout=15.0)
        sock.settimeout(timeout)
        _send_adb_req(sock, f"host:transport:{self.serial}")
        _send_adb_req(sock, f"shell,v2,raw:{full_cmd}")
        return sock

    def shell(self, command: str, root: bool = False, timeout: int = 120) -> Tuple[int, str, str]:
        """Executes a command via byte-exact shell v2 with separated stdout/stderr/exit."""
        sock = self.open_v2_shell(command, root=root, timeout=float(timeout))
        stdout_buf = bytearray()
        stderr_buf = bytearray()
        exit_code = -1
        try:
            sock.sendall(encode_v2_packet(ID_CLOSE_STDIN, b""))
            while True:
                try:
                    header = _recv_exact(sock, 5)
                except ConnectionError:
                    break
                pkt_id, pkt_len = struct.unpack("<BI", header)
                payload = _recv_exact(sock, pkt_len) if pkt_len else b""
                if pkt_id == ID_STDOUT:
                    stdout_buf.extend(payload)
                elif pkt_id == ID_STDERR:
                    stderr_buf.extend(payload)
                elif pkt_id == ID_EXIT:
                    exit_code = payload[0] if payload else 0
                    break
        finally:
            sock.close()
        return (
            exit_code,
            stdout_buf.decode("utf-8", errors="replace"),
            stderr_buf.decode("utf-8", errors="replace"),
        )

    def open_exec_out(self, command: str, root: bool = False) -> subprocess.Popen:
        """Launches byte-exact `adb exec-out` streaming stdout (binary-safe on Windows)."""
        full_cmd = self._wrap_root(command, root)
        return subprocess.Popen(
            self.base_cmd() + ["exec-out", full_cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=1024 * 1024,
        )
