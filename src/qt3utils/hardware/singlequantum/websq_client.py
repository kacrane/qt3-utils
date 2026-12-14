"""Low-level TCP client for Single Quantum WebSQ (Atlas driver)."""

from __future__ import annotations

import collections
import json
import logging
import socket
import threading
import time
from typing import Any, Deque, Dict, List, NamedTuple, Optional

logger = logging.getLogger(__name__)

ETB = b"\x17"


def check_tcp(host: str, port: int, timeout: float = 3.0) -> bool:
    """Return True if a TCP connection to host:port succeeds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError as exc:
        logger.debug("TCP check failed %s:%s: %s", host, port, exc)
        return False


def websq_request(
    host: str,
    port: int,
    payload: Dict[str, Any],
    timeout: float = 5.0,
) -> List[Dict[str, Any]]:
    """
    Send one JSON request on the WebSQ control port; read until ETB.

    Returns a list of parsed JSON objects (usually one).
    """
    msg = (json.dumps(payload) + "\n").encode("utf-8")
    data = b""
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(msg)
        while ETB not in data:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk

    replies: List[Dict[str, Any]] = []
    for part in data.split(ETB):
        part = part.strip()
        if not part:
            continue
        replies.append(json.loads(part.decode("utf-8")))
    return replies


def parse_counts_line(line: str, detector_index: int = 0) -> float:
    """
    Parse a counts stream line: unix_timestamp,ch1,ch2,...

    Returns the count for detector_index (0-based).
    """
    line = line.strip()
    if not line:
        raise ValueError("empty counts line")
    parts = line.split(",")
    if len(parts) < 2:
        raise ValueError(f"invalid counts line: {line!r}")
    counts = [float(x) for x in parts[1:]]
    if detector_index < 0 or detector_index >= len(counts):
        raise IndexError(
            f"detector_index {detector_index} out of range "
            f"(channel count {len(counts)})"
        )
    return counts[detector_index]


class CountsStream:
    """Persistent TCP reader for WebSQ port 12345 (newline-delimited counts)."""

    def __init__(
        self,
        host: str,
        port: int = 12345,
        connect_timeout: float = 10.0,
        read_timeout: float = 30.0,
    ) -> None:
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self._sock: Optional[socket.socket] = None
        self._buf = b""

    def connect(self) -> None:
        if self._sock is not None:
            return
        self._sock = socket.create_connection(
            (self.host, self.port),
            timeout=self.connect_timeout,
        )
        self._sock.settimeout(self.read_timeout)
        self._buf = b""
        logger.debug("CountsStream connected to %s:%s", self.host, self.port)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError as exc:
                logger.debug("CountsStream close: %s", exc)
            self._sock = None
        self._buf = b""

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def read_line(self) -> str:
        """Block until one complete line (without trailing newline) is received."""
        if self._sock is None:
            raise ConnectionError(
                f"CountsStream not connected to {self.host}:{self.port}"
            )
        while b"\n" not in self._buf:
            try:
                chunk = self._sock.recv(4096)
            except socket.timeout as exc:
                raise TimeoutError(
                    f"timeout waiting for counts line from {self.host}:{self.port}"
                ) from exc
            if not chunk:
                raise ConnectionError(
                    f"counts stream closed by {self.host}:{self.port}"
                )
            self._buf += chunk
        line_bytes, self._buf = self._buf.split(b"\n", 1)
        return line_bytes.decode("utf-8", errors="replace").strip()

    def read_available_lines(self) -> list[str]:
        """Read all immediately available lines from buffer (non-blocking)."""
        import socket
        lines = []
        self._sock.setblocking(False)
        try:
            while True:
                try:
                    chunk = self._sock.recv(4096)
                    if not chunk:
                        break
                    self._buf += chunk
                except BlockingIOError:
                    break
        finally:
            self._sock.setblocking(True)
        
        # Extract all complete lines from buffer
        while b"\n" in self._buf:
            line_bytes, self._buf = self._buf.split(b"\n", 1)
            lines.append(line_bytes.decode("utf-8", errors="replace").strip())
        
        return lines


class CountsLine(NamedTuple):
    """One line of the counts stream, as the reader thread received it."""

    seq: int  # 0, 1, 2, ... in arrival order
    arrival: float  # time.perf_counter() when the line arrived
    wall: float  # time.time() when the line arrived
    device_time: float  # the driver's own timestamp (first field of the line)
    counts: tuple  # counts of every channel, in channel order
    end: float = 0.0  # best estimate (perf_counter) of when the line's period ended


def parse_counts_fields(line: str) -> CountsLine:
    """Parse `unix_timestamp,ch1,ch2,...` into a CountsLine (seq and times left 0)."""
    parts = line.strip().split(",")
    if len(parts) < 2:
        raise ValueError(f"invalid counts line: {line!r}")
    return CountsLine(0, 0.0, 0.0, float(parts[0]), tuple(float(x) for x in parts[1:]))


class CountsReader:
    """
    Background reader for the counts stream (port 12345), the way Single
    Quantum's own clients do it: a thread takes in every line the moment it
    arrives and keeps it, with its arrival time, in a ring buffer. Callers
    never read the socket themselves, so nothing piles up in the network
    buffer and a caller can ask for lines that started after a given moment.
    """

    def __init__(
        self,
        host: str,
        port: int = 12345,
        connect_timeout: float = 10.0,
        stall_timeout: float = 3.0,
        buffer_lines: int = 20000,
    ) -> None:
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        self.stall_timeout = stall_timeout
        self._lines: Deque[CountsLine] = collections.deque(maxlen=buffer_lines)
        self._cond = threading.Condition()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = False
        self._error: Optional[BaseException] = None
        self._seq = 0
        self._started_at = 0.0
        # Mapping from the driver's clock to this PC's: the smallest
        # (arrival - device_time) seen, i.e. the line that came in fastest.
        # Lines held up on the network or sent in a bunch then still get the
        # right end time. Kept over the last two blocks of lines so clock
        # drift can't build up.
        self._offset_prev = float("inf")
        self._offset_block = float("inf")
        self._block_n = 0
        self._last_device = None
        self._same_device = 0  # recent lines whose timestamp equals the one before
        self.device_time_ok = True
        self.bad_lines = 0

    # -- life cycle -----------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        self._sock.settimeout(0.5)  # lets the thread notice stop() quickly
        self._stop = False
        self._error = None
        self._started_at = time.perf_counter()
        self._thread = threading.Thread(target=self._run, name=f"snspd-counts-{self.host}", daemon=True)
        self._thread.start()
        logger.debug("CountsReader connected to %s:%s", self.host, self.port)

    def close(self) -> None:
        self._stop = True
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)
        self._thread = None
        self._sock = None
        with self._cond:
            self._cond.notify_all()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._error is None

    def _run(self) -> None:
        buf = b""
        last_data = time.perf_counter()
        try:
            while not self._stop:
                try:
                    chunk = self._sock.recv(65536)
                except socket.timeout:
                    if time.perf_counter() - last_data > self.stall_timeout:
                        with self._cond:
                            self._cond.notify_all()  # waiters check the stall themselves
                    continue
                now, wall = time.perf_counter(), time.time()
                if not chunk:
                    raise ConnectionError(f"counts stream closed by {self.host}:{self.port}")
                last_data = now
                buf += chunk
                if b"\n" not in buf:
                    continue
                *done, buf = buf.split(b"\n")
                new = []
                for raw in done:
                    text = raw.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        p = parse_counts_fields(text)
                    except ValueError:
                        self.bad_lines += 1
                        continue
                    new.append(p._replace(seq=self._seq, arrival=now, wall=wall,
                                          end=self._end_time(p.device_time, now)))
                    self._seq += 1
                if new:
                    with self._cond:
                        self._lines.extend(new)
                        self._cond.notify_all()
        except BaseException as exc:  # noqa: BLE001 - handed to the waiting callers
            if not self._stop:
                logger.warning("SNSPD counts reader stopped: %s", exc)
                self._error = exc
                with self._cond:
                    self._cond.notify_all()

    def _end_time(self, device_time: float, arrival: float) -> float:
        """When the line's period ended, on the perf_counter clock (never later than its arrival)."""
        # A clock too coarse to tell lines apart is no use: fall back to arrival times.
        same = self._last_device is not None and device_time == self._last_device
        self._last_device = device_time
        self._same_device = self._same_device + 1 if same else max(0, self._same_device - 1)
        if self._same_device > 5:
            self.device_time_ok = False
        off = arrival - device_time
        self._offset_block = min(self._offset_block, off)
        self._block_n += 1
        if self._block_n >= 2000:
            self._offset_prev, self._offset_block, self._block_n = self._offset_block, float("inf"), 0
        if not self.device_time_ok:
            return arrival
        return min(arrival, device_time + min(self._offset_prev, self._offset_block))

    # -- reading --------------------------------------------------------------
    def _check(self) -> None:
        if self._error is not None:
            raise ConnectionError(f"SNSPD counts stream {self.host}:{self.port}: {self._error}")
        if self._thread is None:
            raise ConnectionError(f"SNSPD counts stream {self.host}:{self.port} is not running")

    def last_seq(self) -> int:
        """seq of the newest line so far (-1 before any)."""
        with self._cond:
            return self._lines[-1].seq if self._lines else -1

    def lines_after(self, seq: int) -> List[CountsLine]:
        """Lines with seq > seq that are still in the buffer (never waits)."""
        self._check()
        with self._cond:
            if not self._lines or self._lines[-1].seq <= seq:
                return []
            start = max(0, len(self._lines) - (self._lines[-1].seq - seq))
            return list(self._lines)[start:]

    def wait_for(self, predicate, timeout: float) -> List[CountsLine]:
        """
        Wait until predicate(list_of_lines) returns a result that is not None,
        and return it. The predicate sees the whole buffer, oldest first.
        Raises TimeoutError if the stream stalls or the timeout passes.
        """
        deadline = time.perf_counter() + timeout
        with self._cond:
            while True:
                self._check()
                result = predicate(self._lines)
                if result is not None:
                    return result
                now = time.perf_counter()
                newest = self._lines[-1].arrival if self._lines else self._started_at
                if now - newest > self.stall_timeout:
                    raise TimeoutError(
                        f"no counts from the SNSPD ({self.host}:{self.port}) for "
                        f"{now - newest:.1f} s")
                if now >= deadline:
                    raise TimeoutError(
                        f"timed out after {timeout:.1f} s waiting for SNSPD counts "
                        f"from {self.host}:{self.port}")
                self._cond.wait(timeout=min(0.5, deadline - now))
