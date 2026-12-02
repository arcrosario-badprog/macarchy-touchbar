"""power: shutdown and reboot buttons that need a quick double tap."""
import os, time, weakref

from macarchy_touchbar.draw import Theme, codepoints_path
from macarchy_touchbar.widgets import Button

WINDOW = 0.6                 # seconds between the two taps
DOUBLE_REBOOT = True         # False = reboot with a single tap
DRYFLAG = os.path.expanduser("~/.config/macarchy-touchbar/power-dryrun")
DRYLOG = "/tmp/macarchy-power-test.log"
CMD = {
    "shutdown": ["sh", "-c", "busctl --user call org.kde.Shutdown /Shutdown org.kde.Shutdown logoutAndShutdown"
                             " || systemctl poweroff"],
    "reboot": ["sh", "-c", "busctl --user call org.kde.Shutdown /Shutdown org.kde.Shutdown logoutAndReboot"
                           " || systemctl reboot"],
}


def _names():
    try:
        return {ln.split()[0] for ln in open(codepoints_path()) if ln.strip()}
    except Exception:
        return None


def _pick(names, *cands):
    for n in cands:
        if names is None or n in names:
            return n
    return cands[-1]


class RebootButton(Button):
    ring, inner = "autorenew", "laptop_mac"

    def draw(self, cr, painter):
        r = self.rect
        painter.pill(cr, r, Theme.PILL_PRESSED if self.pressed else Theme.PILL)
        cx, cy = r.x + r.w / 2, r.y + r.h / 2
        painter.icon(cr, self.ring, cx, cy, size=46)
        painter.icon(cr, self.inner, cx, cy, size=20)
        if self.badge:
            cr.set_source_rgb(*Theme.ACCENT_RED)
            cr.arc(r.right - 10, r.y + 10, 6, 0, 6.2832)
            cr.fill()


class GuardButton(Button):
    """A normal button that only fires on a quick double tap; the first tap shows the red dot."""
    module = None

    def on_tap(self, x, y):
        if self.module:
            self.module.guard(self)
        else:
            super().on_tap(x, y)


class Module:
    def setup(self, api):
        self.api = api
        self.widgets = weakref.WeakSet()
        self._armed = {}
        names = _names()
        self.icons = {"ring": _pick(names, "autorenew", "sync"),
                      "inner": _pick(names, "laptop_mac", "computer", "laptop"),
                      "power": _pick(names, "power_settings_new", "power")}
        api.widget("shutdown", self.shutdown_w)
        api.widget("reboot", self.reboot_w)
        api.widget("guard", self.guard_w)

    def teardown(self):
        pass

    def shutdown_w(self, api, **p):
        w = Button(api, icon=self.icons["power"], _kind="shutdown", on_tap=lambda: self._tap("shutdown"), **p)
        self.widgets.add(w)
        return w

    def reboot_w(self, api, **p):
        w = RebootButton(api, _kind="reboot", on_tap=lambda: self._tap("reboot"), **p)
        w.ring, w.inner = self.icons["ring"], self.icons["inner"]
        self.widgets.add(w)
        return w

    def _tap(self, name):
        now = time.monotonic()
        need_double = DOUBLE_REBOOT if name == "reboot" else True
        t = self._armed.get(name)
        if not need_double or (t is not None and now - t <= WINDOW):
            self._armed.pop(name, None)
            self._mark(name, False)
            self._fire(name)
            return
        self._armed[name] = now
        self._mark(name, True)
        self.api.after(WINDOW + 0.05, lambda: self._expire(name))

    def _expire(self, name):
        t = self._armed.get(name)
        if t is not None and time.monotonic() - t > WINDOW:
            self._armed.pop(name, None)
            self._mark(name, False)

    def _mark(self, name, on):
        for w in list(self.widgets):
            if w.params.get("_kind") == name:
                w.badge = on
                w.invalidate()

    def _fire(self, name):
        if os.path.exists(DRYFLAG):             # test mode: only write a line, do not power anything off
            self.api.run_detached(["sh", "-c", "echo %s >> %s" % (name, DRYLOG)])
            return
        self.api.run_detached(CMD[name])

    def guard_w(self, api, **p):
        w = GuardButton(api, **p)
        w.module = self
        self.widgets.add(w)
        return w

    def guard(self, w):
        now = time.monotonic()
        t = self._armed.get(id(w))
        if t is not None and now - t <= WINDOW:
            self._armed.pop(id(w), None)
            w.badge = False
            w.invalidate()
            Button.on_tap(w, 0, 0)
            return
        self._armed[id(w)] = now
        w.badge = True
        w.invalidate()
        self.api.after(WINDOW + 0.05, lambda: self._guard_expire(w))

    def _guard_expire(self, w):
        t = self._armed.get(id(w))
        if t is not None and time.monotonic() - t > WINDOW:
            self._armed.pop(id(w), None)
            w.badge = False
            w.invalidate()
