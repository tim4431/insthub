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
from .qt import QAction, QtCore, QtGui, QtWidgets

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


_LISTED = 12  # the servers the tray menu lists, at most (the window lists them all)


def _item(action: QAction, text: str | None, icon: QtGui.QIcon | None = None) -> None:
    """Show an item of the tray menu with `text` (and `icon`), or hide it (None), kept for later."""
    action.setText(text or "")
    if icon is not None:
        action.setIcon(icon)
    action.setVisible(text is not None)


def _tick(action: QAction, on: bool) -> None:
    """Tick a toggle of the tray menu as its setting is (the Settings page changes it too), without it
    acting as a click."""
    blocked = action.blockSignals(True)
    action.setChecked(on)
    action.blockSignals(blocked)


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
        self._build()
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
        if (rows, agents) != self._rows:  # only on a change: each change is sent to the desktop
            self._rows = rows, agents
            self._show(rows, agents)
        _tick(self._notify, self.notify)
        if self._login is not None:
            _tick(self._login, launcher.autostart())

    def _build(self) -> None:
        """The menu, made once: _show() changes its items in place, and none is made anew.  GNOME's tray
        extension keeps a copy of the menu, and its click names an item by the number Qt gave it.  A menu
        made anew numbers its items anew, so a click in a copy the extension had not yet updated named an
        item gone, and did nothing: Quit too."""
        menu = self.menu
        menu.addAction("Show insthub").triggered.connect(lambda: self.window.bring_up())
        menu.addSeparator()
        self._keys: list[str] = []  # the servers listed, one per item of _servers
        self._servers = [menu.addAction("") for _ in range(_LISTED)]
        for i, action in enumerate(self._servers):
            action.triggered.connect(lambda _=False, i=i: self._open_server(i))
        self._none = menu.addAction("No server is running")
        self._none.setEnabled(False)
        self._agents: list[QAction] = []  # one per agent connected; more are made as more connect
        self._after_agents = menu.addSeparator()
        self._notify = menu.addAction("Notify me when something breaks")
        self._notify.setCheckable(True)
        self._notify.toggled.connect(lambda on: (self.settings.setValue("notify", on), _hand_back_token()))
        self._login = None
        if sys.platform.startswith("linux"):
            self._login = menu.addAction("Start at login, in the tray")
            self._login.setCheckable(True)
            self._login.toggled.connect(lambda on: (launcher.set_autostart(on), _hand_back_token()))
        menu.addSeparator()
        menu.addAction("Quit (servers keep running)").triggered.connect(lambda: self.window.quit())

    def _show(self, rows: tuple, agents: list[str]) -> None:
        """List `rows` (a server each) and `agents` in the menu, in the items _build() made."""
        self._keys = [row[0] for row in rows[:_LISTED]]
        for i, action in enumerate(self._servers):
            if i >= len(self._keys):
                _item(action, None)
                continue
            _, name, status, word, devices = rows[i]
            count = f" · {devices} device{'s' * (devices != 1)}" if devices is not None else ""
            _item(action, f"{name}: {word}{count}", _dot(status))
        self._none.setVisible(not rows)
        while len(self._agents) < len(agents):
            action = QAction(self.menu)
            action.triggered.connect(lambda: (self.window.bring_up(), self.window.show_page("agents")))
            self.menu.insertAction(self._after_agents, action)
            self._agents.append(action)
        for i, action in enumerate(self._agents):
            _item(action, agents[i] if i < len(agents) else None)

    def _open_server(self, i: int) -> None:
        """The window, showing the server of the menu's `i`th row (a click in a copy of the menu
        older than the last change may name a row no longer listed: then only the window)."""
        self.window.bring_up(("server", self._keys[i]) if i < len(self._keys) else None)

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
