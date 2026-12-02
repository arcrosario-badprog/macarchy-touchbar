"""firefox: strip of Firefox tabs (icon + title) read from its session file; a tap switches tab."""
import glob, json, os, time, weakref

from macarchy_touchbar.draw import Theme
from macarchy_touchbar.geometry import Rect
from macarchy_touchbar.widgets import Widget

READER = os.path.expanduser("~/.local/bin/macarchy-fftabs-read")
GAP, MINW, MAXW = 8, 150, 300
XW = 44  # width of the close zone at the right of each tab
PLUSW = 70  # width of the new-tab button after the last tab


class Strip(Widget):
    stretch = 1

    def __init__(self, api=None, on_pick=None, on_close=None, on_new=None, **p):
        super().__init__(api, **p)
        self.tabs, self.sel, self._pick, self._close, self._new = [], 0, on_pick, on_close, on_new

    def measure(self):
        return 200

    def set_tabs(self, tabs, sel):
        if tabs != self.tabs or sel != self.sel:
            self.tabs, self.sel = tabs, sel
            self.invalidate()

    def _plan(self):
        r, n = self.rect, len(self.tabs)
        if not n or r is None or not r.w:
            return []
        avail = r.w - PLUSW - GAP
        shown = min(n, max(1, int((avail + GAP) // (MINW + GAP))))
        first = 0
        if n > shown:
            first = min(max(0, (self.sel - 1) - shown // 2), n - shown)
        w = min(MAXW, (avail - GAP * (shown - 1)) / shown)
        return [(first + i, Rect(r.x + i * (w + GAP), r.y, w, r.h)) for i in range(shown)]

    def _plus(self):
        r = self.rect
        if r is None or not r.w:
            return None
        plan = self._plan()
        x = (plan[-1][1].x + plan[-1][1].w + GAP) if plan else r.x
        return Rect(x, r.y, PLUSW, r.h)

    def draw(self, cr, painter):
        for i, slot in self._plan():
            t = self.tabs[i]
            painter.pill(cr, slot, Theme.ACCENT_BLUE if i + 1 == self.sel else Theme.PILL)
            ic = Rect(slot.x + 10, slot.y + (slot.h - 30) / 2, 30, 30)
            if not (t.get("icon") and painter.image(cr, t["icon"], ic, radius=6)):
                painter.icon(cr, "language", ic.x + 15, ic.y + 15, size=28, tint=Theme.FG)
            title = t.get("title") or t.get("url") or ""
            maxc = max(4, int((slot.w - 60 - XW) / 10.5))
            if len(title) > maxc:
                title = title[:maxc - 1] + "\u2026"
            painter.text(cr, title, Rect(slot.x + 48, slot.y, slot.w - 56 - XW, slot.h), align="left")
            painter.icon(cr, "close", slot.x + slot.w - XW / 2, slot.y + slot.h / 2, size=22, tint=Theme.FG)
        pr = self._plus()
        if pr:
            painter.pill(cr, pr, Theme.PILL)
            painter.icon(cr, "add", pr.x + pr.w / 2, pr.y + pr.h / 2, size=28, tint=Theme.FG)

    def on_tap(self, x, y):
        pr = self._plus()
        if pr and pr.contains(x, y):
            if self._new:
                self._new()
            return
        for i, slot in self._plan():
            if slot.contains(x, y):
                if x >= slot.x + slot.w - XW and self._close:
                    self._close(i + 1)
                elif self._pick:
                    self._pick(i + 1)
                return


class Module:
    def setup(self, api):
        self.api = api
        self.widgets = weakref.WeakSet()
        self.tabs, self.sel, self.mtime = [], 0, 0
        self._busy = self._force = False
        self._sf = None
        self._last = 0.0
        api.widget("tabs", self.tabs_widget)
        api.every(1, self.poll)

    def teardown(self):
        pass

    def tabs_widget(self, api, **p):
        w = Strip(api, on_pick=self.go, on_close=self.close, on_new=self.new, _kind="tabs", **p)
        w.tabs, w.sel = self.tabs, self.sel
        self.widgets.add(w)
        self._force = True
        api.after(0, self.poll)
        return w

    def _session(self):
        if self._sf and os.path.exists(self._sf):
            return self._sf
        c = glob.glob(os.path.expanduser("~/.config/mozilla/**/sessionstore-backups/recovery.jsonlz4"), recursive=True) + \
            glob.glob(os.path.expanduser("~/.mozilla/**/sessionstore-backups/recovery.jsonlz4"), recursive=True)
        self._sf = max(c, key=os.path.getmtime) if c else None
        return self._sf

    def poll(self):
        if self._busy:
            return
        sf = self._session()
        if not sf:
            return
        try:
            m = os.path.getmtime(sf)
        except OSError:
            return
        if m == self.mtime and not self._force:
            return
        now = time.monotonic()
        # group closed: keep the list warm, but not more than once every 10 s
        if not len(self.widgets) and not self._force and now - self._last < 10:
            return
        self._last = now
        self._force, self._busy = False, True

        def done(rc, out):
            self._busy = False
            try:
                d = json.loads(out or "{}")
            except ValueError:
                return
            if rc != 0 or "tabs" not in d:
                return
            self.mtime, self.tabs, self.sel = d.get("mtime", m), d["tabs"], d.get("selected", 0)
            for w in list(self.widgets):
                w.set_tabs(self.tabs, self.sel)
        self.api.run([READER], on_done=done)

    def go(self, k):
        n, cur = len(self.tabs), self.sel
        if k == cur or not 1 <= k <= n:
            return
        if k <= 8:
            self.api.keys(["LeftAlt", str(k)])
        elif k == n:
            self.api.keys(["LeftAlt", "9"])
        else:
            key = "PageDown" if k > cur else "PageUp"
            for i in range(abs(k - cur)):
                self.api.after(0.08 * i, lambda kk=key: self.api.keys(["LeftCtrl", kk]))
        self.sel = k            # the session file catches up within ~15 s
        for w in list(self.widgets):
            w.set_tabs(self.tabs, self.sel)

    def close(self, k):
        n, cur = len(self.tabs), self.sel
        if n <= 1 or not 1 <= k <= n:
            return              # never close the last tab: that would close the window
        delay = 0.0
        if k != cur:
            steps = abs(k - cur) if (k > 8 and k != n) else 0
            delay = 0.08 * steps + 0.25
            self.go(k)
        self.api.after(delay, lambda: self._do_close(k))

    def _do_close(self, k):
        self.api.keys(["LeftCtrl", "W"])
        self.tabs = [t for i, t in enumerate(self.tabs) if i != k - 1]
        self.sel = min(k, len(self.tabs))       # Firefox usually selects the right neighbour
        for w in list(self.widgets):
            w.set_tabs(self.tabs, self.sel)

    def new(self):
        self.api.keys(["LeftCtrl", "T"])
        self.tabs = self.tabs + [{"title": "New Tab", "url": "about:newtab", "icon": None, "pinned": False}]
        self.sel = len(self.tabs)
        for w in list(self.widgets):
            w.set_tabs(self.tabs, self.sel)
