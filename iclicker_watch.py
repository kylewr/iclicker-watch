#!/usr/bin/env python3
"""iClicker Watch: sound an alarm when the selected window changes.

Designed for GNOME on Wayland. Window access is requested through the
xdg-desktop-portal ScreenCast API; captured frames remain in memory.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import threading
import time
import unittest
import uuid
from typing import Any, Callable, Optional

import cv2
import numpy as np

import gi

gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gst, Gtk  # noqa: E402


APP_ID = "io.github.kylewr.IClickerWatch"
VERSION = "0.1.0"
PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.Session"
SOURCE_TYPE_WINDOW = 2

SAMPLE_INTERVAL_MS = 200
PIXEL_DIFFERENCE = 25
REQUIRED_CHANGED_SAMPLES = 3
# The control is intentionally hidden: a change affecting roughly one percent
# of the window is enough to alert, while tiny codec/noise differences are not.
DEFAULT_SENSITIVITY = 1.0
ALARM_INTERVAL_SECONDS = 2.0


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class ChangeDetector:
    """Low-resolution, blurred change detector with a slowly moving baseline."""

    def __init__(self, sensitivity_percent: float = DEFAULT_SENSITIVITY) -> None:
        self.sensitivity = clamp(sensitivity_percent, 0.5, 40) / 100.0
        self.baseline: Optional[np.ndarray] = None
        self.changed_samples = 0
        self.latched = False
        self.last_ratio = 0.0

    def set_sensitivity(self, sensitivity_percent: float) -> None:
        self.sensitivity = clamp(sensitivity_percent, 0.5, 40) / 100.0

    @staticmethod
    def prepare(frame: np.ndarray) -> np.ndarray:
        height, width = frame.shape[:2]
        longest = max(height, width)
        if longest > 320:
            scale = 320.0 / longest
            frame = cv2.resize(frame, (max(1, round(width * scale)), max(1, round(height * scale))))
        if frame.ndim == 3:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        else:
            gray = frame
        return cv2.GaussianBlur(gray, (5, 5), 0)

    def reset(self, frame: Optional[np.ndarray] = None) -> None:
        self.baseline = None if frame is None else self.prepare(frame).astype(np.float32)
        self.changed_samples = 0
        self.latched = False
        self.last_ratio = 0.0

    def process(self, frame: np.ndarray) -> bool:
        if self.latched:
            return True
        current = self.prepare(frame)
        if self.baseline is None or self.baseline.shape != current.shape:
            self.reset(frame)
            return False
        difference = cv2.absdiff(current, cv2.convertScaleAbs(self.baseline))
        self.last_ratio = float(np.count_nonzero(difference >= PIXEL_DIFFERENCE)) / difference.size
        if self.last_ratio >= self.sensitivity:
            self.changed_samples += 1
            if self.changed_samples >= REQUIRED_CHANGED_SAMPLES:
                self.latched = True
        else:
            self.changed_samples = 0
            cv2.accumulateWeighted(current, self.baseline, 0.02)
        return self.latched

    def acknowledge(self, frame: np.ndarray) -> None:
        self.reset(frame)


class AlarmRepeater:
    def __init__(self, interval: float = ALARM_INTERVAL_SECONDS) -> None:
        self.interval = interval
        self.active = False
        self.next_due = math.inf

    def trigger(self, now: float) -> None:
        if not self.active:
            self.active = True
            self.next_due = now

    def due(self, now: float) -> bool:
        if not self.active or now < self.next_due:
            return False
        while self.next_due <= now:
            self.next_due += self.interval
        return True

    def stop(self) -> None:
        self.active = False
        self.next_due = math.inf


class AudioChime:
    """Generate and play a short two-tone PCM chime via the default audio sink."""

    def __init__(self) -> None:
        self._pcm = self._make_pcm()
        self._pipelines: set[Gst.Pipeline] = set()

    @staticmethod
    def _make_pcm() -> bytes:
        rate = 44_100

        def tone(frequency: float, duration: float) -> np.ndarray:
            count = int(rate * duration)
            phase = np.arange(count, dtype=np.float64) * (2 * np.pi * frequency / rate)
            envelope = np.ones(count)
            fade = min(int(rate * 0.012), count // 2)
            if fade:
                envelope[:fade] = np.linspace(0, 1, fade, endpoint=False)
                envelope[-fade:] = np.linspace(1, 0, fade, endpoint=False)
            return np.sin(phase) * envelope

        samples = np.concatenate(
            [tone(880.0, 0.14), np.zeros(int(rate * 0.045)), tone(1174.66, 0.18)]
        )
        return np.asarray(samples * 0.24 * 32767, dtype="<i2").tobytes()

    def play(self, on_error: Callable[[str], None]) -> None:
        try:
            pipeline = Gst.parse_launch(
                "appsrc name=source is-live=false format=time block=true "
                "! audio/x-raw,format=S16LE,channels=1,rate=44100,layout=interleaved "
                "! audioconvert ! audioresample ! autoaudiosink"
            )
            source = pipeline.get_by_name("source")
            bus = pipeline.get_bus()
            bus.add_signal_watch()

            def on_message(_bus: Gst.Bus, message: Gst.Message) -> None:
                if message.type == Gst.MessageType.ERROR:
                    error, _debug = message.parse_error()
                    on_error(str(error))
                    self._finish(pipeline)
                elif message.type == Gst.MessageType.EOS:
                    self._finish(pipeline)

            bus.connect("message", on_message)
            self._pipelines.add(pipeline)
            pipeline.set_state(Gst.State.PLAYING)
            buffer = Gst.Buffer.new_allocate(None, len(self._pcm), None)
            buffer.fill(0, self._pcm)
            buffer.pts = 0
            buffer.duration = Gst.util_uint64_scale(len(self._pcm) // 2, Gst.SECOND, 44_100)
            result = source.emit("push-buffer", buffer)
            source.emit("end-of-stream")
            if result != Gst.FlowReturn.OK:
                raise RuntimeError(f"audio pipeline returned {result.value_nick}")
        except Exception as error:
            on_error(str(error))

    def _finish(self, pipeline: Gst.Pipeline) -> None:
        if pipeline in self._pipelines:
            pipeline.get_bus().remove_signal_watch()
            pipeline.set_state(Gst.State.NULL)
            self._pipelines.discard(pipeline)

    def stop_all(self) -> None:
        for pipeline in list(self._pipelines):
            self._finish(pipeline)


class PortalError(RuntimeError):
    pass


class PortalCapture:
    """One xdg-desktop-portal screen-cast session feeding a GStreamer appsink."""

    def __init__(
        self,
        on_closed: Callable[[str], None],
        on_stream_error: Callable[[str], None],
    ) -> None:
        self.on_closed = on_closed
        self.on_stream_error = on_stream_error
        self.bus: Optional[Gio.DBusConnection] = None
        self.session_path: Optional[str] = None
        self.session_subscription: Optional[int] = None
        self.pipeline: Optional[Gst.Pipeline] = None
        self.pipewire_fd: Optional[int] = None
        self.frame_lock = threading.Lock()
        self.latest_frame: Optional[np.ndarray] = None
        self.closed = False

    @staticmethod
    def _options(**values: tuple[str, Any]) -> dict[str, GLib.Variant]:
        return {key: GLib.Variant(signature, value) for key, (signature, value) in values.items()}

    def _request(
        self, method: str, parameters: tuple[Any, ...], options: dict[str, GLib.Variant]
    ) -> dict[str, Any]:
        if self.bus is None:
            raise PortalError("D-Bus connection is unavailable")
        token = "icw" + uuid.uuid4().hex
        options = dict(options)
        options["handle_token"] = GLib.Variant("s", token)
        sender = self.bus.get_unique_name()[1:].replace(".", "_")
        expected_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        event = threading.Event()
        response: dict[str, Any] = {}

        def on_response(
            _connection: Gio.DBusConnection,
            _sender: str,
            _path: str,
            _interface: str,
            _signal: str,
            variant: GLib.Variant,
            _data: Any,
        ) -> None:
            code, results = variant.unpack()
            response["code"] = code
            response["results"] = results
            event.set()

        subscription = self.bus.signal_subscribe(
            PORTAL_BUS,
            REQUEST_IFACE,
            "Response",
            expected_path,
            None,
            Gio.DBusSignalFlags.NONE,
            on_response,
            None,
        )
        try:
            call_values = parameters + (options,)
            signature = "(" + "".join(
                "o" if isinstance(value, str) and value.startswith("/org/") else "s"
                for value in parameters
            ) + "a{sv})"
            reply = self.bus.call_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                SCREENCAST_IFACE,
                method,
                GLib.Variant(signature, call_values),
                GLib.VariantType.new("(o)"),
                Gio.DBusCallFlags.NONE,
                30_000,
                None,
            )
            returned_path = reply.unpack()[0]
            if returned_path != expected_path:
                self.bus.signal_unsubscribe(subscription)
                subscription = self.bus.signal_subscribe(
                    PORTAL_BUS,
                    REQUEST_IFACE,
                    "Response",
                    returned_path,
                    None,
                    Gio.DBusSignalFlags.NONE,
                    on_response,
                    None,
                )
            if not event.wait(300):
                raise PortalError(f"Timed out waiting for portal {method}")
        finally:
            self.bus.signal_unsubscribe(subscription)

        code = response.get("code", 2)
        if code == 1:
            raise PortalError("Window selection was cancelled")
        if code != 0:
            raise PortalError(f"The screen-capture portal rejected {method} (code {code})")
        return response.get("results", {})

    def open(self) -> None:
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        create = self._request(
            "CreateSession",
            (),
            self._options(session_handle_token=("s", "icw" + uuid.uuid4().hex)),
        )
        self.session_path = create["session_handle"]
        self.session_subscription = self.bus.signal_subscribe(
            PORTAL_BUS,
            SESSION_IFACE,
            "Closed",
            self.session_path,
            None,
            Gio.DBusSignalFlags.NONE,
            self._on_session_closed,
            None,
        )
        self._request(
            "SelectSources",
            (self.session_path,),
            self._options(
                types=("u", SOURCE_TYPE_WINDOW),
                multiple=("b", False),
                cursor_mode=("u", 1),
            ),
        )
        started = self._request("Start", (self.session_path, ""), {})
        streams = started.get("streams", [])
        if not streams:
            raise PortalError("The portal returned no video stream")
        node_id = int(streams[0][0])

        reply, fd_list = self.bus.call_with_unix_fd_list_sync(
            PORTAL_BUS,
            PORTAL_PATH,
            SCREENCAST_IFACE,
            "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (self.session_path, {})),
            GLib.VariantType.new("(h)"),
            Gio.DBusCallFlags.NONE,
            30_000,
            None,
            None,
        )
        self.pipewire_fd = fd_list.get(reply.unpack()[0])
        self._start_pipeline(node_id)

    def _start_pipeline(self, node_id: int) -> None:
        pipeline = Gst.parse_launch(
            f"pipewiresrc fd={self.pipewire_fd} path={node_id} do-timestamp=true "
            "! queue max-size-buffers=2 leaky=downstream "
            "! videoconvert ! video/x-raw,format=BGR "
            "! appsink name=framesink emit-signals=true max-buffers=1 drop=true sync=false"
        )
        sink = pipeline.get_by_name("framesink")
        sink.connect("new-sample", self._on_sample)
        bus = pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_bus_message)
        self.pipeline = pipeline
        result = pipeline.set_state(Gst.State.PLAYING)
        if result == Gst.StateChangeReturn.FAILURE:
            raise PortalError("GStreamer could not start the PipeWire video stream")

    def _on_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.ERROR
        caps = sample.get_caps()
        structure = caps.get_structure(0)
        width = structure.get_value("width")
        height = structure.get_value("height")
        buffer = sample.get_buffer()
        success, mapping = buffer.map(Gst.MapFlags.READ)
        if not success:
            return Gst.FlowReturn.ERROR
        try:
            raw = np.frombuffer(mapping.data, dtype=np.uint8)
            minimum_stride = width * 3
            if height <= 0 or raw.size < minimum_stride * height or raw.size % height:
                return Gst.FlowReturn.OK
            stride = raw.size // height
            if stride < minimum_stride:
                return Gst.FlowReturn.OK
            frame = raw.reshape(height, stride)[:, :minimum_stride].reshape(height, width, 3).copy()
            with self.frame_lock:
                self.latest_frame = frame
        finally:
            buffer.unmap(mapping)
        return Gst.FlowReturn.OK

    def _on_bus_message(self, _bus: Gst.Bus, message: Gst.Message) -> None:
        if message.type == Gst.MessageType.ERROR:
            error, _debug = message.parse_error()
            self.on_stream_error(str(error))
        elif message.type == Gst.MessageType.EOS and not self.closed:
            self.on_stream_error("The window-sharing stream ended")

    def _on_session_closed(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _interface: str,
        _signal: str,
        _parameters: GLib.Variant,
        _data: Any,
    ) -> None:
        if not self.closed:
            self.on_closed("Window sharing was stopped")

    def get_frame(self) -> Optional[np.ndarray]:
        with self.frame_lock:
            return None if self.latest_frame is None else self.latest_frame.copy()

    def close(self) -> None:
        self.closed = True
        if self.pipeline is not None:
            self.pipeline.get_bus().remove_signal_watch()
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
        if self.pipewire_fd is not None:
            try:
                os.close(self.pipewire_fd)
            except OSError:
                pass
            self.pipewire_fd = None
        if self.bus is not None and self.session_subscription is not None:
            self.bus.signal_unsubscribe(self.session_subscription)
            self.session_subscription = None
        if self.bus is not None and self.session_path is not None:
            try:
                self.bus.call_sync(
                    PORTAL_BUS,
                    self.session_path,
                    SESSION_IFACE,
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    2_000,
                    None,
                )
            except GLib.Error:
                pass
            self.session_path = None


class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, application: Gtk.Application) -> None:
        super().__init__(application=application, title="iClicker Watch")
        # Keep the app wide so the captured window is shown as a landscape
        # visualizer instead of a tall control panel.
        self.set_default_size(1000, 650)
        self.connect("close-request", self._on_close)

        self.detector = ChangeDetector()
        self.repeater = AlarmRepeater()
        self.audio = AudioChime()
        self.capture: Optional[PortalCapture] = None
        self.connected = False
        self.monitoring = False
        self.frame_size: Optional[tuple[int, int]] = None
        self.have_first_frame = False
        self.closing = False
        self.audio_error: Optional[str] = None

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.set_margin_top(16)
        root.set_margin_bottom(16)
        root.set_margin_start(16)
        root.set_margin_end(16)
        self.set_child(root)

        title = Gtk.Label(label="Watching the entire iClicker window")
        title.set_xalign(0)
        title.add_css_class("title-3")
        root.append(title)

        self.preview = Gtk.Picture()
        self.preview.set_content_fit(Gtk.ContentFit.CONTAIN)
        self.preview.set_hexpand(True)
        self.preview.set_vexpand(True)
        self.preview.set_size_request(900, 506)
        self.preview.add_css_class("card")
        root.append(self.preview)

        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.start_button = Gtk.Button(label="Start")
        self.start_button.add_css_class("suggested-action")
        self.start_button.set_sensitive(False)
        self.start_button.connect("clicked", self._on_start_stop)
        controls.append(self.start_button)
        self.ack_button = Gtk.Button(label="Acknowledge Alarm")
        self.ack_button.set_sensitive(False)
        self.ack_button.connect("clicked", self._on_acknowledge)
        controls.append(self.ack_button)
        root.append(controls)

        self.status = Gtk.Label(label="Waiting for window-sharing permission…")
        self.status.set_xalign(0)
        self.status.set_wrap(True)
        root.append(self.status)

        GLib.timeout_add(SAMPLE_INTERVAL_MS, self._tick)
        self._begin_capture()

    def _set_status(self, text: str) -> None:
        self.status.set_text(text)

    def _begin_capture(self) -> None:
        self.capture = PortalCapture(
            lambda reason: GLib.idle_add(self._capture_failed, reason),
            lambda reason: GLib.idle_add(self._capture_failed, reason),
        )

        def worker() -> None:
            try:
                assert self.capture is not None
                self.capture.open()
                GLib.idle_add(self._capture_ready)
            except Exception as error:
                GLib.idle_add(self._capture_failed, str(error))

        threading.Thread(target=worker, name="portal-setup", daemon=True).start()

    def _capture_ready(self) -> bool:
        if self.closing:
            return GLib.SOURCE_REMOVE
        self.connected = True
        self._set_status("Window shared. Waiting for the first frame…")
        return GLib.SOURCE_REMOVE

    def _capture_failed(self, reason: str) -> bool:
        if self.closing:
            return GLib.SOURCE_REMOVE
        self.connected = False
        self._stop_monitoring()
        if self.capture is not None:
            self.capture.close()
        self.start_button.set_sensitive(False)
        self._set_status(f"Capture unavailable: {reason}. Close and reopen the app to try again.")
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _preview_frame(frame: np.ndarray) -> np.ndarray:
        height, width = frame.shape[:2]
        scale = min(1.0, 960 / width, 540 / height)
        if scale < 1:
            return cv2.resize(frame, (round(width * scale), round(height * scale)))
        return frame

    def _show_frame(self, frame: np.ndarray) -> None:
        preview = self._preview_frame(frame)
        height, width = preview.shape[:2]
        rgb = cv2.cvtColor(preview, cv2.COLOR_BGR2RGB)
        data = GLib.Bytes.new(rgb.tobytes())
        pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
            data, GdkPixbuf.Colorspace.RGB, False, 8, width, height, width * 3
        )
        self.preview.set_paintable(Gdk.Texture.new_for_pixbuf(pixbuf))

    def _tick(self) -> bool:
        if self.closing or self.capture is None:
            return GLib.SOURCE_CONTINUE
        frame = self.capture.get_frame()
        if frame is None:
            return GLib.SOURCE_CONTINUE
        height, width = frame.shape[:2]
        if self.frame_size != (width, height):
            self.frame_size = (width, height)
            if self.monitoring:
                self.detector.reset(frame)
                self.repeater.stop()
                self.audio.stop_all()
                self.ack_button.set_sensitive(False)
                self._set_status("Window resized. Baseline reset; monitoring the entire window.")
        self._show_frame(frame)

        # Once the portal delivers its first frame, begin monitoring without
        # asking the user for another selection or setup step.
        if not self.have_first_frame:
            self.have_first_frame = True
            self.detector.reset(frame)
            self.monitoring = True
            self.start_button.set_label("Stop")
            self.start_button.set_sensitive(True)
            self._set_status("Monitoring the entire window for visual changes.")

        if not self.monitoring:
            return GLib.SOURCE_CONTINUE
        if not self.repeater.active and self.detector.process(frame):
            self.repeater.trigger(time.monotonic())
            self.ack_button.set_sensitive(True)
            self._set_status("ALARM: the window changed. Acknowledge or Stop to silence it.")
        if self.repeater.due(time.monotonic()):
            self.audio.play(self._on_audio_error)
        return GLib.SOURCE_CONTINUE

    def _on_start_stop(self, _button: Gtk.Button) -> None:
        if self.monitoring:
            self._stop_monitoring()
            self._set_status("Stopped. Press Start to monitor the entire window again.")
            return
        if self.capture is None:
            return
        frame = self.capture.get_frame()
        if frame is None:
            self._set_status("Waiting for a window frame…")
            return
        self.detector.reset(frame)
        self.repeater.stop()
        self.monitoring = True
        self.start_button.set_label("Stop")
        self.ack_button.set_sensitive(False)
        self.audio_error = None
        self._set_status("Monitoring the entire window for visual changes.")

    def _stop_monitoring(self) -> None:
        self.monitoring = False
        self.repeater.stop()
        self.audio.stop_all()
        self.detector.reset()
        self.start_button.set_label("Start")
        self.ack_button.set_sensitive(False)

    def _on_acknowledge(self, _button: Gtk.Button) -> None:
        if self.capture is None or not self.monitoring:
            return
        frame = self.capture.get_frame()
        if frame is None:
            self._stop_monitoring()
            return
        self.audio.stop_all()
        self.repeater.stop()
        self.detector.acknowledge(frame)
        self.ack_button.set_sensitive(False)
        self.audio_error = None
        self._set_status("Alarm acknowledged. Monitoring resumed with a new baseline.")

    def _on_audio_error(self, reason: str) -> None:
        if reason == self.audio_error:
            return
        self.audio_error = reason
        self._set_status(f"ALARM active, but audio playback failed: {reason}")

    def _on_close(self, _window: Gtk.Window) -> bool:
        self.closing = True
        self._stop_monitoring()
        if self.capture is not None:
            self.capture.close()
        return False


class IClickerWatchApplication(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID)
        self.window: Optional[MainWindow] = None

    def do_activate(self) -> None:
        if self.window is None:
            self.window = MainWindow(self)
        self.window.present()


class SelfTests(unittest.TestCase):
    def test_small_change_is_ignored(self) -> None:
        detector = ChangeDetector(15)
        baseline = np.zeros((100, 100, 3), dtype=np.uint8)
        detector.reset(baseline)
        changed = baseline.copy()
        changed[:20, :20] = 255  # 4%, below this test's configured threshold.
        for _ in range(5):
            self.assertFalse(detector.process(changed))

    def test_major_change_requires_three_samples_and_latches(self) -> None:
        detector = ChangeDetector(15)
        baseline = np.zeros((100, 100, 3), dtype=np.uint8)
        changed = baseline.copy()
        changed[:60, :60] = 255
        detector.reset(baseline)
        self.assertFalse(detector.process(changed))
        self.assertFalse(detector.process(changed))
        self.assertTrue(detector.process(changed))
        self.assertTrue(detector.process(baseline))

    def test_quiet_drift_updates_baseline_without_alarm(self) -> None:
        detector = ChangeDetector(15)
        frame = np.full((80, 80, 3), 80, dtype=np.uint8)
        detector.reset(frame)
        for value in range(81, 101):
            self.assertFalse(detector.process(np.full_like(frame, value)))

    def test_acknowledge_resets_latch(self) -> None:
        detector = ChangeDetector(15)
        old = np.zeros((60, 60, 3), dtype=np.uint8)
        new = np.full_like(old, 255)
        detector.reset(old)
        for _ in range(3):
            detector.process(new)
        self.assertTrue(detector.latched)
        detector.acknowledge(new)
        self.assertFalse(detector.latched)
        self.assertFalse(detector.process(new))

    def test_alarm_repeat_schedule_and_stop(self) -> None:
        alarm = AlarmRepeater(2.0)
        alarm.trigger(10.0)
        self.assertTrue(alarm.due(10.0))
        self.assertFalse(alarm.due(11.99))
        self.assertTrue(alarm.due(12.0))
        alarm.stop()
        self.assertFalse(alarm.due(14.0))

    def test_default_detects_small_window_ui_change(self) -> None:
        detector = ChangeDetector()
        baseline = np.zeros((100, 100, 3), dtype=np.uint8)
        changed = baseline.copy()
        changed[:20, :10] = 255  # A 2% UI change should be noticed.
        detector.reset(baseline)
        self.assertFalse(detector.process(changed))
        self.assertFalse(detector.process(changed))
        self.assertTrue(detector.process(changed))


def run_self_tests() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(SelfTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"iClicker Watch {VERSION}")
    parser.add_argument("--self-test", action="store_true", help="run noninteractive tests and exit")
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_tests()
    Gst.init(None)
    app = IClickerWatchApplication()
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    raise SystemExit(main())
