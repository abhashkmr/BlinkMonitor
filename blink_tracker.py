"""
Blink Monitor - tray app (Windows + macOS)

Install:  ./venv/bin/python -m pip install -r requirements.txt
Run:      ./venv/bin/python blink_tracker.py
Test:     ./venv/bin/python blink_tracker.py --test     (short timers, nothing saved)
Dock:     ./venv/bin/python blink_tracker.py --dock     (macOS: turn the Dock icon back on)

- Tray / menu-bar icon shows status: green ok, yellow getting close, red needs action, gray idle.
- macOS Dock icon (on by default) shows the same status colour: click it for today's stats,
  right-click it for the full menu. Handy when the menu-bar icon is hidden behind the notch.
- Low blink rate  -> small fading toast in the bottom-right corner.
- Too long on screen -> every screen dims, with a countdown, Snooze and Skip buttons.
- Blink detection learns your open-eye level (auto threshold) and ignores long eye closures.
- "Today's stats" shows screen time, blink rate through the day, breaks and the last 7 days.
- "Camera view" shows the live eye tracking so you can check that blinks are counted.
- Settings: ~/.blink_monitor/settings.json
- History:  ~/.blink_monitor/history.db   (per-minute counts only - camera frames are never saved)
"""
import argparse
import json
import math
import signal
import sqlite3
import subprocess
import sys
import time
from collections import deque
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

import cv2
import mediapipe as mp
import numpy as np
from PySide6.QtCore import (
    QObject, QPointF, QPropertyAnimation, QRectF, Qt, QThread, QTimer, Signal, Slot,
)
from PySide6.QtGui import (
    QAction, QColor, QCursor, QFont, QGuiApplication, QIcon, QImage, QPainter,
    QPainterPath, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel, QMenu, QPushButton,
    QSizePolicy, QSystemTrayIcon, QToolTip, QVBoxLayout, QWidget,
)

RIGHT_EYE = [33, 160, 158, 133, 153, 144]
LEFT_EYE = [362, 385, 387, 263, 373, 380]
MIN_BLINK_S = 0.05      # shorter dips are landmark jitter, not blinks
MAX_BLINK_S = 1.5       # longer closures (resting, looking down) are not blinks
REOPEN_FACTOR = 1.08    # eye must open a bit past the threshold to end a blink (no double counts)
BASELINE_SAMPLES = 600  # ~20 s of frames used to learn your open-eye level
HISTORY_DAYS = 90       # older history is deleted on start

DATA_DIR = Path.home() / ".blink_monitor"
SETTINGS_PATH = DATA_DIR / "settings.json"
HISTORY_PATH = DATA_DIR / "history.db"
DEFAULTS = {
    "window_min": 3.0,        # minutes used to measure blink rate
    "min_rate": 8.0,          # warn below this many blinks/min
    "screen_limit_min": 20.0, # continuous screen minutes before a break
    "grace_s": 30.0,          # seconds without a face before the session resets
    "cooldown_min": 3.0,      # minutes between repeated blink warnings
    "break_s": 20.0,          # break countdown seconds
    "snooze_min": 5.0,        # snooze length for the break overlay
    "auto_threshold": True,   # learn the eye-closed threshold from your open-eye level
    "auto_ratio": 0.75,       # auto threshold = this x your open-eye level
    "ear_threshold": 0.21,    # eye-closed threshold when auto is off
    "camera": 0.0,
    "sound": True,
    "show_in_dock": True,     # macOS: Dock icon with the menu (menu-bar icons can hide behind the notch)
}
IS_MAC = sys.platform == "darwin"

# Dark UI tokens shared by every window.
INK = {
    "page": "#0d0d0d", "surface": "#1a1a19", "raised": "#2c2c2a", "raised_hover": "#383835",
    "border": "rgba(255,255,255,0.10)", "text": "#f0efec", "text2": "#c3c2b7", "muted": "#898781",
    "grid": "#2c2c2a", "axis": "#383835", "series": "#3987e5", "series_hover": "#6da7ec",
    "warning": "#fab219",
}
COLORS = {"green": "#2ea043", "yellow": "#d4a72c", "red": "#d1242f", "gray": "#6e7681"}


# ------------------------------------------------------------------ helpers
def load_settings():
    s = dict(DEFAULTS)
    try:
        if SETTINGS_PATH.exists():
            s.update(json.loads(SETTINGS_PATH.read_text()))
            print(f"[settings] loaded {SETTINGS_PATH}")
        else:
            print(f"[settings] no file at {SETTINGS_PATH}, using defaults")
    except Exception as e:
        print(f"[settings] could not read {SETTINGS_PATH}: {e}")
    return s


def save_settings(s):
    try:
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_PATH.write_text(json.dumps(s, indent=2))
    except Exception as e:
        print(f"[settings] could not save: {e}")


def play_sound():
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["afplay", "/System/Library/Sounds/Glass.aiff"])
        elif sys.platform == "win32":
            import winsound
            winsound.MessageBeep()
        else:
            QApplication.beep()
    except Exception:
        QApplication.beep()


def day_range(d):
    """Epoch seconds [start, end) of a local calendar day."""
    start = datetime.combine(d, dtime.min)
    return int(start.timestamp()), int((start + timedelta(days=1)).timestamp())


def fmt_duration(seconds):
    minutes = int(seconds // 60)
    if minutes < 1:
        return "<1m" if seconds > 0 else "0m"
    h, m = divmod(minutes, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def per_minute(blinks, face_s, min_face_s=60):
    """Blinks per minute of face time, or None when there is too little data."""
    return blinks / (face_s / 60.0) if face_s >= min_face_s else None


def nice_scale(top, ticks=4):
    """Round axis maximum and tick step (1/2/5 x 10^n) covering `top`."""
    raw = max(top, 1e-9) / ticks
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 5, 10) if m * mag >= raw)
    return step * math.ceil(top / step), step


def active_screen():
    return QGuiApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()


def set_dock_icon_visible(visible):
    """macOS: show or hide this app's Dock icon at runtime (the NSApp activation policy).

    Talks to the Objective-C runtime through ctypes, so no extra packages are needed.
    Must run after QApplication exists. Returns True when the change was applied.
    """
    if not IS_MAC:
        return False
    try:
        import ctypes
        import ctypes.util
        objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        # objc_msgSend must be called through a prototype matching each method (arm64).
        send_obj = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(
            ("objc_msgSend", objc))
        send_long = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(
            ("objc_msgSend", objc))
        nsapp = send_obj(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
        # NSApplicationActivationPolicyRegular = 0 (Dock icon), Accessory = 1 (menu bar only)
        return bool(send_long(nsapp, objc.sel_registerName(b"setActivationPolicy:"), 0 if visible else 1))
    except Exception as e:
        print(f"[dock] could not change the Dock icon: {e}")
        return False


def font(px, weight=QFont.Weight.Normal):
    f = QFont()
    f.setPixelSize(px)
    f.setWeight(weight)
    return f


def align(*flags):
    out = flags[0]
    for f in flags[1:]:
        out |= f
    return out


AL = Qt.AlignmentFlag


# ----------------------------------------------------------------- detector
def ear(pts):
    v1 = np.linalg.norm(pts[1] - pts[5])
    v2 = np.linalg.norm(pts[2] - pts[4])
    h = np.linalg.norm(pts[0] - pts[3])
    return (v1 + v2) / (2.0 * h)


class BlinkCounter:
    """Turns a stream of eye-openness (EAR) values into blinks. Pure logic, no camera.

    The eye-closed threshold adapts to the person: it is a fraction of the median EAR
    over the last ~20 s (eyes are open almost all the time, so the median is the
    open-eye level). A blink must last MIN_BLINK_S..MAX_BLINK_S, so landmark jitter and
    long closures are ignored, independent of the camera frame rate.
    """

    def __init__(self, settings):
        self.s = settings
        self.values = deque(maxlen=BASELINE_SAMPLES)
        self.baseline = None
        self.closed_since = None
        self._n = 0

    @property
    def closed(self):
        return self.closed_since is not None

    def threshold(self):
        if self.s["auto_threshold"] and self.baseline is not None:
            return float(np.clip(self.baseline * self.s["auto_ratio"], 0.10, 0.35))
        return float(self.s["ear_threshold"])

    def reset(self):
        self.closed_since = None

    def update(self, value, t):
        """Feed one EAR sample taken at time t. Returns True when a blink just ended."""
        self.values.append(value)
        self._n += 1
        if len(self.values) >= 30 and (self.baseline is None or self._n % 15 == 0):
            self.baseline = float(np.median(self.values))

        thr = self.threshold()
        if self.closed_since is None:
            if value < thr:
                self.closed_since = t
            return False
        if value < thr * REOPEN_FACTOR:
            return False  # still closed, or not clearly open yet
        duration = t - self.closed_since
        self.closed_since = None
        return MIN_BLINK_S <= duration <= MAX_BLINK_S


class Detector(QThread):
    """Reads the webcam and emits blink / face-presence events. Frames are never saved."""
    sample = Signal(bool, float)                  # face_found, seconds since last frame
    blink = Signal()
    error = Signal(str)
    preview = Signal(QImage, float, float, bool)  # mirrored frame, EAR (-1 = no face), threshold, closed

    def __init__(self, settings):
        super().__init__()
        self.s = settings
        self.paused = False
        self.preview_on = False   # only render frames while the camera window is open
        self.counter = BlinkCounter(settings)
        self._running = True

    def stop(self):
        self._running = False

    def run(self):
        face_mesh = mp.solutions.face_mesh.FaceMesh(
            max_num_faces=1, refine_landmarks=True,
            min_detection_confidence=0.5, min_tracking_confidence=0.5,
        )
        cap, cap_index = None, None
        last = time.time()
        error_sent = False
        failed_reads = 0
        try:
            while self._running:
                if self.paused:
                    if cap is not None:
                        cap.release()  # turns the camera light off while paused
                        cap = None
                    self.counter.reset()
                    self.msleep(300)
                    continue

                wanted = int(self.s["camera"])
                if cap is not None and (wanted != cap_index or failed_reads > 50):
                    cap.release()  # camera changed in settings, or stopped delivering frames
                    cap = None
                if cap is None:
                    cap = cv2.VideoCapture(wanted)
                    if not cap.isOpened():
                        cap.release()
                        cap = None
                        if not error_sent:
                            self.error.emit("Could not open the webcam. Check camera permission.")
                            error_sent = True
                        self.msleep(3000)
                        continue
                    cap_index, error_sent, failed_reads = wanted, False, 0
                    last = time.time()

                ok, frame = cap.read()
                if not ok:
                    failed_reads += 1
                    self.msleep(100)
                    continue
                failed_reads = 0

                now = time.time()
                dt = min(now - last, 1.0)
                last = now

                h, w = frame.shape[:2]
                if w > 480:  # downscale to keep CPU low
                    frame = cv2.resize(frame, (480, int(h * 480 / w)))
                    h, w = frame.shape[:2]

                result = face_mesh.process(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                found = bool(result.multi_face_landmarks)
                value, eyes = -1.0, ()
                if found:
                    lm = result.multi_face_landmarks[0].landmark
                    eyes = [np.array([[lm[i].x * w, lm[i].y * h] for i in idx])
                            for idx in (RIGHT_EYE, LEFT_EYE)]
                    value = float((ear(eyes[0]) + ear(eyes[1])) / 2)
                    if self.counter.update(value, now):
                        self.blink.emit()
                else:
                    self.counter.reset()

                self.sample.emit(found, dt)
                if self.preview_on:
                    image = self._render(frame, eyes, self.counter.closed)
                    self.preview.emit(image, value, self.counter.threshold(), self.counter.closed)
        finally:
            if cap is not None:
                cap.release()
            face_mesh.close()

    @staticmethod
    def _render(frame, eyes, closed):
        color = (72, 72, 230) if closed else (110, 215, 110)  # BGR: red closed, green open
        for pts in eyes:
            cv2.polylines(frame, [pts.astype(np.int32)], True, color, 2, cv2.LINE_AA)
        rgb = cv2.cvtColor(cv2.flip(frame, 1), cv2.COLOR_BGR2RGB)
        h, w = rgb.shape[:2]
        return QImage(rgb.data, w, h, 3 * w, QImage.Format.Format_RGB888).copy()


# ------------------------------------------------------------------ monitor
class Monitor(QObject):
    """Turns raw events into warnings."""
    low_blink = Signal(float)   # blinks per minute
    break_due = Signal(float)   # minutes on screen

    def __init__(self, settings):
        super().__init__()
        self.s = settings
        self.blink_times = deque()
        self.face_dts = deque()
        self.face_total = 0.0
        self.session_start = None
        self.last_face = None
        self.last_low_alert = 0.0
        self.break_snooze_until = 0.0
        self.alerts_snoozed_until = 0.0
        self.break_active = False
        self.overlay_active = False

    # --- events from the detector
    @Slot()
    def on_blink(self):
        self.blink_times.append(time.time())

    @Slot(bool, float)
    def on_sample(self, face, dt):
        now = time.time()
        s = self.s
        if face:
            self.face_dts.append((now, dt))
            self.face_total += dt
            self.last_face = now
            if self.session_start is None:
                self.session_start = now
        elif self.last_face is not None and now - self.last_face > s["grace_s"]:
            self.session_start = None  # you were away long enough: counts as a break

        window_s = s["window_min"] * 60
        while self.blink_times and now - self.blink_times[0] > window_s:
            self.blink_times.popleft()
        while self.face_dts and now - self.face_dts[0][0] > window_s:
            self.face_total -= self.face_dts.popleft()[1]
        if not self.face_dts:
            self.face_total = 0.0

        if now < self.alerts_snoozed_until:
            return

        rate = self.rate()
        if (rate is not None and rate < s["min_rate"]
                and not self.overlay_active
                and now - self.last_low_alert > s["cooldown_min"] * 60):
            self.last_low_alert = now
            self.low_blink.emit(rate)

        if (not self.break_active and self.session_start
                and now - self.session_start >= s["screen_limit_min"] * 60
                and now >= self.break_snooze_until):
            self.break_active = True
            self.break_due.emit((now - self.session_start) / 60)

    # --- queries
    def rate(self):
        window_s = self.s["window_min"] * 60
        if self.face_total < 0.8 * window_s:  # not enough data yet
            return None
        return len(self.blink_times) / (self.face_total / 60.0)

    def session_seconds(self):
        return time.time() - self.session_start if self.session_start else 0.0

    # --- actions
    def reset(self):
        """Forget the current measurement window and session (used when pausing)."""
        self.blink_times.clear()
        self.face_dts.clear()
        self.face_total = 0.0
        self.session_start = None

    def break_done(self):
        self.session_start = None
        self.break_active = False
        self.overlay_active = False

    def break_snoozed(self):
        self.break_snooze_until = time.time() + self.s["snooze_min"] * 60
        self.break_active = False
        self.overlay_active = False

    def break_skipped(self):
        self.break_snooze_until = time.time() + self.s["screen_limit_min"] * 60
        self.break_active = False
        self.overlay_active = False

    def snooze_all(self, minutes):
        self.alerts_snoozed_until = time.time() + minutes * 60


# ------------------------------------------------------------------ history
class History(QObject):
    """Per-minute blink counts and break events in SQLite. Camera frames are never stored.

    A QObject so detector signals arrive on the main thread (SQLite is single-threaded here).
    """

    def __init__(self, path):
        super().__init__()
        self.db = self._open(path)
        self.minute = None
        self.blinks = 0
        self.face_s = 0.0

    @staticmethod
    def _open(path):
        schema = """
            CREATE TABLE IF NOT EXISTS minutes(
                ts INTEGER PRIMARY KEY, blinks INTEGER NOT NULL, face_s REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS events(ts REAL NOT NULL, kind TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
        """
        cutoff = time.time() - HISTORY_DAYS * 86400
        try:
            if str(path) != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(str(path))
            db.executescript(schema)
            db.execute("DELETE FROM minutes WHERE ts < ?", (cutoff,))
            db.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            db.commit()
            return db
        except (sqlite3.Error, OSError) as e:
            print(f"[history] could not open {path}: {e}; keeping history in memory only")
            db = sqlite3.connect(":memory:")
            db.executescript(schema)
            return db

    # --- recording
    @Slot()
    def on_blink(self):
        self.add_blink(time.time())

    @Slot(bool, float)
    def on_sample(self, face, dt):
        self.add_sample(face, dt, time.time())

    def add_blink(self, now):
        self._roll(now)
        self.blinks += 1

    def add_sample(self, face, dt, now):
        self._roll(now)
        if face:
            self.face_s += dt

    def log(self, kind, now=None):
        self.db.execute("INSERT INTO events(ts, kind) VALUES(?, ?)", (now or time.time(), kind))
        self.db.commit()

    def _roll(self, now):
        minute = int(now // 60) * 60
        if minute != self.minute:
            self.flush()
            self.minute = minute

    def flush(self):
        if self.minute is not None and (self.blinks or self.face_s > 0):
            self.db.execute(
                "INSERT INTO minutes(ts, blinks, face_s) VALUES(?, ?, ?) "
                "ON CONFLICT(ts) DO UPDATE SET blinks = blinks + excluded.blinks, "
                "face_s = face_s + excluded.face_s",
                (self.minute, self.blinks, self.face_s))
            self.db.commit()
        self.blinks, self.face_s = 0, 0.0

    def close(self):
        self.flush()
        self.db.close()

    # --- queries (epoch seconds, [start, end))
    def totals(self, start, end):
        self.flush()
        blinks, face_s = self.db.execute(
            "SELECT COALESCE(SUM(blinks), 0), COALESCE(SUM(face_s), 0) "
            "FROM minutes WHERE ts >= ? AND ts < ?", (start, end)).fetchone()
        return int(blinks), float(face_s)

    def event_counts(self, start, end):
        rows = self.db.execute(
            "SELECT kind, COUNT(*) FROM events WHERE ts >= ? AND ts < ? GROUP BY kind",
            (start, end)).fetchall()
        return dict(rows)

    def buckets(self, start, end, size):
        """{bucket index: (blinks, face_s)} for fixed-size buckets counted from start."""
        self.flush()
        rows = self.db.execute(
            "SELECT (ts - ?) / ? AS b, SUM(blinks), SUM(face_s) FROM minutes "
            "WHERE ts >= ? AND ts < ? GROUP BY b", (start, size, start, end)).fetchall()
        return {int(b): (int(bl), float(fs)) for b, bl, fs in rows}


# ----------------------------------------------------------------------- UI
def floating_flags(extra=Qt.WindowType(0)):
    return (Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool | extra)


BUTTON_CSS = (
    f"QPushButton{{background:{INK['raised']};color:{INK['text']};border:none;border-radius:8px;"
    "padding:8px 18px;font-size:14px;}"
    f"QPushButton:hover{{background:{INK['raised_hover']};}}"
)


class Toast(QWidget):
    """Small non-intrusive message that fades out. Does not steal focus."""

    def __init__(self, title, text, ms=5000):
        super().__init__()
        self.setWindowFlags(floating_flags(Qt.WindowType.WindowDoesNotAcceptFocus))
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)

        frame = QFrame()
        frame.setObjectName("toast")
        frame.setStyleSheet(
            f"#toast{{background:rgba(26,26,25,240);border:1px solid {INK['border']};"
            "border-radius:12px;}"
            f"QLabel{{color:{INK['text']};background:transparent;}}"
        )
        t = QLabel(title)
        t.setStyleSheet("font-size:15px;font-weight:bold;")
        m = QLabel(text)
        m.setWordWrap(True)
        m.setStyleSheet(f"font-size:13px;color:{INK['text2']};")
        inner = QVBoxLayout(frame)
        inner.setContentsMargins(16, 12, 16, 12)
        inner.addWidget(t)
        inner.addWidget(m)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(frame)
        self.setFixedWidth(340)
        self.adjustSize()

        area = active_screen().availableGeometry()
        self.move(area.right() - self.width() - 20, area.bottom() - self.height() - 20)

        self._anim = QPropertyAnimation(self, b"windowOpacity")
        self._anim.setDuration(600)
        self._anim.setStartValue(1.0)
        self._anim.setEndValue(0.0)
        self._anim.finished.connect(self.close)
        QTimer.singleShot(ms, self._anim.start)

    def show_toast(self):
        self.show()
        self.raise_()


class DimWindow(QWidget):
    """Plain dim layer for the screens that don't show the break card."""

    def __init__(self, screen):
        super().__init__()
        self.setWindowFlags(floating_flags())
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self.setGeometry(screen.geometry())

    def paintEvent(self, _event):
        QPainter(self).fillRect(self.rect(), QColor(0, 0, 0, 170))


class CountdownRing(QWidget):
    """Seconds left, with a ring that empties smoothly."""

    def __init__(self, total):
        super().__init__()
        self.total = max(float(total), 1.0)
        self.remaining = self.total
        self.setFixedSize(150, 150)

    def set_remaining(self, seconds):
        self.remaining = max(seconds, 0.0)
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(8, 8, self.width() - 16, self.height() - 16)
        pen = QPen(QColor(INK["axis"]), 8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(r, 0, 360 * 16)
        pen.setColor(QColor(INK["series"]))
        p.setPen(pen)
        p.drawArc(r, 90 * 16, int(-360 * 16 * self.remaining / self.total))
        p.setPen(QColor(INK["text"]))
        p.setFont(font(48, QFont.Weight.Bold))
        p.drawText(self.rect(), AL.AlignCenter, str(math.ceil(self.remaining)))


class BreakOverlay(QWidget):
    """Dims every screen with a countdown card on the active one.

    Emits `finished` exactly once with "done", "snoozed" or "skipped".
    """
    finished = Signal(str)

    def __init__(self, seconds, snooze_min, minutes_on_screen):
        super().__init__()
        self.setWindowFlags(floating_flags())
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        screen = active_screen()
        self.setGeometry(screen.geometry())
        self.dims = [DimWindow(sc) for sc in QApplication.screens()
                     if sc.geometry() != screen.geometry()]
        self._finished = False
        self.deadline = time.monotonic() + float(seconds)

        card = QFrame()
        card.setObjectName("card")
        card.setStyleSheet(
            f"#card{{background:{INK['surface']};border:1px solid {INK['border']};"
            "border-radius:20px;}"
            f"QLabel{{color:{INK['text']};background:transparent;}}" + BUTTON_CSS
        )
        title = QLabel("Time for a break")
        title.setAlignment(AL.AlignCenter)
        title.setStyleSheet("font-size:28px;font-weight:bold;")
        if minutes_on_screen >= 1:
            lead = f"You've been at the screen for {minutes_on_screen:.0f} minutes.\n"
        else:
            lead = ""
        sub = QLabel(lead + "Look at something about 20 feet (6 m) away.\nBlink slowly a few times.")
        sub.setAlignment(AL.AlignCenter)
        sub.setStyleSheet(f"font-size:16px;color:{INK['text2']};")
        self.ring = CountdownRing(seconds)

        snooze = QPushButton(f"Snooze {snooze_min:g} min")
        skip = QPushButton("Skip")
        snooze.clicked.connect(lambda: self._finish("snoozed"))
        skip.clicked.connect(lambda: self._finish("skipped"))
        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(snooze)
        buttons.addWidget(skip)
        buttons.addStretch()

        ring_row = QHBoxLayout()
        ring_row.addStretch()
        ring_row.addWidget(self.ring)
        ring_row.addStretch()

        inner = QVBoxLayout(card)
        inner.setContentsMargins(50, 36, 50, 36)
        inner.setSpacing(14)
        inner.addWidget(title)
        inner.addWidget(sub)
        inner.addLayout(ring_row)
        inner.addLayout(buttons)

        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(card)
        row.addStretch()
        outer = QVBoxLayout(self)
        outer.addStretch()
        outer.addLayout(row)
        outer.addStretch()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(50)

    def show_all(self):
        for d in self.dims:
            d.show()
        self.show()
        self.raise_()
        self.activateWindow()

    def paintEvent(self, _event):
        QPainter(self).fillRect(self.rect(), QColor(0, 0, 0, 170))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._finish("skipped")

    def _tick(self):
        remaining = self.deadline - time.monotonic()
        self.ring.set_remaining(remaining)
        if remaining <= 0:
            self._finish("done")

    def _finish(self, outcome):
        if self._finished:
            return
        self._finished = True
        self.timer.stop()
        for d in self.dims:
            d.close()
        self.close()
        self.finished.emit(outcome)


class SettingsDialog(QDialog):
    FIELDS = [
        ("window_min", "Blink-rate window (min)", 0.5, 30, 0.5),
        ("min_rate", "Warn below (blinks/min)", 1, 30, 1),
        ("screen_limit_min", "Break after (min on screen)", 1, 180, 1),
        ("grace_s", "Away time that counts as a break (s)", 5, 600, 5),
        ("cooldown_min", "Repeat blink warning every (min)", 0.5, 60, 0.5),
        ("break_s", "Break countdown (s)", 5, 300, 5),
        ("snooze_min", "Snooze length (min)", 1, 60, 1),
        ("auto_ratio", "Eye-closed level (x your open-eye level)", 0.50, 0.95, 0.01),
        ("ear_threshold", "Fixed eye-closed threshold (EAR)", 0.10, 0.40, 0.01),
        ("camera", "Camera index", 0, 9, 1),
    ]

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Blink Monitor settings")
        form = QFormLayout(self)
        self.widgets = {}
        self.auto = QCheckBox("Learn the eye-closed level automatically")
        self.auto.setChecked(bool(settings["auto_threshold"]))
        self.auto.setToolTip("Recommended. Adapts to your eyes, camera and lighting.\n"
                             "Lower the level if blinks are counted when they shouldn't be.")
        for key, label, lo, hi, step in self.FIELDS:
            if key == "auto_ratio":
                form.addRow(self.auto)
            box = QDoubleSpinBox()
            box.setRange(lo, hi)
            box.setSingleStep(step)
            box.setDecimals(2 if step < 0.5 else (1 if step < 1 else 0))
            box.setValue(float(settings[key]))
            form.addRow(label, box)
            self.widgets[key] = box
        self.sound = QCheckBox("Play a sound with warnings")
        self.sound.setChecked(bool(settings["sound"]))
        form.addRow(self.sound)
        self.dock = None
        if IS_MAC:
            self.dock = QCheckBox("Show Dock icon (click: stats, right-click: menu)")
            self.dock.setChecked(bool(settings["show_in_dock"]))
            self.dock.setToolTip("Keeps Blink Monitor reachable when the menu-bar icon\n"
                                 "is hidden behind the notch or by a full menu bar.")
            form.addRow(self.dock)
        hint = QLabel("Tip: open “Camera view” from the menu to check blink detection.")
        hint.setStyleSheet("color:gray;font-size:11px;")
        form.addRow(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.auto.toggled.connect(self._sync)
        self._sync()

    def _sync(self):
        auto = self.auto.isChecked()
        self.widgets["auto_ratio"].setEnabled(auto)
        self.widgets["ear_threshold"].setEnabled(not auto)

    def values(self):
        out = {key: box.value() for key, box in self.widgets.items()}
        out["auto_threshold"] = self.auto.isChecked()
        out["sound"] = self.sound.isChecked()
        if self.dock is not None:
            out["show_in_dock"] = self.dock.isChecked()
        return out


# ------------------------------------------------------------------- charts
def draw_bar(p, r, color):
    """Column with a 4px rounded data end and a square baseline end."""
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(color))
    radius = min(4.0, r.width() / 2, r.height())
    if radius < 1:
        p.drawRect(r)
        return
    path = QPainterPath()
    path.addRoundedRect(r, radius, radius)
    p.drawPath(path)
    p.drawRect(QRectF(r.left(), r.bottom() - radius, r.width(), radius))


class BarChart(QWidget):
    """Single-series column chart with hover tooltips and an optional reference line."""

    def __init__(self, empty_text="No data yet"):
        super().__init__()
        self.setMouseTracking(True)
        self.setMinimumHeight(170)
        self.empty_text = empty_text
        self.bars = []      # [(value or None, tooltip)]
        self.labels = {}    # {index: (label, sublabel)}
        self.ref = None     # reference value drawn as a line
        self.hover = None

    def set_data(self, bars, labels, ref=None):
        self.bars, self.labels, self.ref = bars, labels, ref
        self.update()

    def _plot(self):
        has_sub = any(sub for _, sub in self.labels.values())
        plot = QRectF(34, 8, self.width() - 34 - 6, self.height() - 8 - (34 if has_sub else 20))
        return plot, plot.width() / max(len(self.bars), 1)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        plot, slot = self._plot()
        values = [v for v, _ in self.bars if v is not None]
        vmax, step = nice_scale(max(values + [(self.ref or 0) * 1.25, 10]))
        y = lambda v: plot.bottom() - min(v, vmax) / vmax * plot.height()

        p.setFont(font(10))
        for i in range(int(round(vmax / step)) + 1):
            v = i * step
            yy = round(y(v)) + 0.5
            p.setPen(QPen(QColor(INK["axis"] if i == 0 else INK["grid"]), 1))
            p.drawLine(QPointF(plot.left(), yy), QPointF(plot.right(), yy))
            p.setPen(QColor(INK["muted"]))
            p.drawText(QRectF(0, yy - 7, plot.left() - 6, 14), align(AL.AlignRight, AL.AlignVCenter), f"{v:g}")

        bw = max(2.0, min(24.0, slot - 2.0))  # <=24px, 2px surface gap between neighbours
        for i, (v, _) in enumerate(self.bars):
            if v is None or v <= 0:
                continue
            top = y(v)
            x = plot.left() + i * slot + (slot - bw) / 2
            color = INK["series_hover"] if i == self.hover else INK["series"]
            draw_bar(p, QRectF(x, top, bw, plot.bottom() - top), color)

        if self.ref is not None and values:
            yy = round(y(self.ref)) + 0.5
            p.setPen(QPen(QColor(INK["warning"]), 1.5))
            p.drawLine(QPointF(plot.left(), yy), QPointF(plot.right(), yy))

        for i, (text, sub) in self.labels.items():
            cx = plot.left() + (i + 0.5) * slot
            p.setPen(QColor(INK["text2"]))
            p.setFont(font(10))
            p.drawText(QRectF(cx - 40, plot.bottom() + 4, 80, 14), align(AL.AlignHCenter, AL.AlignTop), text)
            if sub:
                p.setPen(QColor(INK["muted"]))
                p.drawText(QRectF(cx - 40, plot.bottom() + 18, 80, 14), align(AL.AlignHCenter, AL.AlignTop), sub)

        if not values:
            p.setFont(font(12))
            box = QRectF(p.fontMetrics().boundingRect(self.empty_text)).adjusted(-10, -4, 10, 4)
            box.moveCenter(plot.center())
            p.fillRect(box, QColor(INK["surface"]))
            p.setPen(QColor(INK["muted"]))
            p.drawText(box, AL.AlignCenter, self.empty_text)

    def mouseMoveEvent(self, event):
        plot, slot = self._plot()
        x = event.position().x()
        i = int((x - plot.left()) // slot) if plot.left() <= x < plot.right() else None
        if i is not None and not 0 <= i < len(self.bars):
            i = None
        if i != self.hover:
            self.hover = i
            self.update()
        if i is None:
            QToolTip.hideText()
        else:
            QToolTip.showText(event.globalPosition().toPoint(), self.bars[i][1], self)

    def leaveEvent(self, _event):
        self.hover = None
        QToolTip.hideText()
        self.update()


def line_key(color, text):
    """Legend entry: a short colored line followed by text in the secondary ink."""
    label = QLabel(f"<span style='color:{color};font-size:14px'>&#9472;&#9472;</span>&nbsp;"
                   f"<span style='color:{INK['text2']}'>{text}</span>")
    label.setTextFormat(Qt.TextFormat.RichText)
    return label


class StatTile(QFrame):
    def __init__(self, label):
        super().__init__()
        self.setObjectName("tile")
        name = QLabel(label)
        name.setObjectName("tileLabel")
        self.value = QLabel("–")
        self.value.setObjectName("tileValue")
        self.sub = QLabel("")
        self.sub.setObjectName("tileSub")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 12)
        lay.setSpacing(2)
        lay.addWidget(name)
        lay.addWidget(self.value)
        lay.addWidget(self.sub)

    def set(self, value, sub=""):
        self.value.setText(value)
        self.sub.setText(sub)


WINDOW_CSS = f"""
#window {{ background:{INK['page']}; }}
QLabel {{ color:{INK['text']}; background:transparent; }}
#tile, #panel {{ background:{INK['surface']}; border:1px solid {INK['border']}; border-radius:10px; }}
#tileLabel {{ color:{INK['text2']}; font-size:12px; }}
#tileValue {{ font-size:22px; font-weight:600; }}
#tileSub, #note {{ color:{INK['muted']}; font-size:11px; }}
#h1 {{ font-size:20px; font-weight:600; }}
#h2 {{ font-size:13px; font-weight:600; }}
#muted {{ color:{INK['muted']}; font-size:12px; }}
"""


def panel(title, key, body):
    frame = QFrame()
    frame.setObjectName("panel")
    heading = QLabel(title)
    heading.setObjectName("h2")
    head = QHBoxLayout()
    head.addWidget(heading)
    head.addStretch()
    if key is not None:
        head.addWidget(key)
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(14, 12, 14, 10)
    lay.setSpacing(8)
    lay.addLayout(head)
    lay.addWidget(body)
    return frame


class StatsWindow(QWidget):
    BUCKET_S = 15 * 60

    def __init__(self, history, settings):
        super().__init__()
        self.history, self.s = history, settings
        self.setWindowTitle("Blink Monitor – stats")
        self.setObjectName("window")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet(WINDOW_CSS)
        self.resize(720, 640)

        title = QLabel("Today")
        title.setObjectName("h1")
        self.date_label = QLabel()
        self.date_label.setObjectName("muted")
        top = QHBoxLayout()
        top.addWidget(title)
        top.addStretch()
        top.addWidget(self.date_label)

        self.tiles = {
            "screen": StatTile("Screen time"),
            "rate": StatTile("Average blink rate"),
            "breaks": StatTile("Breaks taken"),
            "alerts": StatTile("Blink reminders"),
        }
        tiles = QGridLayout()
        tiles.setSpacing(10)
        for i, tile in enumerate(self.tiles.values()):
            tiles.addWidget(tile, 0, i)

        self.today_chart = BarChart("No screen time recorded yet today")
        self.week_chart = BarChart("No history yet")
        self.today_key = line_key(INK["warning"], "")
        self.week_key = line_key(INK["warning"], "")

        note = QLabel("Blinks per minute of time your face was in view. Only counts are stored "
                      "on this computer – never camera images.")
        note.setObjectName("note")
        note.setWordWrap(True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(12)
        lay.addLayout(top)
        lay.addLayout(tiles)
        lay.addWidget(panel("Blink rate today · 15-minute blocks", self.today_key, self.today_chart), 3)
        lay.addWidget(panel("Last 7 days · average blink rate", self.week_key, self.week_chart), 2)
        lay.addWidget(note)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)

    def showEvent(self, event):
        self.refresh()
        self.timer.start(30_000)
        super().showEvent(event)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def refresh(self):
        h, s = self.history, self.s
        today = date.today()
        start, end = day_range(today)
        self.date_label.setText(today.strftime("%A, %d %B"))
        key_text = f"warning level {s['min_rate']:g}/min"
        for key in (self.today_key, self.week_key):
            key.setText(f"<span style='color:{INK['warning']};font-size:14px'>&#9472;&#9472;</span>&nbsp;"
                        f"<span style='color:{INK['text2']}'>{key_text}</span>")

        # --- last 7 days (also feeds the screen-time average)
        week_bars, week_labels, past_screen = [], {}, []
        for i, back in enumerate(range(6, -1, -1)):
            d = today - timedelta(days=back)
            d0, d1 = day_range(d)
            blinks, face_s = h.totals(d0, d1)
            breaks = h.event_counts(d0, d1).get("break_done", 0)
            rate = per_minute(blinks, face_s)
            if back and face_s > 0:
                past_screen.append(face_s)
            tip = f"{d:%A %d %b}\n"
            tip += (f"{rate:.0f} blinks/min average" if rate is not None else "Not enough data")
            tip += f"\n{fmt_duration(face_s)} on screen · {breaks} breaks taken"
            week_bars.append((rate, tip))
            week_labels[i] = ("Today" if back == 0 else d.strftime("%a"),
                              fmt_duration(face_s) if face_s > 0 else "–")
        self.week_chart.set_data(week_bars, week_labels, s["min_rate"])

        # --- tiles
        blinks, face_s = h.totals(start, end)
        events = h.event_counts(start, end)
        rate = per_minute(blinks, face_s)
        avg_screen = sum(past_screen) / len(past_screen) if past_screen else None
        self.tiles["screen"].set(fmt_duration(face_s),
                                 f"7-day avg {fmt_duration(avg_screen)}" if avg_screen else "face in view")
        self.tiles["rate"].set(f"{rate:.0f} /min" if rate is not None else "–",
                               f"warning below {s['min_rate']:g}/min")
        self.tiles["breaks"].set(str(events.get("break_done", 0)),
                                 f"{events.get('break_snoozed', 0)} snoozed · "
                                 f"{events.get('break_skipped', 0)} skipped")
        self.tiles["alerts"].set(str(events.get("low_blink", 0)), "low-blink warnings")

        # --- today in 15-minute blocks, from the first hour with data to now (at least 4 hours)
        size = self.BUCKET_S
        per_hour = 3600 // size
        rows = h.buckets(start, end, size)
        now_b = int((time.time() - start) // size)
        first = (min(min(rows), now_b) // per_hour) * per_hour if rows else (now_b // per_hour) * per_hour
        last = max(now_b, first + 4 * per_hour - 1)
        hours_per_label = 1 if last - first < 12 * per_hour else (2 if last - first < 18 * per_hour else 3)
        bars, labels = [], {}
        for i, b in enumerate(range(first, last + 1)):
            bl, fs = rows.get(b, (0, 0.0))
            t0 = datetime.fromtimestamp(start + b * size)
            t1 = t0 + timedelta(seconds=size)
            rate_b = per_minute(bl, fs)
            tip = f"{t0:%H:%M}–{t1:%H:%M}\n"
            if rate_b is not None:
                tip += f"{rate_b:.0f} blinks/min · {fmt_duration(fs)} on screen"
            elif fs > 0:
                tip += f"Only {fmt_duration(fs)} on screen – too little to measure"
            else:
                tip += "No screen time"
            bars.append((rate_b, tip))
            if b % (per_hour * hours_per_label) == 0:
                labels[i] = (t0.strftime("%H:%M"), "")
        self.today_chart.set_data(bars, labels, s["min_rate"])


class EarTrace(QWidget):
    """Eye openness over the last few seconds, with the eye-closed threshold and blinks."""
    SPAN_S = 10.0
    Y_MAX = 0.45

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(130)
        self.samples = deque()   # (t, ear or None, threshold)
        self.blinks = deque()

    def clear(self):
        self.samples.clear()
        self.blinks.clear()
        self.update()

    def add(self, t, value, threshold):
        self.samples.append((t, value if value >= 0 else None, threshold))
        while self.samples and t - self.samples[0][0] > self.SPAN_S:
            self.samples.popleft()
        while self.blinks and t - self.blinks[0] > self.SPAN_S:
            self.blinks.popleft()
        self.update()

    def mark_blink(self, t):
        self.blinks.append(t)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        plot = QRectF(34, 24, self.width() - 34 - 8, self.height() - 24 - 6)
        now = self.samples[-1][0] if self.samples else time.time()
        x = lambda t: plot.right() - (now - t) / self.SPAN_S * plot.width()
        y = lambda v: plot.bottom() - min(max(v, 0.0), self.Y_MAX) / self.Y_MAX * plot.height()

        p.setFont(font(10))
        for i, v in enumerate((0.0, 0.1, 0.2, 0.3, 0.4)):
            yy = round(y(v)) + 0.5
            p.setPen(QPen(QColor(INK["axis"] if i == 0 else INK["grid"]), 1))
            p.drawLine(QPointF(plot.left(), yy), QPointF(plot.right(), yy))
            p.setPen(QColor(INK["muted"]))
            p.drawText(QRectF(0, yy - 7, plot.left() - 6, 14), align(AL.AlignRight, AL.AlignVCenter), f"{v:.1f}")

        # legend (two series + blink marker)
        lx = plot.left()
        for color, text, dot in ((INK["series"], "eye openness", False),
                                 (INK["warning"], "closed below", False),
                                 (INK["series"], "blink counted", True)):
            p.setPen(Qt.PenStyle.NoPen if dot else QPen(QColor(color), 2))
            if dot:
                p.setBrush(QColor(color))
                p.drawEllipse(QPointF(lx + 7, 9), 4, 4)
            else:
                p.drawLine(QPointF(lx, 9), QPointF(lx + 14, 9))
            p.setPen(QColor(INK["text2"]))
            p.drawText(QRectF(lx + 19, 1, 120, 16), align(AL.AlignLeft, AL.AlignVCenter), text)
            lx += 19 + p.fontMetrics().horizontalAdvance(text) + 18

        def polyline(points, color, width):
            pen = QPen(QColor(color), width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            path, drawing = QPainterPath(), False
            for t, v in points:
                if v is None:
                    drawing = False
                    continue
                pt = QPointF(x(t), y(v))
                path.lineTo(pt) if drawing else path.moveTo(pt)
                drawing = True
            p.drawPath(path)

        polyline([(t, thr) for t, _, thr in self.samples], INK["warning"], 1.5)
        polyline([(t, v) for t, v, _ in self.samples], INK["series"], 2)

        for t in self.blinks:
            p.setPen(QPen(QColor(INK["surface"]), 2))
            p.setBrush(QColor(INK["series"]))
            p.drawEllipse(QPointF(x(t), plot.top() + 6), 4, 4)

        if not self.samples:
            p.setPen(QColor(INK["muted"]))
            p.setFont(font(12))
            p.drawText(plot, AL.AlignCenter, "Waiting for the camera…")


class CameraWindow(QWidget):
    """Live camera with the tracked eye outlines, to check blink detection."""

    def __init__(self, detector, settings):
        super().__init__()
        self.detector, self.s = detector, settings
        self.setWindowTitle("Blink Monitor – camera view")
        self.setObjectName("window")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet(WINDOW_CSS + f"#video {{ background:{INK['surface']}; border-radius:10px; "
                                        f"color:{INK['muted']}; }}")
        self.resize(560, 640)
        self.count = 0

        self.video = QLabel("Starting camera…")
        self.video.setObjectName("video")
        self.video.setAlignment(AL.AlignCenter)
        self.video.setMinimumSize(320, 240)
        self.video.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)

        self.tiles = {"ear": StatTile("Eye openness"), "thr": StatTile("Closed below"),
                      "count": StatTile("Blinks counted")}
        tiles = QHBoxLayout()
        tiles.setSpacing(10)
        for tile in self.tiles.values():
            tiles.addWidget(tile)

        self.trace = EarTrace()
        note = QLabel("Outlines turn red while your eyes count as closed. Frames are only shown "
                      "here – never saved. If blinks are missed, raise the eye-closed level in "
                      "Settings; if blinks are counted when you don't blink, lower it.")
        note.setObjectName("note")
        note.setWordWrap(True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(12)
        lay.addWidget(self.video, 5)
        lay.addLayout(tiles)
        lay.addWidget(panel("Last 10 seconds", None, self.trace), 2)
        lay.addWidget(note)

        detector.preview.connect(self.on_frame)
        detector.blink.connect(self.on_blink)

    def showEvent(self, event):
        self.count = 0
        self.trace.clear()
        self.tiles["count"].set("0", "since this window opened")
        self.set_paused(self.detector.paused)
        self.detector.preview_on = True
        super().showEvent(event)

    def hideEvent(self, event):
        self.detector.preview_on = False
        super().hideEvent(event)

    def closeEvent(self, event):
        self.detector.preview_on = False
        super().closeEvent(event)

    def set_paused(self, paused):
        if paused:
            self.video.setPixmap(QPixmap())
            self.video.setText("Monitoring is paused – resume it from the menu to see the camera.")
        elif self.video.pixmap() is None or self.video.pixmap().isNull():
            self.video.setText("Starting camera…")

    @Slot(QImage, float, float, bool)
    def on_frame(self, image, value, threshold, closed):
        if not self.isVisible():
            return
        pm = QPixmap.fromImage(image).scaled(self.video.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                             Qt.TransformationMode.SmoothTransformation)
        self.video.setPixmap(pm)
        self.trace.add(time.time(), value, threshold)
        mode = "learned automatically" if self.s["auto_threshold"] else "fixed in Settings"
        self.tiles["thr"].set(f"{threshold:.2f}", mode)
        if value < 0:
            self.tiles["ear"].set("–", "no face found")
        else:
            self.tiles["ear"].set(f"{value:.2f}", "closed" if closed else "open")

    @Slot()
    def on_blink(self):
        if not self.isVisible():
            return
        self.count += 1
        self.trace.mark_blink(time.time())
        self.tiles["count"].set(str(self.count), "since this window opened")


def make_icon(color, size=64, margin=4):
    """Status-coloured circle with an eye. 64px for the tray, larger for the Dock."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    d = size - 2 * margin
    part = lambda x, y, w, h: QRectF(margin + x * d, margin + y * d, w * d, h * d)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(color))
    p.drawEllipse(part(0, 0, 1, 1))
    p.setBrush(QColor("white"))
    p.drawEllipse(part(10 / 56, 18 / 56, 36 / 56, 20 / 56))
    p.setBrush(QColor("#222"))
    p.drawEllipse(part(22 / 56, 21 / 56, 12 / 56, 14 / 56))
    p.end()
    return QIcon(pm)


# ---------------------------------------------------------------------- app
class TrayApp(QObject):
    def __init__(self, app, settings, persist=True):
        super().__init__()
        self.app = app
        self.s = settings
        self.persist = persist
        self.toast = None
        self.overlay = None
        self.stats_window = None
        self.camera_window = None
        self.icons = {k: make_icon(v) for k, v in COLORS.items()}
        self.dock_icons = {k: make_icon(v, 256, 26) for k, v in COLORS.items()} if IS_MAC else {}
        self.level = None
        self.ticks = 0
        self.quitting = False
        self.started = time.time()
        app.aboutToQuit.connect(self.shutdown)  # also covers Quit from the Dock / Cmd+Q

        self.history = History(HISTORY_PATH if persist else ":memory:")
        self.monitor = Monitor(self.s)
        self.monitor.low_blink.connect(self.on_low_blink)
        self.monitor.break_due.connect(self.on_break_due)

        self.detector = Detector(self.s)
        self.detector.sample.connect(self.monitor.on_sample)
        self.detector.sample.connect(self.history.on_sample)
        self.detector.blink.connect(self.monitor.on_blink)
        self.detector.blink.connect(self.history.on_blink)
        self.detector.error.connect(self.on_camera_error)

        self._create_actions()
        self.tray = QSystemTrayIcon(self.icons["gray"], self)
        self.menu = self._build_menu()
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self.on_tray_activated)
        self.tray.show()
        print(f"[tray] available={QSystemTrayIcon.isSystemTrayAvailable()} "
              f"visible={self.tray.isVisible()}")

        if IS_MAC:
            # Right-click on the Dock icon shows the same menu (macOS adds its own Quit).
            self.dock_menu = self._build_menu(for_dock=True)
            self.dock_menu.setAsDockMenu()
            app.applicationStateChanged.connect(self.on_app_state)
            self.apply_dock()

        self.ui_timer = QTimer(self)
        self.ui_timer.timeout.connect(self.refresh_status)
        self.ui_timer.start(1000)
        self.refresh_status()

        self.detector.start()
        if IS_MAC and self.s["show_in_dock"]:
            hint = "Use the menu-bar icon, or the Dock icon: click it for stats, right-click for options."
        else:
            hint = "Watch the tray / menu-bar icon. Click it for stats and options."
        self.show_toast("Blink Monitor is running", hint, 5000)

    # --- menu
    def _action(self, text, slot=None, enabled=True):
        # Parented to self so the action stays alive; NoRole stops macOS from moving
        # "Quit"/"Settings" into the app menu and hiding them from the tray menu.
        action = QAction(text, self)
        action.setMenuRole(QAction.MenuRole.NoRole)
        action.setEnabled(enabled)
        if slot is not None:
            action.triggered.connect(slot)
        return action

    def _create_actions(self):
        """Actions shared by the tray menu and the Dock menu, so both stay in sync."""
        self.status_action = self._action("Starting...", enabled=False)
        self.today_action = self._action("Today: –", enabled=False)
        self.break_action = self._action("Take a break now", self.take_break_now)
        self.pause_action = self._action("Pause monitoring", self.toggle_pause)
        self.snooze_actions = [
            self._action(label, lambda _checked=False, m=minutes: self.snooze_alerts(m))
            for label, minutes in (("15 minutes", 15), ("30 minutes", 30), ("1 hour", 60), ("2 hours", 120))
        ]
        self.unsnooze_action = self._action("Turn alerts back on", self.unsnooze_alerts, enabled=False)
        self.stats_action = self._action("Today's stats...", self.open_stats)
        self.camera_action = self._action("Camera view...", self.open_camera)
        self.settings_action = self._action("Settings...", self.open_settings)
        self.dock_action = self._action("Show Dock icon", self.toggle_dock)
        self.dock_action.setCheckable(True)
        self.dock_action.setChecked(bool(self.s["show_in_dock"]))
        self.quit_action = self._action("Quit Blink Monitor", self.quit)

    def _build_menu(self, for_dock=False):
        menu = QMenu()
        snooze = QMenu("Snooze alerts", menu)  # one submenu per parent: a native menu has one owner
        for action in self.snooze_actions:
            snooze.addAction(action)
        snooze.addSeparator()
        snooze.addAction(self.unsnooze_action)
        snooze.menuAction().setMenuRole(QAction.MenuRole.NoRole)

        menu.addAction(self.status_action)
        menu.addAction(self.today_action)
        menu.addSeparator()
        menu.addAction(self.break_action)
        menu.addAction(self.pause_action)
        menu.addMenu(snooze)
        menu.addSeparator()
        menu.addAction(self.stats_action)
        menu.addAction(self.camera_action)
        menu.addAction(self.settings_action)
        if IS_MAC:
            menu.addAction(self.dock_action)
        if not for_dock:
            menu.addSeparator()
            menu.addAction(self.quit_action)
        return menu

    @Slot(QSystemTrayIcon.ActivationReason)
    def on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.open_stats()

    # --- Dock (macOS)
    @Slot(Qt.ApplicationState)
    def on_app_state(self, state):
        """Clicking the Dock icon opens today's stats.

        Qt re-sends "active" on every Dock click, even when the app is already active.
        Ignored right after launch and while any of our windows is open, so focusing a
        window or showing the break screen doesn't pop the stats up.
        """
        if (state != Qt.ApplicationState.ApplicationActive or not self.s["show_in_dock"]
                or time.time() - self.started < 3 or self.quitting):
            return
        busy = [w for w in QApplication.topLevelWidgets()
                if w.isVisible() and not isinstance(w, (Toast, QMenu))]
        if not busy:
            self.open_stats()

    def apply_dock(self):
        if not IS_MAC:
            return
        show = bool(self.s["show_in_dock"])
        set_dock_icon_visible(show)
        self.dock_action.setChecked(show)
        if show:
            self.app.setWindowIcon(self.dock_icons[self.level or "gray"])

    def toggle_dock(self, checked):
        self.s["show_in_dock"] = bool(checked)
        if self.persist:
            save_settings(self.s)
        self.apply_dock()
        if not checked:
            self.show_toast("Dock icon hidden",
                            "Turn it back on from the menu-bar icon, or start the app with --dock.", 6000)

    # --- toasts and overlay
    def show_toast(self, title, text, ms=5000):
        if self.toast is not None:
            self.toast.close()
        self.toast = Toast(title, text, ms)
        self.toast.show_toast()

    @Slot(str)
    def on_camera_error(self, msg):
        self.show_toast("Camera problem", msg, 8000)

    @Slot(float)
    def on_low_blink(self, rate):
        self.history.log("low_blink")
        self.show_toast("Blink more",
                        f"Only {rate:.0f} blinks/min lately. Blink slowly a few times and rest your eyes.")
        if self.s["sound"]:
            play_sound()

    @Slot(float)
    def on_break_due(self, minutes):
        if self.overlay is not None:
            return
        if self.s["sound"]:
            play_sound()
        self.monitor.overlay_active = True
        self.overlay = BreakOverlay(self.s["break_s"], self.s["snooze_min"], minutes)
        self.overlay.finished.connect(self.on_break_finished)
        self.overlay.show_all()

    @Slot(str)
    def on_break_finished(self, outcome):
        {"done": self.monitor.break_done,
         "snoozed": self.monitor.break_snoozed,
         "skipped": self.monitor.break_skipped}[outcome]()
        self.history.log(f"break_{outcome}")
        self.overlay = None
        self.refresh_status()

    def take_break_now(self):
        if self.overlay is not None:
            self.overlay.show_all()
            return
        self.monitor.break_active = True
        self.on_break_due(self.monitor.session_seconds() / 60)

    # --- menu actions
    def toggle_pause(self):
        paused = not self.detector.paused
        self.detector.paused = paused
        self.pause_action.setText("Resume monitoring" if paused else "Pause monitoring")
        if paused:
            self.monitor.reset()  # don't mix old measurements into the next rate
        if self.camera_window is not None:
            self.camera_window.set_paused(paused)
        self.refresh_status()

    def snooze_alerts(self, minutes):
        self.monitor.snooze_all(minutes)
        until = datetime.now() + timedelta(minutes=minutes)
        self.show_toast("Alerts snoozed", f"No warnings until {until:%H:%M}.", 3000)
        self.refresh_status()

    def unsnooze_alerts(self):
        self.monitor.alerts_snoozed_until = 0.0
        self.show_toast("Alerts are back on", "Blink and break reminders will show again.", 3000)
        self.refresh_status()

    def _show_window(self, window):
        window.show()
        window.raise_()
        window.activateWindow()

    def open_stats(self):
        if self.stats_window is None:
            self.stats_window = StatsWindow(self.history, self.s)
        self._show_window(self.stats_window)
        self.stats_window.refresh()

    def open_camera(self):
        if self.camera_window is None:
            self.camera_window = CameraWindow(self.detector, self.s)
        self._show_window(self.camera_window)

    def open_settings(self):
        dialog = SettingsDialog(self.s)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.s.update(dialog.values())  # shared dict: detector & monitor see it at once
            if self.persist:
                save_settings(self.s)
            self.apply_dock()
            self.ticks = 0
            self.refresh_status()

    def quit(self):
        self.app.quit()  # emits aboutToQuit -> shutdown()

    @Slot()
    def shutdown(self):
        if self.quitting:
            return
        self.quitting = True
        self.ui_timer.stop()
        self.detector.stop()
        self.detector.wait(3000)
        self.history.close()
        self.tray.hide()

    # --- status
    def refresh_status(self):
        m, s = self.monitor, self.s
        rate = m.rate()
        sess = m.session_seconds()
        limit = s["screen_limit_min"] * 60
        now = time.time()

        if self.detector.paused:
            level, text = "gray", "Paused"
        elif m.last_face is None or now - m.last_face > s["grace_s"]:
            level, text = "gray", "No face detected"
        else:
            rate_txt = f"{rate:.0f}/min" if rate is not None else "measuring..."
            text = f"Blink rate: {rate_txt}  |  On screen: {sess / 60:.0f} min"
            if sess >= limit or (rate is not None and rate < s["min_rate"]):
                level = "red"
            elif sess >= 0.75 * limit or (rate is not None and rate < 1.25 * s["min_rate"]):
                level = "yellow"
            elif rate is None:
                level = "gray"
            else:
                level = "green"

        snoozed = now < m.alerts_snoozed_until
        if snoozed:
            text += f"  (alerts snoozed until {datetime.fromtimestamp(m.alerts_snoozed_until):%H:%M})"
        self.unsnooze_action.setEnabled(snoozed)
        self.status_action.setText(text)
        self.tray.setToolTip(text)
        if level != self.level:
            self.level = level
            self.tray.setIcon(self.icons[level])
            if IS_MAC:
                self.app.setWindowIcon(self.dock_icons[level])  # Dock icon shows the same status

        if self.ticks % 10 == 0:  # today's totals: every 10 s is plenty
            blinks, face_s = self.history.totals(*day_range(date.today()))
            avg = per_minute(blinks, face_s)
            avg_txt = f"  |  avg {avg:.0f} blinks/min" if avg is not None else ""
            self.today_action.setText(f"Today: {fmt_duration(face_s)} on screen{avg_txt}")
        self.ticks += 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true",
                        help="short timers for quick testing; settings and history are not saved")
    parser.add_argument("--dock", action="store_true",
                        help="macOS: turn the Dock icon back on (and remember it)")
    args = parser.parse_args()

    app = QApplication(sys.argv)
    app.setApplicationName("Blink Monitor")
    app.setQuitOnLastWindowClosed(False)  # keep running in the tray
    app.setStyleSheet(f"QToolTip{{background:{INK['raised']};color:{INK['text']};"
                      f"border:1px solid {INK['axis']};padding:4px 6px;}}")
    if not QSystemTrayIcon.isSystemTrayAvailable():
        print("No system tray available on this desktop.")

    settings = dict(DEFAULTS) if args.test else load_settings()
    if args.test:
        settings.update(window_min=0.5, min_rate=30, screen_limit_min=1,
                        cooldown_min=1, break_s=10, snooze_min=1)
    if args.dock and not settings["show_in_dock"]:
        settings["show_in_dock"] = True
        if not args.test:
            save_settings(settings)

    print(f"[start] test_mode={args.test} settings={settings}")
    tray_app = TrayApp(app, settings, persist=not args.test)

    # Make Ctrl+C work: Qt's event loop blocks Python's signal handling, so
    # install a handler and wake Python up regularly with a timer.
    signal.signal(signal.SIGINT, lambda *_: tray_app.quit())
    wake = QTimer()
    wake.start(250)
    wake.timeout.connect(lambda: None)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
