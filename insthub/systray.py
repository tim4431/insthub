"""The tray icon of the manager window (`insthub gui`): how things are at a glance, a menu, and a
notification when something that worked breaks.  Also the desktop's activation tokens, which the
dock and a click on the icon hand insthub, and which a window must use (_activation_token).
"""
from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from . import launcher
from . import widgets as ui
from .inventory import IDLE, Server, server_state
from .qt import QtCore, QtGui, QtWidgets

if TYPE_CHECKING:
    from .manager import Manager

Qt = QtCore.Qt


# ---------------------------------------------------------------- the desktop's activation tokens
def _activation_token() -> str:
    """The activation token the desktop handed this program and no window has used yet ("" if none).
    The dock hands one to the program it starts, and GNOME's tray extension one with each click on
    the tray icon or in its menu; until a window uses it, the desktop shows insthub as starting (a
    busy pointer, a dot in the dock), else for 15 s: also after Quit, the program long gone.  (A
    window used it only if the desktop mapped it: one that goes before that wasted it.)  Qt keeps
    it in the environment (XDG_ACTIVATION_TOKEN) until a window is shown or activated, where
    os.environ (read at startup) does not see it.  Only Wayland has them."""
    if QtGui.QGuiApplication.platformName() != "wayland":
        return ""
    import ctypes

    getenv = ctypes.CDLL(None).getenv
    getenv.restype = ctypes.c_char_p
    return (getenv(b"XDG_ACTIVATION_TOKEN") or b"").decode(errors="replace")


def _set_activation_token(token: str) -> None:
    """Hold `token` (one another `insthub gui` was started with) for the next window shown or activated."""
    import ctypes

    ctypes.CDLL(None).setenv(b"XDG_ACTIVATION_TOKEN", token.encode(), 1)


def _hand_back_token(then=None) -> bool:
    """Give the desktop back the activation token (_activation_token) of a click in the tray menu that
    shows no window: a window of one transparent pixel takes it (Qt activates a window with it as it
    shows it) and closes once it is active, or after half a second (the desktop may only let it ask for
    attention); then `then()`.  False, and nothing done, if there is no token."""
    if not _activation_token():
        return False
    blank = QtWidgets.QWidget(None, Qt.WindowType.FramelessWindowHint)
    blank.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    blank.resize(1, 1)
    app = QtGui.QGuiApplication.instance()
    ended = []

    def end(*_):
        if ended:
            return
        ended.append(True)
        app.focusWindowChanged.disconnect(focused)
        blank.close()
        blank.deleteLater()
        if then is not None:
            then()

    def focused(*_):
        if blank.isActiveWindow():
            end()

    app.focusWindowChanged.connect(focused)
    QtCore.QTimer.singleShot(500, end)
    blank.show()
    return True


# ---------------------------------------------------------------- the tray icon
_icons: dict = {}


def _dot(status: str) -> QtGui.QIcon:
    """A status dot (for the tray menu): filled, or a ring for 'nothing to report'."""
    icon = _icons.get(status)
    if icon is None:
        pix = QtGui.QPixmap(28, 28)
        pix.setDevicePixelRatio(2.0)
        pix.fill(QtGui.QColor(0, 0, 0, 0))
        p = QtGui.QPainter(pix)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        ink = QtGui.QColor(ui.STATUS[status])
        if status == IDLE:
            p.setPen(QtGui.QPen(ink, 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(ink)
        p.drawEllipse(QtCore.QRectF(2.5, 2.5, 9, 9))
        p.end()
        icon = _icons[status] = QtGui.QIcon(pix)
    return icon


_LIGHTS = {"good": "#33d17a", "bad": "#ed333b"}  # the desktop's own green and red
_NODES = ((3.2, 3.2), (12.8, 3.2), (3.2, 12.8), (12.8, 12.8))


def _tray_icon(status: str | None) -> QtGui.QIcon:
    """A symbolic hub, white line art like the other icons of the top bar.  The
    lower-right node doubles as a status light: green while all is well, red
    while something is broken, absent while no server runs."""
    icon = QtGui.QIcon()
    ink = QtGui.QColor("#f2f2f2")
    for size in (16, 22, 24, 32, 48, 64):  # drawn at each size, so that it stays crisp
        pix = QtGui.QPixmap(size, size)
        pix.fill(QtGui.QColor(0, 0, 0, 0))
        p = QtGui.QPainter(pix)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        p.scale(size / 16, size / 16)  # designed on a 16 x 16 grid
        pen = QtGui.QPen(ink)
        pen.setWidthF(1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        for x, y in _NODES:
            p.drawLine(QtCore.QPointF(8, 8), QtCore.QPointF(x, y))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ink)
        p.drawEllipse(QtCore.QPointF(8, 8), 2.7, 2.7)
        for x, y in _NODES:
            p.drawEllipse(QtCore.QPointF(x, y), 1.9, 1.9)
        if status in _LIGHTS:
            light = QtCore.QPointF(12.4, 12.4)
            p.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_Clear)  # a gap around the light
            p.drawEllipse(light, 4.4, 4.4)
            p.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceOver)
            p.setBrush(QtGui.QColor(_LIGHTS[status]))
            p.drawEllipse(light, 3.2, 3.2)
        p.end()
        icon.addPixmap(pix)
    return icon


class _Tray(QtWidgets.QSystemTrayIcon):
    """The icon in the top bar: how things are at a glance, a menu, and a
    notification when something that worked breaks."""

    def __init__(self, window: Manager):
        super().__init__(window)
        self.window = window
        self.settings = QtCore.QSettings("insthub", "gui")
        self._icons = {status: _tray_icon(status) for status in (None, "good", "bad")}
        self._logo = QtGui.QIcon(str(launcher.ICON))  # for notifications, which show it large
        self.status: str | None = None
        self._rows: tuple | None = None
        self._clicked: tuple | None = None  # what the last notification was about
        self.menu = QtWidgets.QMenu()
        self.setContextMenu(self.menu)
        self.setIcon(self._icons[None])
        self.setToolTip("insthub")
        self.activated.connect(self._activated)
        self.messageClicked.connect(lambda: window.bring_up(self._clicked))
        self.refresh([], [], [])
        self.show()

    def _activated(self, reason) -> None:
        if reason == QtWidgets.QSystemTrayIcon.ActivationReason.Trigger:  # a left click, where the desktop sends one
            if self.window.isVisible() and self.window.isActiveWindow():
                self.window.use_activation_token()  # (else the desktop shows insthub as starting for 15 s)
                self.window.hide()
            else:
                self.window.bring_up()
        elif reason == QtWidgets.QSystemTrayIcon.ActivationReason.MiddleClick:
            _hand_back_token()  # (it came with one too)

    @property
    def notify(self) -> bool:
        return self.settings.value("notify", True, type=bool)

    def refresh(self, servers: list[Server], problems: list[str], agents: list[str]) -> None:
        running = sum(1 for s in servers if s.origin != "service")
        status = "bad" if problems else ("good" if running else None)
        if status != self.status:
            self.status = status
            self.setIcon(self._icons[status])
        devices = sum(len(s.probe["devices"]) for s in servers if s.probe)
        tip = f"insthub: {running} server{'s' * (running != 1)}, {devices} device{'s' * (devices != 1)}"
        self.setToolTip(tip + "".join(f"\n{line}" for line in (*problems[:6], *agents)))
        rows = tuple((s.key, s.name, *server_state(s)[:2], len(s.probe["devices"]) if s.probe else None)
                     for s in servers)
        if (rows, agents) != self._rows:  # rebuild only on a change: the menu may be open
            self._rows = rows, agents
            self._build(rows, agents)

    def _build(self, rows: tuple, agents: list[str]) -> None:
        menu = self.menu
        menu.clear()
        menu.addAction("Show insthub").triggered.connect(lambda: self.window.bring_up())
        menu.addSeparator()
        for key, name, status, word, devices in rows[:12]:
            count = f" · {devices} device{'s' * (devices != 1)}" if devices is not None else ""
            action = menu.addAction(_dot(status), f"{name}: {word}{count}")
            action.triggered.connect(lambda _=False, key=key: self.window.bring_up(("server", key)))
        if not rows:
            menu.addAction("No server is running").setEnabled(False)
        for agent in agents:
            menu.addAction(agent).triggered.connect(lambda: (self.window.bring_up(), self.window.show_page("agents")))
        menu.addSeparator()
        notify = menu.addAction("Notify me when something breaks")
        notify.setCheckable(True)
        notify.setChecked(self.notify)
        notify.toggled.connect(lambda on: (self.settings.setValue("notify", on), _hand_back_token()))
        if sys.platform.startswith("linux"):
            login = menu.addAction("Start at login, in the tray")
            login.setCheckable(True)
            login.setChecked(launcher.autostart())
            login.toggled.connect(lambda on: (launcher.set_autostart(on), _hand_back_token()))
        menu.addSeparator()
        menu.addAction("Quit (servers keep running)").triggered.connect(lambda: self.window.quit())

    def alert(self, headline: str, sentence: str, select: tuple | None) -> None:
        if self.notify:
            self._clicked = select
            self.showMessage(headline, sentence, self._logo, 10000)

    def hint_once(self) -> None:
        """The first time the window is closed, say where it went."""
        if not self.settings.value("told-about-tray", False, type=bool):
            self.settings.setValue("told-about-tray", True)
            self.showMessage("insthub is still here", "It keeps watching from the tray icon. Your servers run "
                             "on regardless; Quit in the tray menu closes the window for good.",
                             self._logo, 8000)
