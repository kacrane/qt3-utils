"""
Minimal client for the newer WebSQ interface on port 80, standard library only
(the lab PCs have no internet, so no `websockets` package).

- Counts: websocket ws://<host>/counts. The driver pushes binary frames; each
  frame is a run of 32-byte records, one per channel unit, laid out as in
  Single Quantum's WebSQController.py:

      mcuId u8, cuId u8, cuStatus u8, (pad), monitorV f32, biasI f32,
      counts u32, intSize u32, rank u32, time f64

  intSize is the integration time in 10 ms cycles; rank is the channel.
- Settings: JSON-RPC 2.0 over HTTP POST to http://<host>/api
  (getSettings, getBackend, getDevices, setSettings(backend={"intTime": ms}), ...).
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import urllib.request
import uuid
from typing import Iterator, List, NamedTuple, Optional

RECORD = struct.Struct("<BBBxffIIId")  # 32 bytes
CU_INTTIME_MS = 10


class WsRecord(NamedTuple):
    mcu_id: int
    cu_id: int
    cu_status: int
    monitor_v: float
    bias_i: float
    counts: int
    int_size: int
    rank: int
    time: float

    @property
    def int_time_ms(self) -> int:
        return self.int_size * CU_INTTIME_MS


def parse_records(payload: bytes) -> List[WsRecord]:
    n = len(payload) // RECORD.size
    return [WsRecord(*RECORD.unpack_from(payload, i * RECORD.size)) for i in range(n)]


def rpc(host: str, method: str, timeout: float = 10.0, port: int = 80, **params):
    """Call a WebSQ JSON-RPC method; returns its result."""
    body = json.dumps({"method": method, "params": params, "jsonrpc": "2.0",
                       "id": str(uuid.uuid4())}).encode()
    req = urllib.request.Request(f"http://{host}:{port}/api", data=body,
                                 headers={"Content-Type": "application/json"})
    # The lab LAN is local: never send this through a proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        reply = json.loads(resp.read().decode())
    if "error" in reply and reply["error"]:
        raise ValueError(f"{method}: {reply['error']}")
    return reply.get("result")


class CountsWebSocket:
    """Blocking websocket reader for ws://host/counts."""

    def __init__(self, host: str, port: int = 80, path: str = "/counts", timeout: float = 5.0):
        self.host, self.port, self.path, self.timeout = host, port, path, timeout
        self.sock: Optional[socket.socket] = None
        self._buf = b""

    def connect(self) -> str:
        s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET {self.path} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
                   f"Origin: http://{self.host}\r\n"
                   f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError("websocket handshake: connection closed")
            head += chunk
        head, self._buf = head.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 101" not in status:
            s.close()
            raise ConnectionError(f"websocket handshake refused: {status}")
        self.sock = s
        return status

    def close(self):
        if self.sock is not None:
            try:
                self._send(0x8, b"")
            except OSError:
                pass
            self.sock.close()
            self.sock = None

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("websocket closed by the driver")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send(self, opcode: int, data: bytes):
        mask = os.urandom(4)
        n = len(data)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def frames(self) -> Iterator[bytes]:
        """Yield each complete data message (binary or text) as bytes."""
        parts = b""
        while True:
            b0, b1 = self._read(2)
            opcode, fin = b0 & 0x0F, b0 & 0x80
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b1 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x9:
                self._send(0xA, data)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise ConnectionError("websocket closed by the driver")
            parts += data
            if fin:
                yield parts
                parts = b""
