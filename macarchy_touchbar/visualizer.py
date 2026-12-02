"""Audio spectrum drawn behind the bar while something is playing (parec + Goertzel, no numpy)."""
import array, math, os, subprocess, time
from .draw import Theme

RATE, N, BANDS, FPS = 16000, 400, 32, 14
FLAG = os.path.expanduser("~/.config/macarchy-touchbar/no-visualizer")


def _log(*a):
    print("[visualizer]", *a, flush=True)


class Visualizer:
    def __init__(self, loop, invalidate):
        self.loop, self.invalidate = loop, invalidate
        self.proc, self.buf, self.last, self.idle = None, bytearray(), 0.0, 0
        self.levels, self.peak, self.decay = [0.0] * BANDS, 8.0, None
        self.win = [0.5 - 0.5 * math.cos(2 * math.pi * i / (N - 1)) for i in range(N)]
        lo, hi = 60.0, 6000.0
        self.coef = [2 * math.cos(2 * math.pi * lo * (hi / lo) ** ((i + 0.5) / BANDS) / RATE) for i in range(BANDS)]
        loop.every(2.0, self._poll)

    def _playing(self):
        try:
            out = subprocess.run(["pactl", "list", "sink-inputs"], capture_output=True, text=True, timeout=1).stdout
        except Exception:
            return False
        return "Corked: no" in out

    def _poll(self):
        if self._playing():
            self.idle = 0
            if self.proc is None:
                self._spawn()
        else:
            self.idle += 1
            if self.proc is not None and self.idle >= 2:
                self._stop()

    def _spawn(self):
        try:
            self.proc = subprocess.Popen(
                ["parec", "-d", "@DEFAULT_MONITOR@", "--format=s16le", "--rate=%d" % RATE,
                 "--channels=1", "--latency-msec=40"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            fd = self.proc.stdout.fileno()
            os.set_blocking(fd, False)
            self.loop.add_fd(fd, self._readable)
            if self.decay:
                self.decay.cancel()
                self.decay = None
            _log("capture started")
        except Exception as e:
            _log("cannot start parec:", repr(e))
            self.proc = None

    def _stop(self):
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            self.loop.remove_fd(p.stdout.fileno())
        except Exception:
            pass
        try:
            p.kill()
            p.wait(timeout=1)
            p.stdout.close()
        except Exception:
            pass
        self.buf.clear()
        if self.decay is None:
            self.decay = self.loop.every(1.0 / FPS, self._fall)
        _log("capture stopped")

    def _fall(self):
        self.levels = [l * 0.75 for l in self.levels]
        if max(self.levels) < 0.02:
            self.levels = [0.0] * BANDS
            if self.decay:
                self.decay.cancel()
                self.decay = None
        self.invalidate()

    def _readable(self, *a):
        if self.proc is None:
            return
        try:
            data = os.read(self.proc.stdout.fileno(), 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self._stop()
            return
        self.buf += data
        if len(self.buf) > 4 * N:
            del self.buf[:-4 * N]
        now = time.monotonic()
        if now - self.last >= 1.0 / FPS and len(self.buf) >= 2 * N:
            self.last = now
            self._frame()

    def _frame(self):
        x = array.array("h")
        x.frombytes(bytes(self.buf[-2 * N:]))
        if math.sqrt(sum(v * v for v in x) / N) < 40:
            target = [0.0] * BANDS
        else:
            xs = [v * w for v, w in zip(x, self.win)]
            vals = []
            for i, c in enumerate(self.coef):
                s1 = s2 = 0.0
                for v in xs:
                    s1, s2 = v + c * s1 - s2, s1
                m = math.sqrt(max(0.0, s1 * s1 + s2 * s2 - c * s1 * s2)) / N
                vals.append(math.sqrt(m * (1 + 2.0 * i / BANDS)))
            self.peak = max(8.0, self.peak * 0.99, max(vals))
            target = [min(1.0, v / self.peak) for v in vals]
        self.levels = [max(t, l * 0.82) if t < l else l + (t - l) * 0.7 for t, l in zip(target, self.levels)]
        self.invalidate()

    def draw(self, cr, width, height):
        if max(self.levels) < 0.02:
            return
        col = getattr(Theme, "ACCENT_GREEN", None)
        if not (isinstance(col, (tuple, list)) and len(col) >= 3):
            col = (0.12, 0.84, 0.38)
        cr.set_source_rgba(col[0], col[1], col[2], 0.35)
        bw = width / BANDS
        for i, l in enumerate(self.levels):
            h = max(2.0, l * height * 0.95)
            cr.rectangle(i * bw + 1, height - h, bw - 2, h)
        cr.fill()
