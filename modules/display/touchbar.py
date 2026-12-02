"""display: brightness and keyboard sliders, night light, auto-brightness."""
import os
import threading
import time
import weakref

from gi.repository import Gio, GLib

from macarchy_touchbar.log import log as _log
from macarchy_touchbar.widgets import Button, Slider

_proxy = None


def _session_proxy():
    global _proxy
    if _proxy is None:
        _proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SYSTEM, Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES, None,
            "org.freedesktop.login1", "/org/freedesktop/login1/session/auto",
            "org.freedesktop.login1.Session", None)
    return _proxy


def set_brightness(subsystem, name, value):
    """logind SetBrightness: what brightnessctl does, without the process."""
    try:
        _session_proxy().call_sync("SetBrightness", GLib.Variant("(ssu)", (subsystem, name, int(value))),
                                   Gio.DBusCallFlags.NONE, 200, None)
        return True
    except GLib.Error:
        return False


def _read(path, default=0):
    try:
        with open(path) as f:
            return int(f.read().strip() or default)
    except (OSError, ValueError):
        return default


_STOP = ("__stop__", "__stop__")


class BrightnessWriter:
    """One background thread; per device only the latest requested value is written.

    logind SetBrightness on apple-panel-bl takes ~44 ms per call (D-Bus or
    brightnessctl, doesn't matter -- the panel itself is slow). Calling it
    synchronously from a slider's on_change blocks the event loop for that
    long on every drag step, so touch tracking lags. This moves the write off
    the loop: drags just record the latest wanted value, and the writer
    thread drains it at whatever pace the hardware allows.
    """
    def __init__(self, setter, on_error=None):
        self.setter, self.on_error = setter, on_error
        self._pending = {}                 # (subsystem, name) -> value
        self._cv = threading.Condition()
        self._busy = 0
        self._thread = threading.Thread(target=self._run, name="brightness-writer", daemon=True)
        self._thread.start()

    def set(self, subsystem, name, value):
        with self._cv:
            self._pending[(subsystem, name)] = int(value)
            self._cv.notify()

    def stop(self):
        """Ask the writer thread to exit and wait briefly for it (teardown)."""
        with self._cv:
            self._pending[_STOP] = 0
            self._cv.notify_all()
        self._thread.join(0.5)

    def _run(self):
        while True:
            with self._cv:
                while not self._pending:
                    self._cv.wait()
                key, value = self._pending.popitem()
                if key == _STOP:
                    self._pending.clear()
                    self._cv.notify_all()
                    return
                subsystem, name = key
                self._busy += 1
            try:
                try:
                    ok = self.setter(subsystem, name, value)
                except Exception:
                    ok = False
                if not ok and self.on_error:
                    self.on_error(subsystem, name)
            finally:
                with self._cv:
                    self._busy -= 1
                    self._cv.notify_all()

    def drain(self, timeout=2.0):
        """Wait until nothing is pending or in flight (tests)."""
        with self._cv:
            return self._cv.wait_for(lambda: not self._pending and self._busy == 0, timeout)


class Module:
    MAIN_DIR = "/sys/class/backlight/apple-panel-bl"
    MAIN_DEV = "apple-panel-bl"
    KBD_DIR = "/sys/class/leds/kbd_backlight"
    KBD_DEV = "kbd_backlight"
    RUNTIME = None
    SETTER = staticmethod(set_brightness)

    @staticmethod
    def _find(root, want, default):
        """First entry of a /sys/class directory accepted by want(name), else default."""
        try:
            for name in sorted(os.listdir(root)):
                if want(name):
                    return name
        except OSError:
            pass
        return default

    def setup(self, api):
        self.api = api
        # Device names differ per Mac: apple-panel-bl and kbd_backlight on Apple silicon,
        # intel_backlight and :white:kbd_backlight on T2. The defaults win when they exist;
        # appletb_backlight is the Touch Bar's own backlight, never the screen.
        if not os.path.isdir(self.MAIN_DIR):
            self.MAIN_DEV = self._find("/sys/class/backlight", lambda n: not n.startswith("appletb"), self.MAIN_DEV)
            self.MAIN_DIR = "/sys/class/backlight/" + self.MAIN_DEV
        if not os.path.isdir(self.KBD_DIR):
            self.KBD_DEV = self._find("/sys/class/leds", lambda n: "kbd_backlight" in n, self.KBD_DEV)
            self.KBD_DIR = "/sys/class/leds/" + self.KBD_DEV
        self.widgets = weakref.WeakSet()
        self.night = False
        self.auto = False
        self._last_log = 0.0
        # look up SETTER on the class at call time: tests patch it on the
        # class after setup() has already run and this writer already exists
        self.writer = BrightnessWriter(lambda *a: type(self).SETTER(*a), on_error=self._log_write_error)
        api.widget("brightness", self.brightness)
        api.widget("keyboard", self.keyboard)
        api.widget("nightlight", self.nightlight)
        api.widget("extbright", self.extbright)
        self._ext, self._ext_want, self._ext_busy = [], None, False
        api.widget("auto", self.autobright)
        api.widget("tbbright", self.tb_slider)
        api.widget("tbauto", self.tb_auto_btn)
        self.tb_auto, self.tb_manual, self._tb_last = True, 1, None
        try:
            self.TB_DEV = next((n for n in sorted(os.listdir("/sys/class/backlight")) if n.startswith("appletb")), None)
        except OSError:
            self.TB_DEV = None
        api.every(2, self.tb_sync)
        api.after(1, self.tb_sync)
        api.watch_file(os.path.join(self.MAIN_DIR, "brightness"), self.refresh)
        api.watch_file(os.path.join(self.KBD_DIR, "brightness"), self.refresh)
        api.every(5, self.refresh)
        api.every(2, self.poll_ext)
        api.every(30, self.poll_night)
        api.after(0, self.poll_night)

    def teardown(self):
        self.writer.stop()

    def _log_write_error(self, subsystem, name):
        """Called from the writer thread on a failed write; throttled to once per 10 s.

        Runs off the event loop, so it must not touch self.api (Api/Gio/GLib
        objects aren't meant to be driven from another thread): use
        time.monotonic() and the module-level logger directly instead.
        """
        now = time.monotonic()
        if now - self._last_log >= 10:
            self._last_log = now
            _log(f"[{self.api.id}] logind SetBrightness({subsystem}, {name}) failed")

    def _runtime(self):
        return self.RUNTIME or os.environ.get("XDG_RUNTIME_DIR") or "/tmp"

    def refresh(self):
        main = _read(f"{self.MAIN_DIR}/brightness") / max(1, _read(f"{self.MAIN_DIR}/max_brightness", 1))
        kbd = _read(f"{self.KBD_DIR}/brightness") / max(1, _read(f"{self.KBD_DIR}/max_brightness", 255))
        rt = self._runtime()
        self.auto = os.path.exists(f"{rt}/macarchy-als.pid") and not os.path.exists(f"{rt}/macarchy-als.paused")
        for w in list(self.widgets):
            if w.params.get("_kind") == "brightness" and not w.pressed:
                w.set_value(main)
            elif w.params.get("_kind") == "keyboard" and not w.pressed:
                w.set_value(kbd)
            elif w.params.get("_kind") == "auto" and w.active != self.auto:
                w.active = self.auto
                w.invalidate()
            elif w.params.get("_kind") == "night" and w.active != self.night:
                w.active = self.night
                w.invalidate()

    # --- Touch Bar backlight: follows the screen, or a manual level -----------
    # The bar has levels 0..2. Level 0 (dark) is never set from here: a dark bar
    # could not show the slider or the way back. Auto: screen >= TB_SPLIT -> 2, below -> 1.
    TB_SPLIT = 0.35

    def _tb_target(self):
        if not self.tb_auto:
            return self.tb_manual
        main = _read(f"{self.MAIN_DIR}/brightness") / max(1, _read(f"{self.MAIN_DIR}/max_brightness", 1))
        return 2 if main >= self.TB_SPLIT else 1

    def tb_sync(self):
        if not self.TB_DEV:
            return
        d = f"/sys/class/backlight/{self.TB_DEV}"
        mx = max(1, _read(f"{d}/max_brightness", 2))
        want = min(mx, self._tb_target())
        cur = _read(f"{d}/brightness", 0)
        # cur == 0: the bar is asleep, leave it alone. cur == mx: the kernel just woke it
        # to full. cur == _tb_last: it is still where we put it. Anything else (the
        # kernel's own dim) is not ours to undo.
        if cur > 0 and cur != want and (cur == mx or cur == self._tb_last):
            self._tb_last = want
            self.writer.set("backlight", self.TB_DEV, want)
        for w in list(self.widgets):
            kind = w.params.get("_kind")
            if kind == "tbbright" and not w.pressed:
                w.set_value(1.0 if want >= 2 else 0.0)
            elif kind == "tbauto" and w.active != self.tb_auto:
                w.active = self.tb_auto
                w.invalidate()

    def tb_slider(self, api, **p):
        w = Slider(api, min_icon="backlight_low", max_icon="backlight_high", _kind="tbbright",
                   on_change=self.tb_set, **p)
        self.widgets.add(w)
        api.after(0, self.tb_sync)
        return w

    def tb_set(self, v):
        self.tb_auto = False
        self.tb_manual = 2 if v >= 0.5 else 1
        self.api.after(0, self.tb_sync)
        self.api.after(0.4, self.tb_sync)       # again once the finger is up, to snap the knob

    def tb_auto_btn(self, api, **p):
        def tap():
            self.tb_auto = True
            self.tb_sync()
        w = Button(api, icon="brightness_auto", on_tap=tap, _kind="tbauto", active=self.tb_auto, **p)
        self.widgets.add(w)
        return w

    # --- external screens: one slider for every non-internal display (KDE PowerDevil) ---
    EXTDISPLAYS = os.path.expanduser("~/.local/bin/macarchy-extdisplays")

    def extbright(self, api, **p):
        w = Slider(api, min_icon="brightness_low", max_icon="brightness_high", _kind="extbright",
                   on_change=self.set_ext, **p)
        self.widgets.add(w)
        api.after(0, self.poll_ext)
        return w

    def poll_ext(self):
        if not any(w.params.get("_kind") == "extbright" for w in list(self.widgets)):
            return          # slider not on the bar: nothing to ask
        self.api.run([self.EXTDISPLAYS], on_done=self._on_ext)

    def _on_ext(self, rc, out):
        shown = []
        for line in (out or "").strip().split("\n"):
            parts = line.split()
            if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit() and int(parts[2]) > 0:
                shown.append((parts[0], int(parts[1]), int(parts[2])))
        self._ext = shown
        if shown:
            for w in list(self.widgets):
                if w.params.get("_kind") == "extbright" and not w.pressed:
                    w.set_value(shown[0][1] / shown[0][2])
        self._ext_flush()

    def set_ext(self, v):
        self._ext_want = v
        self._ext_flush()

    def _ext_flush(self):
        # latest value only, one write in flight at a time (DDC is slow)
        if self._ext_busy or self._ext_want is None or not self._ext:
            return
        v, self._ext_want, self._ext_busy = self._ext_want, None, True

        def done(rc, out):
            self._ext_busy = False
            self._ext_flush()
        calls = ";".join(
            "busctl --user call org.kde.ScreenBrightness /org/kde/ScreenBrightness/%s "
            "org.kde.ScreenBrightness.Display SetBrightness iu %d 1" % (n, max(mx // 100, round(v * mx)))
            for n, _cur, mx in self._ext)
        self.api.run(["sh", "-c", calls], on_done=done)

    def poll_night(self):
        def done(rc, out):
            try:
                self.night = int(out.strip()) < 6000
            except ValueError:
                self.night = False
            self.refresh()
        done(1, "")

    def brightness(self, api, **p):
        main_max = _read(f"{self.MAIN_DIR}/max_brightness", 509)
        w = Slider(api, min_icon="brightness_low", max_icon="brightness_high", _kind="brightness",
                   # floor at 2 %: 0 would switch the panel off and leave a black screen
                   on_change=lambda v: self.writer.set("backlight", self.MAIN_DEV,
                                                       max(round(v * main_max), main_max // 50)),
                   **p)
        self.widgets.add(w)
        return w

    def keyboard(self, api, **p):
        kbd_max = _read(f"{self.KBD_DIR}/max_brightness", 255)
        w = Slider(api, min_icon="keyboard", max_icon="keyboard", _kind="keyboard",
                   on_change=lambda v: self.writer.set("leds", self.KBD_DEV, round(v * kbd_max)),
                   **p)
        self.widgets.add(w)
        return w

    def nightlight(self, api, **p):
        def tap():
            api.run_detached("omarchy toggle nightlight")
            api.after(1.0, self.poll_night)
        w = Button(api, icon="bedtime", tint=api.theme.ACCENT_ORANGE, on_tap=tap, _kind="night", **p)
        self.widgets.add(w)
        return w

    def autobright(self, api, **p):
        def tap():
            api.run_detached("macarchy-als toggle")
            api.after(0.5, self.refresh)
        w = Button(api, icon="brightness_auto", on_tap=tap, _kind="auto", **p)
        self.widgets.add(w)
        return w
