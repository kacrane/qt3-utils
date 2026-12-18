"""
The Camera tab's device thread, apart from the tab (camera.py).

CameraStream owns the camera on one grab thread: the tab sends it commands
(open, exposure, gain, release, ...) and reads the newest frame; the tab
never calls the camera itself, so a slow camera never freezes the window.
Nothing here touches Tk.
"""

import logging
import queue
import threading
import time

logger = logging.getLogger("qt3utils.applications.qt3microscope.panels.camera")  # same Log name as before


class CameraStream:
    """Owns the camera on one thread. The Tk side sends commands and reads
    the newest frame; it never calls the camera itself."""

    def __init__(self, cfg):
        self.cfg = dict(cfg or {})
        self.camera = None
        self.commands = queue.Queue()
        self.events = queue.Queue()      # (kind, value) back to the tab
        self._lock = threading.Lock()
        self._latest = None
        self.playing = False
        self._stop = False
        self._fps_times = []
        self.fps = 0.0
        self._thread = threading.Thread(target=self._loop, name="hub-camera", daemon=True)
        self._thread.start()

    def send(self, *cmd):
        self.commands.put(cmd)

    def latest(self):
        with self._lock:
            return self._latest

    def shutdown(self, timeout=3.0):
        self.send("close")
        self._stop = True
        self._thread.join(timeout)

    # ----- grab thread -----
    def _loop(self):
        while True:
            try:
                while True:
                    self._do(*self.commands.get_nowait())
            except queue.Empty:
                pass
            if self._stop and self.camera is None:
                return
            if self.playing and self.camera is not None:
                try:
                    frame = self.camera.read(0.1)
                except Exception as e:
                    logger.exception("camera read failed")
                    self.playing = False
                    self.events.put(("error", f"Read failed: {e}"))
                    continue
                if frame is not None:
                    with self._lock:
                        self._latest = frame
                    try:
                        self._count_frame()
                    except Exception:
                        # A slip in the frame counter must never stop the live view.
                        logger.exception("camera fps count failed")
            else:
                time.sleep(0.03)

    def _count_frame(self):
        """Frame rate over the last 2 s. time.time() on Windows only ticks every
        ~16 ms, and the TQLM camera (own process) can hand over the first two
        frames after Play back to back in the same tick. Then the first and
        last times were equal: a ZeroDivisionError that stopped this grab thread and froze the
        live view. perf_counter() has sub-microsecond resolution, and a zero
        span keeps the last value."""
        now = time.perf_counter()
        self._fps_times = [t for t in self._fps_times if now - t < 2.0] + [now]
        span = self._fps_times[-1] - self._fps_times[0]
        if len(self._fps_times) > 1 and span > 0:
            self.fps = (len(self._fps_times) - 1) / span

    def _ensure_open(self):
        if self.camera is not None:
            return
        from qt3utils.hardware.cameras.base import make_camera
        cam = make_camera(self.cfg)
        cam.open()
        self.camera = cam
        self._report_settings()

    def _report_settings(self):
        c = self.camera
        self.events.put(("opened", {"info": c.info(), "exposure": c.get_exposure_ms(),
                                    "exposure_range": c.exposure_range_ms(),
                                    "gain": c.get_gain_db(), "gain_range": c.gain_range_db(),
                                    "modes": c.mode_names(), "mode": c.get_mode(),
                                    "bit_depth": getattr(c, "bit_depth", 16)}))

    def _do(self, cmd, *args):
        try:
            if cmd == "play":
                self._ensure_open()
                self.camera.start()
                self.playing = True
                self._fps_times = []
                self.events.put(("playing", True))
            elif cmd == "pause":
                self.playing = False
                if self.camera is not None:
                    self.camera.stop()
                self.events.put(("playing", False))
            elif cmd in ("exposure", "gain"):
                if self.camera is None:
                    self.cfg["exposure_ms" if cmd == "exposure" else "gain_db"] = args[0]
                    return
                if cmd == "exposure":
                    self.camera.set_exposure_ms(args[0])
                    self.events.put(("exposure", self.camera.get_exposure_ms()))
                else:
                    self.camera.set_gain_db(args[0])
                    self.events.put(("gain", self.camera.get_gain_db()))
            elif cmd == "mode":
                self.cfg["mode"] = args[0]
                if self.camera is not None:
                    self.camera.set_mode(args[0])
                    self._report_settings()
                    self.events.put(("mode", self.camera.get_mode()))
            elif cmd in ("close", "release"):
                self.playing = False
                if self.camera is not None:
                    cam, self.camera = self.camera, None
                    cam.close()
                self.events.put(("released", None))
        except Exception as e:
            logger.exception("camera %s failed", cmd)
            if cmd == "play":
                self.playing = False
                self.events.put(("playing", False))
            self.events.put(("error", f"{cmd.capitalize()} failed: {e}"))
