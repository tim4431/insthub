"""The manager window (`insthub gui`): the servers and devices on this computer,
how each one is reached, and the controls to look after them and set them up.

    sidebar      Devices, Servers, Recipes, AI agents, Settings; how many of each, what is
                 broken
    Devices      a tile per device, in a section per server: its status, a small live
                 preview of what it publishes (else the figures of its state), its streams
    a device     is the instrument connected (and if not, why), what it is doing, which
                 programs watch it; its properties to read and change, its streams, its
                 periodic tasks (a switch each), its state, its commands to run (or save
                 as a recipe), and the recipes that use it.
                 Connect now / Release / Pause and Resume / Live view / Open <a UI of its
                 extension> (a menu of them, for several) / Edit in its config.
    Servers      a card per server: running here, installed as a service, or on another
                 computer (devices.toml)
    a server     its process, addresses, service, devices and the programs connected to it.
                 Start / Stop / Restart / Update / Logs / Remove; Starts at login (a service) or
                 Starts with this window (one the window started); Edit its config
                 (forms.ServerDialog, which changes the file in place, comments kept).
                 Update (and Update all, on Servers) loads new code: service.update for a
                 service, a restart for a server the window started.
    Recipes      every recipe (recipes.py), a tile each in a section per file, with a search;
                 one opened: a control per parameter, its code (to change: Save; Run saves
                 first), Run and Stop, what it printed.  New recipe file...
    a file       a recipes file, a server's config, devices.toml or autostart.toml in a window
                 of its own, to read and change all of it (file_window.FileEditor, one per
                 file: edit_file).  The window asks before it leaves code with edits not saved
                 (ask_unsaved), or quits; hidden in the tray, it keeps them
    AI agents    giving Claude Code or another agent the instruments; which are connected
    Settings     appearance, previews, notifications, start at login, the files insthub uses,
                 your extensions (folders added and removed; what is wrong with each), and
                 whether this window runs older insthub code than the disk holds
    Add          a new server (its config file is written for you; the driver list offers
                 the devices of your extensions), a server file to keep running (a service, at
                 login or not; without systemd, started by the window now and whenever it
                 opens), devices on another computer

It is made of four layers, each knowing only the ones below it:

    manager.py    this window: the refresh loop, navigation, actions, main(); its tray icon: systray.py
    pages.py      what each page shows          forms.py    the dialogs that set things up
                  (the recipes: cookbook.py; a file in a window of its own: file_window.py)
    inventory.py  what is known and how it is found out (no Qt)
    widgets.py    the look: colours, icons, tiles (knows nothing of insthub)

The GUI thread never waits for a server: discovery, probes and actions run on
worker threads and come back through `qt.deliver`.  The window is an ordinary
client and needs only Qt.  It never subscribes to a stream: a tile's preview is
the stream's last frame (`$latest`), so watching does not make an instrument
acquire.  Live plots open as a separate `insthub view` process, and a device's
UIs (from its extension's manifest) as programs run with the extension's Python:
the window never imports an extension's code.  Their output goes to log files,
shown when one fails.  When the window opens, it starts the servers your
autostart.toml lists (inventory.autostart_servers) that do not run yet.  A
recipe is read from its file without running it, and runs in a process of its
own (recipes.start), stopped if the window quits for good.  `insthub gui
--install` adds the window to the applications menu, and Start at login starts
it in the tray when you log in, on every OS (see launcher.py).
"""
from __future__ import annotations

import collections
import importlib.util
import logging
import math
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from concurrent import futures
from concurrent.futures import Future
from pathlib import Path

import numpy as np

from . import (
    complete,
    cookbook,
    editor,
    extensions,
    file_window,
    forms,
    launcher,
    pages,
    recipes,
    registry,
    service,
    systray,
)
from . import widgets as ui
from .client import PROCESS_TOKEN, log_text
from .device import busy_with
from .errors import BusError
from .inventory import (
    BAD,
    BUSY,
    GOOD,
    PREVIEW_LIMIT,
    Backend,
    Launched,
    Server,
    add_autostart,
    autostart_command,
    autostart_file,
    clock,
    device_state,
    elements,
    paused_by,
    paused_here,
    preview_stream,
    remove_autostart,
    server_log,
    server_state,
    spawn,
    tail,
    toml_config,
    ui_log,
)
from .qt import BINDING, QAction, QtCore, QtGui, QtWidgets, application, deliver, run
from .server import STARTED_BY

REFRESH_MS = 1000
HIDDEN_REFRESH_MS = 3000  #: while only the tray icon is watching
HISTORY = 90  #: the values the preview of a number remembers
UIS_FRESH = 30.0  #: seconds what a device's extension offers is believed before it is looked up again
RECIPES_FRESH = 3.0  #: seconds the recipes read from their files are believed (reading again is cheap)
STARTED_MS = 800  #: after a server is started here, the next look for it, sooner than the timer's
#: Seconds a server the window started may take to end once it has stopped (Restart, Update): a
#: program that hosts its server goes on, and is then ended, as SIGTERM ended it
ENDS_S = 5.0

_ORIGIN_ORDER = {"local": 0, "service": 1, "remote": 2}
Qt = QtCore.Qt


def _preview_limit(s: Server) -> int:
    """The most elements a frame of the server's may have to be previewed."""
    return PREVIEW_LIMIT // 8 if (s.address or "").startswith("tcp://") else PREVIEW_LIMIT


def _what_it_is(d: dict) -> tuple:
    """What a device's describe() says of what it is: all of it but what changes as it runs (its
    status, its streams' last frames, its tasks' runs and switches), its streams known by their
    names and docs, its tasks by their names.  The same for two probes of a device that has only
    run meanwhile."""
    rest = {key: value for key, value in d.items() if key not in ("status", "streams", "tasks")}
    streams = {name: st.get("doc") for name, st in (d.get("streams") or {}).items()}
    return rest, streams, tuple(d.get("tasks") or ())


def _qimage(a: np.ndarray) -> QtGui.QImage:
    h, w = a.shape[:2]
    if a.ndim == 2:
        image = QtGui.QImage(a.tobytes(), w, h, w, QtGui.QImage.Format.Format_Grayscale8)
    else:
        image = QtGui.QImage(a.tobytes(), w, h, 3 * w, QtGui.QImage.Format.Format_RGB888)
    return image.copy()  # its own pixels: the bytes above are gone after this


def _spawn_server(command: list[str], name: str, cwd: str | Path | None) -> Launched:
    """Start a server in the background (spawn), its output in its log, marked as started by the window
    (server.STARTED_BY): its registry entry says so, and a window opened later can restart it too."""
    return spawn(command, server_log(name), name, cwd, env={**os.environ, STARTED_BY: "window"})


def _front(window: QtWidgets.QWidget, activate: bool = True) -> None:
    """Show a window in front of the others (no longer minimised), and (`activate`) as the active one."""
    window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
    window.show()
    window.raise_()
    if activate:
        window.activateWindow()


# ---------------------------------------------------------------- the window
class _Workers:
    """Up to `size` threads that run the jobs submitted, in order; submit() returns a Future.  As a
    ThreadPoolExecutor, but its threads are daemons: Python joins an executor's threads when the
    program ends, so a job still running then (a property read or a command waiting on a slow
    instrument, `claude mcp get`, a journal read) kept the program alive after Quit, for as long
    as it took.  What must be done before the program ends is waited for by Manager.finish()."""

    def __init__(self, size: int, name: str):
        self._size, self._name = size, name
        self._jobs: queue.SimpleQueue = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._threads = self._idle = 0
        self._closed = False

    def submit(self, fn) -> Future:
        future = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError("cannot schedule new work after shutdown")
            self._jobs.put((future, fn))
            if self._idle == 0 and self._threads < self._size:  # (a thread only when none is free)
                self._threads += 1
                threading.Thread(target=self._work, name=f"{self._name}_{self._threads - 1}", daemon=True).start()
        return future

    def _work(self) -> None:
        while True:
            with self._lock:
                self._idle += 1
            item = self._jobs.get()
            with self._lock:
                self._idle -= 1
            if item is None:
                return
            future, fn = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = fn()
            except BaseException as e:  # noqa: BLE001 - it goes to whoever waits for the future
                future.set_exception(e)
            else:
                future.set_result(result)

    def shutdown(self) -> None:
        """No more jobs; those not started yet are cancelled, and each thread ends once its job does
        (nothing waits for them)."""
        with self._lock:
            self._closed = True
            threads = self._threads
        while True:
            try:
                item = self._jobs.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                item[0].cancel()
        for _ in range(threads):
            self._jobs.put(None)


class Manager(QtWidgets.QMainWindow):
    """The window.  With `tray=True` it also has a tray icon, and closing the
    window only hides it: it keeps watching from the tray until Quit.
    `style_app`: also give the application the window's palette (when the
    window is the whole program, as with `insthub gui`)."""

    def __init__(self, refresh_ms: int = REFRESH_MS, tray: bool = False, style_app: bool = False):
        super().__init__()
        self.backend = Backend()
        self.settings = QtCore.QSettings("insthub", "gui")
        self._refresh_ms = refresh_ms
        self._style_app = style_app
        self._quitting = False
        self._health: dict[tuple, str] = {}  # what was fine and what was broken at the last look
        self._agents_told: set[int] = set()  # agents (by pid) the tray has announced
        self.probes = _Workers(8, "insthub-gui-probe")
        self.actions = _Workers(4, "insthub-gui-action")
        self._unfinished: set[Future] = set()  # what the user asked for (act()): the program ends once it is done
        self.servers: dict[str, Server] = {}
        self._scanning = False
        self._scanned = False
        self._closed = False
        self._systemd = False
        self._remote_error: str | None = None  # devices.toml cannot be read
        self._local_ids: set[tuple] = set()  # registry.identity() of the servers here, at the last scan
        self._here: dict[str, tuple] = {}  # address in devices.toml -> identity of the server here it reached
        self._spawned: list = []  # programs this window started: servers, windows for devices (inventory.Launched)
        self._uis: dict[str, tuple] = {}  # server address -> what its devices can open here (see _look_up_uis)
        self._uis_asking: set[str] = set()  # server addresses whose devices' UIs a worker is finding out
        self._recipes: tuple | None = None  # recipes.available(), once read (see known_recipes)
        self._recipes_at = -math.inf  # when they were last read (-inf: read them again at once)
        self._recipes_reading = False
        self._recipes_changes = 0  # how many times a recipes file changed here (see recipes_changed)
        self._extensions: tuple = (None, -math.inf)  # (extensions.discover(), when), for the extensions' recipes
        self._runs: list[recipes.Run] = []  # recipes started from this window (see start_recipe)
        self.recipe_ends: dict[tuple, tuple] = {}  # (file, name) -> (status, word, seconds, when) of its last run here
        self._logs: dict[str, pages.LogDialog] = {}
        self._detail: tuple | None = None  # ("device", key, name) or ("server", key) while one is shown, else None
        self.login_pending: dict[str, bool] = {}  # service -> the Starts at login asked, until it is done
        self.autostart: dict[str, dict] = {}  # the servers autostart.toml lists, as the last scan read it
        self.autostart_pending: dict[str, bool] = {}  # server -> the Starts with this window asked, until written
        self._autostart_error: str | None = None  # autostart.toml cannot be read
        self._autostart_writes = 0  # how many times the window changed autostart.toml (see _on_scan)
        self._not_started: dict[str, str] = {}  # server -> why the window did not start it when it opened
        # a server just started (by pid) that autostart.toml is to list under the name it takes, once a scan
        # sees it (a .py script's code gives it; a restart may rename a config): (the name it is listed
        # under now, or None; its file; its Python)
        self.listed_once_up: dict[int, tuple] = {}
        self.restarting: dict[str, dict] = {}  # server key -> a restart under way (see _restarting)
        self.outdated_here: list[str] = []  # why this window runs older insthub code (extensions.outdated_here)
        self._follow: tuple | None = None  # (server key, device or None): the page to show again once its restart is over
        self._back: tuple | str = "devices"  # where the device page goes back to
        self._py_context: tuple | None = None  # (what it was made from, complete.PyContext): see python_context
        self.file_editors: dict[str, file_window.FileEditor] = {}  # file (FileEditor.key_of) -> its window open
        self._asking: set = set()  # what workers find out now: "extensions", drivers' keys (see _ask_once)
        self._offers: tuple = (None, ())  # (the extensions found, the drivers they offer): see driver_offers
        self._args: dict[tuple, tuple] = {}  # (driver, folder, base) -> (its constructor's arguments, when read)

        self.setWindowTitle("insthub")
        self.resize(1220, 800)
        self.setMinimumSize(780, 540)
        ui.use(ui.theme(str(self.settings.value("theme", "system"))))  # before any widget picks a colour
        self._build_add_menu()
        self.sidebar = pages.Sidebar(self)
        self.devices_page = pages.DevicesPage(self)
        self.servers_page = pages.ServersPage(self)
        self.device_page = pages.DevicePage(self)
        self.server_page = pages.ServerPage(self)
        self.recipes_page = cookbook.RecipesPage(self)
        self.agents_page = pages.AgentsPage(self)
        self.settings_page = pages.SettingsPage(self)
        self.pages = QtWidgets.QStackedWidget()
        for page in (self.devices_page, self.servers_page, self.device_page, self.server_page, self.recipes_page,
                     self.agents_page, self.settings_page):
            self.pages.addWidget(page)
        central = QtWidgets.QWidget()
        frame = QtWidgets.QHBoxLayout(central)
        frame.setContentsMargins(0, 0, 0, 0)
        frame.setSpacing(0)
        frame.addWidget(self.sidebar)
        frame.addWidget(self.pages, 1)
        self.setCentralWidget(central)
        self.toast = ui.Toast(central)
        for keys, slot in ((QtGui.QKeySequence.StandardKey.Refresh, self.refresh),
                           (QtGui.QKeySequence.StandardKey.Quit, self.quit),
                           (QtGui.QKeySequence.StandardKey.Find, self.find),
                           (QtGui.QKeySequence.StandardKey.Back, self.go_back), ("Esc", self.go_back)):
            action = QAction(self)
            action.setShortcut(QtGui.QKeySequence(keys))
            action.triggered.connect(lambda *_, slot=slot: slot())
            self.addAction(action)

        self.tray = systray._Tray(self) if tray else None
        self.apply_theme()
        hints = QtWidgets.QApplication.instance().styleHints()
        if hasattr(hints, "colorSchemeChanged"):  # Qt 6.5+: follow the desktop when it switches
            hints.colorSchemeChanged.connect(self._desktop_switched)
        self.show_page("devices")
        self._timer = QtCore.QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(refresh_ms)
        # However the program ends (Quit; the last window closed; Ctrl-C or SIGTERM, which end the event
        # loop while the window is in the tray), the recipes started here are stopped, and code typed and
        # not saved, which nobody was asked about, is kept in a copy.  (Once: see _closed.)
        QtWidgets.QApplication.instance().aboutToQuit.connect(self._shutdown)
        self.refresh()
        QtCore.QTimer.singleShot(0, self._offer_kept)  # (what the last one kept so, if it did)

    def _build_add_menu(self) -> None:
        menu = self.add_menu = QtWidgets.QMenu(self)
        menu.setToolTipsVisible(True)
        item = pages.menu_action
        item(menu, "plus", "New server...", self.new_server_dialog, "Choose drivers for your instruments; insthub "
             "writes the config file and starts the server")
        item(menu, "chip", "Add a device to a server...", self.add_device_dialog, "Another instrument in a server "
             "that runs from a .toml config: written into it, then the server restarts")
        self.add_service = item(menu, "servers", "Keep a server running...", self.add_service_dialog,
                                enabled=False)  # (until the first scan says whether there is systemd: _on_scan)
        item(menu, "globe", "Devices on another computer...", self.remote_dialog, "Ask a server on another computer "
             "which devices it has and list them in devices.toml")
        menu.addSeparator()
        self.add_sim = item(menu, "live", "Simulated instruments", self.start_simulator, "Start insthub sim: a scope, "
                            "a generator, a camera and a spectrum analyzer, without hardware")

    def add_button(self) -> QtWidgets.QPushButton:
        button = ui.button("Add", "plus", kind="primary", tip="A new server, a server file to keep running, or "
                           "devices on another computer")
        button.setMenu(self.add_menu)
        return button

    @property
    def previews_on(self) -> bool:
        return self.settings.value("previews", True, type=bool)

    def preview_choice(self, name: str) -> str | None:
        """The stream the preview of device `name` was told to show (see add_preview_choices); None: one
        picked by inventory.preview_stream."""
        return str(self.settings.value(f"preview-stream/{name}", "")) or None

    def choose_preview(self, s: Server, name: str, stream: str | None) -> None:
        if stream:
            self.settings.setValue(f"preview-stream/{name}", stream)
        else:
            self.settings.remove(f"preview-stream/{name}")
        self._fetch_previews(s)  # the new stream's last frame now, not at the next probe

    def add_preview_choices(self, menu: QtWidgets.QMenu, s: Server, name: str) -> None:
        """Items of `menu` that choose the stream the device's preview shows, on its tile and its page."""
        d = s.device(name)
        streams = {n: st for n, st in d["streams"].items() if n != "state"} if d else {}
        chosen = self.preview_choice(name)
        shown = preview_stream(d, chosen, s.shown.get(name, (None,))[0]) if d else None
        menu.setToolTipsVisible(True)

        def item(text, stream, checked, enabled=True, tip=""):
            action = menu.addAction(text)
            action.setCheckable(True)
            action.setChecked(checked)
            action.setEnabled(enabled)
            action.setToolTip(tip)
            action.triggered.connect(lambda *_: self.choose_preview(s, name, stream))

        item("Automatic", None, chosen is None, tip="A stream that is publishing now; if none is, the one "
             "already shown")
        menu.addSeparator()
        for n, st in streams.items():
            big = elements(st["kind"]) > _preview_limit(s)
            item(f"{n}\t{st['kind'] or 'nothing yet'}", n, chosen is not None and n == shown,
                 st["time"] is not None and not big,
                 "Too large a frame to preview" if big else st["doc"] or "")

    def preview_menu(self, s: Server, name: str, pos) -> None:
        if not self.previews_on:
            return
        menu = QtWidgets.QMenu(self)
        self.add_preview_choices(menu, s, name)
        menu.exec(pos)

    def _desktop_switched(self, *_) -> None:
        if not self._closed and self.settings.value("theme", "system") == "system":
            self.apply_theme()

    def apply_theme(self) -> None:
        """Colour the window as the settings (or the desktop) say, and redraw it."""
        t = ui.theme(str(self.settings.value("theme", "system")))
        ui.use(t)
        size = self.font().pointSizeF()
        self.setStyleSheet(ui.stylesheet(t, size if size > 0 else 10.0))
        editor.retheme_all(self)  # (the colours of the code, which no stylesheet gives)
        if self._style_app:
            QtWidgets.QApplication.instance().setPalette(ui.palette(t))
        for widget in self.findChildren(QtWidgets.QWidget):
            widget.update()
        self.render()

    # -- plumbing ------------------------------------------------------------
    def submit(self, pool, fn, done, failed=None, finish: bool = False) -> None:
        """Run `fn` on a worker thread; `done(result)` or `failed(exception)` then runs in the GUI thread.
        A job still running when the window quits does not keep the program from ending (see _Workers),
        unless `finish`: what the user asked to change (a service started, a server restarted) is done."""
        def ok(result):
            if not self._closed:
                done(result)

        def error(exc):
            if not self._closed:
                (failed or self._report)(exc)

        try:
            future = pool.submit(fn)
        except RuntimeError:  # shutting down
            return
        if finish:
            self._unfinished.add(future)
            future.add_done_callback(self._unfinished.discard)
        deliver(future, ok, error)

    def finish(self) -> None:
        """Wait until what the user asked for (act(), a restart) is done; the program then ends."""
        futures.wait(list(self._unfinished))

    def say(self, text: str, ms: int = 5000) -> None:
        """A short message at the bottom of the window (ms=0: until the next one)."""
        self.toast.show_message(text, ms)

    def _report(self, exc) -> None:
        self.say(ui.error_text(exc), 8000)

    def act(self, doing: str, fn, done, after=None) -> None:
        """A user's action: say what is happening, then what came of it.  `done` is the
        message (or makes it from the result); `after()` runs once it is over, either way."""
        self.say(f"{doing}...", 0)

        def ok(result):
            self.say(done if not callable(done) else done(result), 6000)
            self.refresh()
            if after is not None:
                after()

        def failed(exc):
            self.toast.hide()
            QtWidgets.QMessageBox.warning(self, "insthub", f"{doing} failed.\n\n{exc}")
            self.refresh()
            if after is not None:
                after()

        self.submit(self.actions, fn, ok, failed, finish=True)

    def confirm(self, title: str, text: str, action: str, parent: QtWidgets.QWidget | None = None) -> bool:
        """Ask first (ui.confirm), over `parent` (a window of a file: file_window.FileEditor), else this one."""
        return ui.confirm(parent or self, title, text, action)

    def _code_owners(self) -> list:
        """What holds code that can be changed and saved, each in its box `code`: the recipe open on
        a device's page and on the Recipes page (cookbook._Recipes), and each file's window open
        (file_window.FileEditor, in file_editors until it is closed).  Each saves its box (save(): whether
        it is saved now) and makes the copy kept of it (unsaved_copy()).  Not a form (a server's
        "more keys"): its own Save and Cancel are what keeps or drops its edits."""
        return [self.device_page.recipes, self.recipes_page.view, *self.file_editors.values()]

    def _unsaved_owners(self, boxes=None) -> list:
        """Of _code_owners(), those whose box has edits not saved (and is one of `boxes`, if given)."""
        return [owner for owner in self._code_owners()
                if owner.code.is_dirty() and not owner.code.isReadOnly()
                and (boxes is None or any(owner.code is box for box in boxes))]

    def unsaved(self) -> list[editor.CodeEdit]:
        """The code boxes of the window (on any page) and of its files' windows open (FileEditor)
        that have edits not saved (see _code_owners)."""
        return [owner.code for owner in self._unsaved_owners()]

    def ask_unsaved(self, why: str, boxes=None) -> bool:
        """Before what would hide or drop edits not saved, in `boxes` (default: unsaved()): ask
        whether to save them first ("save": what holds each box saves it, see _code_owners),
        throw them away ("discard": CodeEdit.revert) or stay ("cancel").  `why`: what is about to
        happen, as in "Save them before you <why>?".  True: go on (nothing to ask, saved, or thrown
        away); False: stay, the edits as they are (also when one could not be saved: its page says
        why, and its window comes up to say it, from the tray too)."""
        owners = self._unsaved_owners(boxes)
        if not owners:
            return True
        dirty = [owner.code for owner in owners]
        choice = self._unsaved_choice(dirty, why)
        if choice == "save":
            left = [owner.code for owner in owners if not owner.save()]
            for window in dict.fromkeys(box.window() for box in left):
                if window is not self:
                    _front(window, activate=False)  # (it comes up; the focus stays where it is)
                elif not self.isVisible() or self.isMinimized():
                    self.bring_up()
            return not left
        if choice == "discard":
            for box in dirty:
                box.revert()
            return True
        return False

    def _may_leave(self, why: str) -> bool:
        """Whether the page shown may be left (or show another device): its code boxes have no edits
        not saved, or ask_unsaved() asked and they are saved or thrown away now.  (Those of the
        other pages are hidden already.)"""
        page = self.pages.currentWidget()
        return self.ask_unsaved(why, [box for box in self.unsaved() if page is not None and page.isAncestorOf(box)])

    def _unsaved_choice(self, boxes: list, why: str) -> str:
        """Ask: "save", "discard" or "cancel" (over the window of the boxes, if they are in one)."""
        names = [box.accessibleName() or "A code box" for box in boxes]
        said = (f"{names[0]} has changes that are not saved." if len(names) == 1 else
                "These have changes that are not saved:\n" + "\n".join(f"• {name}" for name in names))
        windows = {box.window() for box in boxes}
        over = windows.pop() if len(windows) == 1 else self  # (a file's own window: the question is on it)
        buttons = QtWidgets.QMessageBox.StandardButton
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Question, "Unsaved changes",
                                    f"{said}\n\nSave them before you {why}?",
                                    buttons.Save | buttons.Discard | buttons.Cancel, over)
        box.setDefaultButton(buttons.Save)
        box.setEscapeButton(buttons.Cancel)
        box.exec()
        clicked = box.clickedButton()  # (None: closed otherwise, as Cancel)
        chosen = box.standardButton(clicked) if clicked is not None else buttons.Cancel
        return {buttons.Save: "save", buttons.Discard: "discard"}.get(chosen, "cancel")

    def copy(self, text: str) -> None:
        QtWidgets.QApplication.clipboard().setText(text)
        self.say("Copied", 2500)

    # -- looking -------------------------------------------------------------
    def refresh(self) -> None:
        ended = [p for p in self._spawned if not p.running]  # (once: one that ends meanwhile is seen next time)
        self._spawned = [p for p in self._spawned if p not in ended]
        for p in ended:  # a server or a window this window started that failed (at start, often) says why
            failure = p.failure()
            if failure:
                self.say(f"{p.title} ended with an error: {failure.splitlines()[-1]} (its log: {p.log})", 15000)
                box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Warning, "insthub",
                                            f"{p.title} ended with an error.", QtWidgets.QMessageBox.StandardButton.Ok,
                                            self)  # all of what it said at the end (a config's every problem)
                box.setInformativeText(f"{failure}\n\nIts log: {p.log}")
                box.setModal(False)
                box.show()
        if not self._scanning:
            self._scanning = True
            self.submit(self.probes, self._scan, self._on_scan, self._on_scan_failed)

    def _scan(self) -> dict:
        """(On a worker) the servers and services, and why this window runs older code, if it does
        (the first look notes the times of its code: see extensions.outdated_here); also how many
        times the window had changed autostart.toml when it began."""
        writes = self._autostart_writes
        return {**self.backend.scan(), "here": extensions.outdated_here(), "writes": writes}

    def _on_scan_failed(self, exc) -> None:
        self._scanning = False
        self._report(exc)

    def _on_scan(self, found: dict) -> None:
        first = not self._scanned
        self._scanning, self._scanned = False, True
        self._remote_error = found["remote_error"]
        if found["writes"] == self._autostart_writes:  # (else the window has changed it since it was read)
            self.autostart, self._autostart_error = found["autostart"], found["autostart_error"]
        if found["here"] != self.outdated_here:
            self.outdated_here = found["here"]
            self.settings_page.show_outdated(self.outdated_here)
        units = found["services"]
        self._systemd = units is not None
        by_pid = {u["pid"]: u for u in units or () if u["pid"]}
        fresh: dict[str, Server] = {}
        taken, local_addresses = set(), set()
        for info in found["servers"]:
            key = f"local:{info['server']}"
            s = self.servers.get(key) or Server(key, info["server"], "local")
            if s.pid not in (None, info.get("pid")):  # restarted: what we knew is stale
                s.forget_live_data()
            s.pid, s.started = info.get("pid"), info.get("started")
            s.addresses, s.declared = list(info.get("addresses", ())), list(info.get("devices", ()))
            s.python = info["python"] if isinstance(info.get("python"), str) else None  # (another insthub's: none)
            s.entry = info
            s.service = by_pid.get(s.pid)
            if s.service:
                taken.add(s.service["name"])
            fresh[key] = s
            local_addresses.update(s.addresses)
        self._local_ids = {registry.identity(info) for info in found["servers"]}
        for u in units or ():
            if u["name"] not in taken:
                key = f"service:{u['name']}"
                s = self.servers.get(key) or Server(key, u["name"], "service")
                s.service = u
                fresh[key] = s
        for address, names in found["remote"].items():
            if address in local_addresses or self._here.get(address) in self._local_ids:
                continue  # a server of this computer, which has its card (devices.toml may name it by an IP of ours)
            key = f"remote:{address}"
            s = self.servers.get(key) or Server(key, address.partition("://")[2], "remote", [address])
            s.declared = sorted(names)
            fresh[key] = s
        for key, old in self.servers.items():
            if old.address and (key not in fresh or fresh[key].address != old.address):
                self._forget_address(old.address)
        self.servers = fresh
        self.add_service.setEnabled(True)
        self.add_service.setToolTip(  # (forms.ServiceDialog: a service, or else the window starts it)
            "Run an existing .toml config or .py server in the background, at login or only when you start it "
            "(systemd user service)" if self._systemd else "Run an existing .toml config or .py server in the "
            "background, now and whenever this window opens")
        self.add_sim.setEnabled(not any(s.name == "sim" for s in fresh.values() if s.origin == "local"))
        running = {p.pid for p in self._spawned if p.running}
        self.listed_once_up = {pid: v for pid, v in self.listed_once_up.items() if pid in running}
        for s in fresh.values():  # listed under the name it took, once it runs
            listing = self.listed_once_up.pop(s.pid, None) if s.origin == "local" else None
            if listing is not None and listing[0] != s.name:
                self.set_with_window(s.name, True, *listing[1:], instead_of=listing[0])
        self.render()
        self._watch_health()
        for s in fresh.values():
            if s.address and not s.probing and s.origin != "service":
                self._probe(s)
        if first:
            self._start_listed()

    def _start_listed(self) -> None:
        """Start the servers autostart.toml lists, once, after the window's first scan: each one that
        does not run here (one left running when a window quit does) and whose name no service has
        (the service owns it).  One that cannot be started (its file is gone) is said, also on the
        Servers page, and stays listed.  From a file that cannot be read, none is started."""
        if self._autostart_error:
            self.say(f"{self._autostart_error}; no server was started from it", 15000)
            return
        taken = {s.name for s in self.servers.values() if s.origin == "local"} | \
            {s.service["name"] for s in self.servers.values() if s.service}
        listed = {name: entry for name, entry in self.autostart.items() if name not in taken}

        def commands():  # (on a worker: it looks at the files) what starts each one, and where; what cannot
            ready, problems = {}, {}
            for name, entry in listed.items():
                try:
                    ready[name] = autostart_command(name, entry)
                except BusError as e:
                    problems[name] = f"{name} was not started: {e}"
            return ready, problems

        def start(found):
            ready, self._not_started = found
            for name, (command, cwd) in ready.items():
                self.start_server(command, name, cwd)
            if self._not_started:
                self.say("; ".join(self._not_started.values()), 15000)
                self.render()

        if listed:
            self.submit(self.actions, commands, start)

    @property
    def autostart_problems(self) -> list[str]:
        """What is wrong with autostart.toml: why it cannot be read (as the last scan found), and why a
        server it lists was not started when the window opened, while it is listed and does not run."""
        running = {s.name for s in self.servers.values() if s.origin == "local"}
        said = [why for name, why in self._not_started.items() if name in self.autostart and name not in running]
        return [self._autostart_error, *said] if self._autostart_error else said

    def _forget_address(self, address: str) -> None:
        """Close the connection to an address no card shows any more, and forget its devices' UIs."""
        self.submit(self.actions, lambda: self.backend.forget(address), lambda _: None)
        self._uis.pop(address, None)

    def _probe(self, s: Server) -> None:
        s.probing = True
        address, entry = s.address, s.entry

        def ask():  # (on a worker) what it says, and why it runs older code than its folders hold, if it does
            result = self.backend.probe(address)
            return {**result, "outdated": extensions.outdated(entry, result["devices"])}

        def done(result):
            s.probing = False
            if self.servers.get(s.key) is not s:
                return
            if s.origin == "remote" and registry.identity(result["info"]) in self._local_ids:
                self._here[address] = registry.identity(result["info"])  # a server of this computer after all
                self.servers.pop(s.key)
                self._forget_address(address)
                self.render()
                return
            if s.probe is not None and self.tray is not None:  # an agent that arrived since the last look
                before = {c["pid"] for c in s.probe["clients"] or () if c["agent"]}
                for c in result["clients"] or ():
                    if c["agent"] and c["pid"] not in before and c["pid"] not in self._agents_told:
                        self._agents_told.add(c["pid"])
                        self.tray.alert("An AI agent is using the instruments",
                                        f"{c['program']} connected to {s.name}.", ("server", s.key))
            now = time.monotonic()
            if s.probe and now > s.probed_at:
                for dev, d in result["devices"].items():
                    old = s.probe["devices"].get(dev)
                    for stream, st in d["streams"].items():
                        before = old["streams"].get(stream) if old else None
                        if before is not None and st["seq"] >= before["seq"]:
                            s.rates[(dev, stream)] = (st["seq"] - before["seq"]) / (now - s.probed_at)
            s.probe, s.probed_at, s.error = result, now, None
            if s.origin == "remote":
                s.name = result["info"].get("server") or s.name
            self._look_up_uis(s)  # its devices' UIs found out before a right-click on a tile asks for them
            self._fetch_previews(s)
            self._changed()

        def failed(exc):
            s.probing = False
            if self.servers.get(s.key) is not s:
                return
            s.probe, s.error, s.rates = None, str(exc) or type(exc).__name__, {}
            self._changed()

        self.submit(self.probes, ask, done, failed)

    def _fetch_previews(self, s: Server) -> None:
        """Fetch the last frame of the stream each device's preview shows (preview_stream), where a new
        one was published."""
        if not self.previews_on or not self.isVisible() or not s.address or not s.probe:
            return
        limit = _preview_limit(s)
        for name, d in s.probe["devices"].items():
            stream = preview_stream(d, self.preview_choice(name), s.shown.get(name, (None,))[0])
            if stream is None:
                s.previews.pop(name, None)
                continue
            st = d["streams"][stream]
            if name in s.fetching or s.shown.get(name) == (stream, st["seq"]) or elements(st["kind"]) > limit:
                continue
            s.fetching.add(name)

            def done(result, name=name, stream=stream):
                s.fetching.discard(name)
                if result is None or self.servers.get(s.key) is not s:
                    return
                seq, stamp, kind, data, unit = result
                history = ()
                if kind == "number":
                    values = s.history.setdefault((name, stream), collections.deque(maxlen=HISTORY))
                    values.append(data)
                    history = tuple(values)
                s.previews[name] = ui.Preview(kind, _qimage(data) if kind == "image" else data, unit, stream,
                                              stamp, history)
                s.shown[name] = (stream, seq)
                self._changed(health=False)

            def failed(exc, name=name):
                s.fetching.discard(name)

            self.submit(self.probes, lambda a=s.address, n=name, st=stream: self.backend.latest(a, n, st),
                        done, failed)

    def _changed(self, health: bool = True) -> None:
        self.render()
        if health:
            self._watch_health()

    # -- showing -------------------------------------------------------------
    def _ordered(self) -> list[Server]:
        return sorted(self.servers.values(), key=lambda s: (_ORIGIN_ORDER[s.origin], s.name.lower()))

    def render(self) -> None:
        """Bring the sidebar and the page on show up to date (the others catch up when shown)."""
        servers = self._ordered()
        page = self.pages.currentWidget()
        for key, mark in list(self.restarting.items()):  # a restart is over once its new process is seen
            proc, back = mark["proc"], self._restarted(mark)
            if back is None and not (proc is not None and not proc.running):
                continue
            del self.restarting[key]  # (a new process that ended at once: refresh() says why)
            if back is None:
                continue
            follow, self._follow = (self._follow, None) if self._follow and self._follow[0] == key else (None, self._follow)
            if follow is not None and page is (self.servers_page if follow[1] is None else self.devices_page):
                if follow[1] is not None and follow[1] in self.servers[back].device_names():
                    self.open_device(back, follow[1], ask=False)  # its page again, where the restart left it
                else:
                    self.open_server(back, ask=False)
                return  # (each renders)
            if self._detail and self._detail[1] == key and back != key:  # on show, under a new key (a service
                self._detail = (self._detail[0], back, *self._detail[2:])  # started, a rename): it follows
        self.sidebar.sync(servers, len(self.agents()), self._scanned, self.outdated_here)
        if page is self.devices_page:
            self.devices_page.sync(servers, self._scanned, self.previews_on)
        elif page is self.servers_page:
            self.servers_page.sync(servers, self._scanned)
        elif page is self.device_page:
            s = self.servers.get(self._detail[1])
            if s is None or self._detail[2] not in s.device_names():
                key, name = self._detail[1], self._detail[2]
                self.show_page("devices", ask=False)
                if key in self.restarting:  # it comes back on its own once the server is up again
                    self._follow = (key, name)
            else:
                self.device_page.show_device(s, self._detail[2])
        elif page is self.server_page:
            s = self.servers.get(self._detail[1])
            if s is None:
                key = self._detail[1]
                self.show_page("servers", ask=False)
                if key in self.restarting:  # it comes back on its own once the server is up again
                    self._follow = (key, None)
            else:
                self.server_page.show_server(s)
        elif page is self.recipes_page:
            self.recipes_page.sync(self.known_recipes())
        elif page is self.agents_page:
            self.agents_page.show_connected()

    def _go(self, page: QtWidgets.QWidget, select: str, detail: tuple | None, why: str,
            ask: bool = True) -> bool:
        """Show `page`, with `select` chosen in the sidebar and `detail` as what it shows (see
        _detail); first, if a code box of the page shown has edits not saved, whether to save them
        (_may_leave; `why`: what is about to happen, as in "Save them before you <why>?").  Not
        `ask`: the window goes elsewhere itself, as render() does (the page shown is gone, or a
        restart is over), and those edits stay on the page left.  Returns whether it went (the
        caller then renders)."""
        if ask and not self._may_leave(why):
            return False
        self._detail, self._follow = detail, None  # (another page chosen: no restart takes it back)
        self.pages.setCurrentWidget(page)
        self.sidebar.select(select)
        return True

    def show_page(self, name: str, ask: bool = True, why: str = "") -> None:
        """One of the pages of the sidebar: "devices", "servers", "recipes", "agents" or "settings"
        (`ask`, `why`: see _go; `why` is "go to <its name>" unless given)."""
        page = {"devices": self.devices_page, "servers": self.servers_page, "recipes": self.recipes_page,
                "agents": self.agents_page, "settings": self.settings_page}[name]
        if not self._go(page, name, None, why or f"go to {self.sidebar.nav[name].text()}", ask):
            return
        if name == "recipes":
            self._recipes_at = -math.inf  # (read again now: you may have just written one)
            self.recipes_page.view.close_recipe()  # (the tiles, as Devices shows its tiles)
        elif name == "agents":
            self.agents_page.check()
        elif name == "settings":
            self.settings_page.sync()
        self.render()

    def open_device(self, key: str, name: str, ask: bool = True) -> None:
        """The page of device `name` of the server `key` (`ask`: see _go).  Back goes to the server's
        page if it was opened from there, else to Devices."""
        s = self.servers.get(key)
        from_server = self.pages.currentWidget() is self.server_page
        if s is None or not self._go(self.device_page, "servers" if from_server else "devices",
                                     ("device", key, name), f"open {name}", ask):
            return
        if s.address in self._uis:  # its UIs looked up again (manifests and your list of extensions change)
            self._uis[s.address] = -math.inf, *self._uis[s.address][1:]
        self._recipes_at = -math.inf
        self._back = ("server", key) if from_server else "devices"
        self.device_page.header.back.setText(s.name if from_server else "Devices")
        self.render()

    def _restarted(self, mark: dict) -> str | None:
        """The key of the server a restart started, once a scan sees it (another pid than before;
        under its key, or the new process's pid, or its service's name)."""
        for key, s in self.servers.items():
            if s.origin != "local" or s.pid is None or s.pid == mark["old"]:
                continue
            if key == mark["key"] or (mark["proc"] is not None and s.pid == mark["proc"].pid) or \
                    (mark["unit"] is not None and (s.service or {}).get("name") == mark["unit"]):
                return key
        return None

    def open_server(self, key: str, ask: bool = True, why: str = "") -> None:
        """The page of the server `key` (`ask`, `why`: see _go; `why` is "open <its name>" unless given)."""
        if key in self.servers and self._go(self.server_page, "servers", ("server", key),
                                            why or f"open {self.servers[key].name}", ask):
            self.render()

    def go_back(self) -> None:
        """From a device's page, to its server's if it was opened from there (else to Devices); from a
        server's, to Servers."""
        if self._detail is None:
            return
        if self._detail[0] == "device" and self._back != "devices" and self._back[1] in self.servers:
            self.open_server(self._back[1], why="go back")
        else:
            self.show_page("devices" if self._detail[0] == "device" else "servers", why="go back")

    def find(self) -> None:
        self.show_page("devices")
        self.devices_page.search.setFocus()
        self.devices_page.search.selectAll()

    def agents(self) -> dict[int, tuple[str, list[str]]]:
        """The AI agents connected right now: pid -> (name, the servers it uses)."""
        found: dict[int, tuple[str, list[str]]] = {}
        for s in self.servers.values():
            for c in (s.probe["clients"] if s.probe else None) or ():
                if c["agent"]:
                    found.setdefault(c["pid"], (c["program"], []))[1].append(s.name)
        return found

    def device_menu(self, key: str, name: str, pos) -> None:
        s = self.servers.get(key)
        if s is None:
            return
        d = s.device(name)
        connected = bool(d and d["status"]["connected"])
        paused = bool(d and d["status"].get("paused"))
        menu = QtWidgets.QMenu(self)
        menu.setToolTipsVisible(True)
        item = pages.menu_action
        item(menu, "forward", "Open", lambda: self.open_device(key, name))
        live_ok, why = self.can_view(s, d)
        item(menu, "live", "Live view", lambda: self.live_view(s, name), why, live_ok)
        ext, uis, _ = self.device_uis(s, name) or (None, [], None)
        open_ok, why = self.can_open(s)
        for ui_ in uis:
            item(menu, "window", f"Open {ui_.title}", lambda ui_=ui_: self.open_ui(s, name, ext, ui_),
                 why or f"Its extension's {ui_.kind}, in a window of its own", open_ok)
        if self.previews_on and d and sum(n != "state" for n in d["streams"]) > 1:
            self.add_preview_choices(menu.addMenu(ui.icon("live"), "Preview shows"), s, name)
        menu.addSeparator()
        can_pause, why = self.can_pause(d)
        if paused:
            item(menu, "start", "Resume", lambda: self.device_action(s, name, "$resume"), pages.RESUME_TIP)
        else:
            item(menu, "pause", "Pause", lambda: self.device_action(s, name, "$pause"), why or pages.PAUSE_TIP,
                 can_pause)
        item(menu, "power", "Connect now", lambda: self.device_action(s, name, "$open"),
             enabled=d is not None and not connected and not paused)
        item(menu, "release", "Release", lambda: self.device_action(s, name, "$release"), pages.RELEASE_TIP,
             connected)
        menu.addSeparator()
        config = toml_config(s)
        if config is not None:
            item(menu, "edit", f"Edit in {config.name}...", lambda: self.edit_config(key, name))
        item(menu, "copy", "Copy its name", lambda: self.copy(name))
        menu.exec(pos)

    def server_menu(self, key: str, pos) -> None:
        s = self.servers.get(key)
        if s is None:
            return
        menu = QtWidgets.QMenu(self)
        item = pages.menu_action
        item(menu, "forward", "Open", lambda: self.open_server(key))
        running, u = s.origin == "local", s.service
        if u and not running:
            item(menu, "start", "Start", lambda: self.service_action(s, "start"))
        if running and (u or self.started_here(s)):  # a service, or a server the window started
            item(menu, "refresh", "Restart", lambda: self.restart_server(s, ask=True))
        if self.update_plan(s):
            item(menu, "up", "Update", lambda: self.update_servers([s]))
        if u and running:
            item(menu, "stop", "Stop", lambda: self.service_action(s, "stop"))
        elif self.stoppable(s):
            item(menu, "stop", "Stop", lambda: self.stop_server(s))
        if self.log_source(s):
            item(menu, "logs", "Logs", lambda: self.show_logs(s))
        config = toml_config(s)
        if config is not None:
            menu.addSeparator()
            item(menu, "edit", f"Edit {config.name}...", lambda: self.edit_config(key))
        menu.exec(pos)

    # -- managing ------------------------------------------------------------
    def device_action(self, s: Server, device: str, method: str) -> None:
        address = s.address
        doing = {"$open": f"Connecting {device}", "$release": f"Releasing {device}", "$pause": f"Pausing {device}",
                 "$resume": f"Resuming {device}"}[method]
        d = s.device(device) or {"status": {}}
        st = d["status"]
        if method == "$resume" and st.get("paused") and not paused_here(st["paused"], s.origin == "local"):
            who = paused_by(st["paused"], s.origin == "local")
            if not self.confirm(f"Resume {device}?", f"{who} paused {device} at {clock(st['paused']['since'])}, "
                                "perhaps to use the instrument by hand. Resume it anyway? Its commands run again, "
                                "and it reconnects if it was connected.", "Resume"):
                return
        if method == "$pause":
            users = sorted({c["program"] for c in (s.probe or {}).get("clients") or ()
                            if any(sub.startswith(device + "/") for sub in c.get("subscriptions", ()))})
            busy = busy_with(st) if st.get("busy") != "$pause" else None
            if (users or busy) and not self.confirm(
                    f"Pause {device}?", (f"{', '.join(users)} {'is' if len(users) == 1 else 'are'} watching it. "
                                         if users else "") + (f"It is busy with {busy}; the pause waits for it. "
                                                              if busy else "") +
                    "While it is paused, every program's calls to it fail. Pause it?", "Pause"):
                return
        def call():
            if method not in ("$pause", "$resume"):
                return self.backend.call(address, device, method)
            args = ("insthub gui", PROCESS_TOKEN) if method == "$pause" else ()
            try:  # its reply waits for the command under way: do not wait for a long one here
                return self.backend.call(address, device, method, *args, timeout=5.0)
            except TimeoutError:
                return None  # it takes effect once that command has finished: the tile says so

        def result(status):
            if status is None:
                running = busy_with(st) or "what it is doing (a periodic task, say)"
                return f"{device}: pausing; it is closed once {running} finishes" if method == "$pause" else \
                    f"{device}: resuming once {running} finishes" if busy_with(st) else \
                    f"{device}: resuming; opening the instrument takes a while"
            if status.get("paused"):
                return f"{device}: paused; its commands fail until you resume it"
            if status["connected"]:
                return f"{device}: connected" + (" again" if method == "$resume" else "")
            if status["error"] is None:
                return f"{device}: resumed; it opens on first use" if method == "$resume" else f"{device}: not opened"
            return f"{device}: {status['error']}" if status["error"] == "released" else \
                f"{device}: not connected ({status['error']})"

        self.act(doing, call, result)

    def task_action(self, s: Server, device: str, task: str, on: bool) -> None:
        address = s.address
        self.act(f"{'Starting' if on else 'Stopping'} {device}.{task}",
                 lambda: self.backend.call(address, device, "$task", task, on, None, timeout=10.0),
                 f"{device}.{task}: {'running' if on else 'stopped'}")

    @staticmethod
    def can_open(s: Server) -> tuple[bool, str]:
        """Whether a program of its own (a live view, a UI) can reach the server, and if not, why."""
        if not s.address or s.address.startswith("inproc://"):
            return False, "Only for servers in other programs"
        return True, ""

    def can_view(self, s: Server, d: dict | None) -> tuple[bool, str]:
        """Whether Live view makes sense for device `d` (None: its server does not answer), and if not, why."""
        reachable, why = self.can_open(s)
        if not reachable:
            return False, why
        if importlib.util.find_spec("pyqtgraph") is None:
            return False, "Live plots need pyqtgraph: pip install 'insthub[gui]'"
        if d is not None and not any(n != "state" for n in d["streams"]):
            return False, "It publishes no streams to plot"
        if d is not None and d["status"].get("paused"):
            return False, "It is paused: it publishes nothing until it is resumed"
        return True, ""

    @staticmethod
    def can_pause(d: dict | None) -> tuple[bool, str]:
        if d is None:
            return False, "Its server does not answer"
        if "paused" not in d["status"]:
            return False, "Its server runs an older insthub, which cannot pause a device"
        return True, ""

    def live_view(self, s: Server, device: str) -> None:
        command = [sys.executable, "-m", "insthub", "-a", s.address, "view", device]
        self._start(f"the live view of {device}",
                    lambda: spawn(command, ui_log(device), f"The live view of {device}"))

    def device_uis(self, s: Server, device: str) -> tuple | None:
        """What a device can open here, as extensions.device_uis() says: (its extension, its UIs, why
        it has none); None until a worker has found out (see _look_up_uis)."""
        d = s.device(device)
        wanted = extensions.named(d) if d else None
        if wanted is None or not s.address:
            return None, [], None
        self._look_up_uis(s)
        _, extension_of, found = self._uis.get(s.address, (None, {}, {}))
        return found.get(device) if extension_of.get(device) == wanted else None

    def _look_up_uis(self, s: Server) -> None:
        """Find out on a worker what the devices of a server that name an extension can open here
        (extensions.server_uis: it reads manifests and the registry, and may ask systemd), for all of
        them at once: unless that was found out for the same devices and extensions less than
        UIS_FRESH seconds ago (manifests and your list of extensions change), or is under way.
        What was known stays on show meanwhile; the window renders again if anything changed."""
        address = s.address
        devices = {name: d for name, d in (s.probe["devices"] if s.probe else {}).items() if extensions.named(d)}
        extension_of = {name: d["extension"] for name, d in devices.items()}
        asked, known, _ = self._uis.get(address, (-math.inf, None, {}))
        if not devices or address in self._uis_asking or (
                known == extension_of and time.monotonic() - asked <= UIS_FRESH):
            return
        self._uis_asking.add(address)
        asked = time.monotonic()

        def found(result):
            self._uis_asking.discard(address)
            before = self._uis.get(address)
            self._uis[address] = asked, extension_of, result
            if before is None or before[1:] != (extension_of, result):
                self.render()

        self.submit(self.probes, lambda: extensions.server_uis(devices, address), found,
                    lambda exc: found(dict.fromkeys(devices, (None, [], ui.error_text(exc)))))

    def known_recipes(self) -> tuple | None:
        """Every recipe, as recipes.available() says: (recipes, the files that cannot be read); None
        until a worker has read them, after which the window renders again.  Read again after
        RECIPES_FRESH seconds, and when a page that shows them opens (a file that did not change is
        not read again); the extensions are looked for again after UIS_FRESH seconds.  What a read
        begun before a file changed here (recipes_changed) found is taken only if nothing was known
        yet; they are read again then."""
        if self._recipes_reading or time.monotonic() - self._recipes_at <= RECIPES_FRESH:
            return self._recipes
        self._recipes_reading, self._recipes_at = True, time.monotonic()
        changes = self._recipes_changes
        found, when = self._extensions
        discovered = found if time.monotonic() - when <= UIS_FRESH else None

        def read():
            exts = extensions.discover() if discovered is None else discovered  # (it may ask systemd)
            return exts, recipes.available(exts)

        def done(result):
            self._recipes_reading = False
            if discovered is None:
                self._extensions = result[0], time.monotonic()
            stale = self._recipes_changes != changes  # (a file changed here since: this is older)
            if result[1] != self._recipes and (not stale or self._recipes is None):
                self._recipes = result[1]
                self.render()
            elif self._recipes_at == -math.inf:
                self.render()  # (asked for again meanwhile: render reads them again)

        def failed(exc):
            self._recipes_reading = False
            self._recipes = [], [ui.error_text(exc)]
            self.render()

        self.submit(self.actions, read, done, failed)
        return self._recipes

    def device_recipes(self, device: str) -> tuple | None:
        """The recipes that use a device (those whose `devices` name it), from known_recipes()."""
        known = self.known_recipes()
        return None if known is None else ([r for r in known[0] if device in r.devices], known[1])

    def recipes_changed(self, recipe: recipes.Recipe | None = None, file: Path | None = None) -> None:
        """A recipes file changed (Save as recipe; a recipe's code saved; a file saved in its
        window, or made: `file`): read them again now.  The file of `recipe` (or `file`) is read at
        once, here, so that every page shows its recipes as they are now (the others follow from a
        worker).  (The page that saved it has just read it: recipes.read_file finds what the file
        says in its cache.)"""
        listed, problems = self._recipes if self._recipes is not None else ([], [])
        whose = recipe or next((r for r in listed if file is not None and recipes._same_file(r.file, Path(file))), None)
        if whose is not None:  # (whose recipes they are, and with which Python: as the list has them)
            file, read_as = whose.file, (whose.origin, whose.python)
        else:  # (a new file of yours; else not a file the window lists: the worker reads them all)
            read_as = recipes.origin_of(file) if file is not None else None
        if read_as is not None and self._recipes is not None:
            file = Path(file)
            found, said = recipes.read_file(file, *read_as)
            at = next((i for i, r in enumerate(listed) if r.file == file), len(listed))
            listed = [r for r in listed if r.file != file]
            listed[at:at] = found
            self._recipes = listed, [p for p in problems if getattr(p, "file", None) != file] + said
        self._recipes_changes += 1  # (a read under way began before: see known_recipes)
        self._recipes_at = -math.inf
        self.render()

    def python_context(self, params: tuple = (), path: str | None = None) -> complete.PyContext:
        """What a recipe's code box completes from (complete.PyContext): each device of the servers
        the window knows, as its last probe described it ({} for one whose server does not answer),
        and where it is (its class, its server, whether it is simulated); the recipe's parameters
        and file.  The same object while none of that changed (a probe that finds only what the
        devices are doing now changes nothing: _what_it_is), so that the completions keep their
        cache."""
        servers = self._ordered()
        made = (tuple(params), path, tuple((s.name, tuple((name, _what_it_is(s.device(name) or {}))
                                                          for name in s.device_names())) for s in servers))
        if self._py_context is not None and self._py_context[0] == made:
            return self._py_context[1]
        devices: dict[str, dict] = {}
        where: dict[str, str] = {}
        for s in servers:
            for name in s.device_names():
                d = s.device(name) or {}
                if devices.get(name):  # (the same name on two servers: the first that describes it)
                    continue
                devices[name] = d
                where[name] = " · ".join(x for x in (d.get("type", ""), s.name, "simulated" if d.get("simulated")
                                                     else "") if x)
        context = complete.PyContext(devices=devices, where=where, params=tuple(params), path=path)
        self._py_context = made, context
        return context

    def driver_offers(self) -> tuple[tuple[str, str], ...]:
        """("module:Class", a few words) of each device the extensions offer (forms.offered_drivers),
        for a server file's driver = "...": insthub's own at once, those of the others as a worker
        last found them (extensions.discover, looked for again after UIS_FRESH seconds)."""
        found, when = self._extensions
        if found is None or time.monotonic() - when > UIS_FRESH:
            def keep(result):  # (failed: what was known, so that it is not asked again at once)
                self._extensions = (self._extensions[0] or [] if result is None else result), time.monotonic()

            self._ask_once("extensions", extensions.discover, keep)  # (it may ask systemd)
        if self._offers[0] is not found or not self._offers[1]:
            self._offers = found, forms.offered_drivers(found or [])
        return self._offers[1]

    def constructor_args(self, driver: str, folder: str = "", base: str | Path | None = None) -> tuple | None:
        """The arguments of a driver's constructor, as forms.constructor_args() reads them (on a
        worker: it imports insthub's own drivers), for a server file's keys: None until they are
        known, then what it found (believed for UIS_FRESH seconds; () if it cannot know)."""
        key = (driver, folder, str(base or ""))
        known = self._args.get(key)
        if known is None or time.monotonic() - known[1] > UIS_FRESH:
            def keep(found):  # (failed: (), as for a driver whose arguments cannot be known)
                self._args[key] = tuple(found or ()), time.monotonic()

            self._ask_once(key, lambda: forms.constructor_args(driver, folder, base), keep)
        return known[0] if known is not None else None

    def _ask_once(self, key, fn, keep) -> None:
        """Run fn() on a worker, unless one runs already for `key` (see _asking); then, in the GUI
        thread, `keep(what it returned)`, or keep(None) if it failed."""
        if key in self._asking:
            return
        self._asking.add(key)

        def done(result):
            self._asking.discard(key)
            keep(result)

        self.submit(self.actions, fn, done, lambda exc: done(None))

    def start_recipe(self, recipe: recipes.Recipe, values: dict) -> recipes.Run:
        """Run a recipe in a process of its own (recipes.start), which is stopped if the window quits
        for good (not when it goes to the tray).  Raises RecipeError for values it does not take."""
        job = recipes.start(recipe, values, capture=True)
        self._runs = [other for other in self._runs if not other.done()] + [job]
        return job

    def recipe_run(self, recipe: recipes.Recipe) -> recipes.Run | None:
        """The run of a recipe started from this window that has not ended, if one has not."""
        key = (str(recipe.file), recipe.name)
        return next((job for job in reversed(self._runs)
                     if not job.done() and (str(job.recipe.file), job.recipe.name) == key), None)

    def open_ui(self, s: Server, device: str, ext, ui_) -> None:
        """Start a UI of a device's extension (extensions.launch), with the extension's Python."""
        self._start(f"{ui_.title} for {device}", lambda: extensions.launch(ext, ui_.name, device, s.address))

    def _start(self, what: str, start) -> None:
        """Start a window for a device in a program of its own (`start()` -> inventory.Launched); if
        it fails, refresh() shows what it said."""
        try:
            self._spawned.append(start())
        except (OSError, ValueError) as e:
            QtWidgets.QMessageBox.warning(self, "insthub", f"Cannot open {what}.\n\n{e}")
            return
        self.say(f"Opening {what}...", 4000)

    def stoppable(self, s: Server) -> bool:
        """Whether Stop asks the server itself (stop_server): one running on this computer that is not
        a service (systemd stops that) and not inside this window; or one on another computer that
        answers and can be asked (its insthub has the server call "stop")."""
        if s.origin == "local":
            return not s.service and bool(s.pid) and s.pid != os.getpid()
        return s.origin == "remote" and s.supports("stop")

    def stop_server(self, s: Server) -> None:
        """Stop, for a server that stoppable() allows: once confirmed, it is asked to stop on a worker
        (Backend.stop), which returns once its devices have closed their instruments."""
        elsewhere = s.origin == "remote"
        where = f" on another computer ({s.address})" if elsewhere else ""
        if elsewhere:
            again = "Nothing on this computer can start it again."
        elif s.name in self.autostart:
            again = f"It starts again the next time this window opens ({autostart_file().name} lists it)."
        else:
            again = "It is not a service, so nothing starts it again by itself."
        if not self.confirm(f"Stop {s.name}?",
                            f"Stop the server “{s.name}”{where}?\n\nIts devices close their instruments, and "
                            f"programs using them get errors until it runs again. {again}", "Stop"):
            return
        self.act(f"Stopping {s.name}", lambda: self.backend.stop(s), f"{s.name} stopped")

    def service_action(self, s: Server, what: str) -> None:
        name = s.service["name"]
        unit = f"{service.PREFIX}{name}"
        questions = {
            "stop": ("Stop", f"Stop the service {unit}?\n\nIts devices close their instruments. It starts again "
                             "with Start" + (", or the next time your services start (at login, or at boot with "
                                             "lingering)." if s.service.get("enabled") else ".")),
            "remove": ("Remove", f"Remove the service {unit}?\n\nIt is stopped and no longer starts at login. The "
                                 "server's own files are not touched."),
        }
        if what in questions:
            action, text = questions[what]
            if not self.confirm(f"{action} {unit}?", text, action):
                return
        doing = {"start": "Starting", "stop": "Stopping", "remove": "Removing"}[what]
        done = {"start": "started", "stop": "stopped", "remove": "removed"}[what]
        self.act(f"{doing} {unit}", lambda: getattr(service, what)(name), f"{unit} {done}")

    def forget_remote(self, s: Server) -> None:
        names = list(s.declared)
        if not self.confirm("Remove from devices.toml?",
                            f"Stop listing {', '.join(names)} (on {s.address}) in devices.toml?\n\nPrograms on this "
                            "computer then no longer find them by name. The server itself is not affected.",
                            "Remove"):
            return
        self.act("Editing devices.toml", lambda: registry.edit_static_devices(remove=names),
                 lambda path: f"removed from {path}")

    def log_source(self, s: Server) -> tuple | None:
        """Where a server's log is, as (key, title, load: what reads it, on a worker thread): its
        service's journal, else the output of a server the window started, else what the server
        keeps of its own log (the server call "logs": for one started in a terminal, a program that
        hosts its own, one on another computer).  None for a server whose insthub is too old for it."""
        if s.service:
            name = s.service["name"]
            return name, f"{service.PREFIX}{name}: log", lambda: service.journal(name, 500)
        path = server_log(s.name)
        if s.origin == "local" and self.started_here(s) and path.is_file():  # (not an earlier server's of that name)
            return str(path), f"{s.name}: output", lambda: tail(path)
        address = s.address
        if address and s.supports("logs"):
            return (f"logs:{address}", f"{s.name}: log",
                    lambda: log_text(self.backend.client(address).logs(500)))
        return None

    def show_logs(self, s: Server) -> None:
        source = self.log_source(s)
        if source is None:
            return
        key, title, load = source
        dialog = self._logs.get(key)
        if dialog is None:
            dialog = self._logs[key] = pages.LogDialog(self, title, load)
        dialog.show()
        dialog.raise_()
        dialog.reload()

    def start_server(self, command: list[str], name: str, cwd: str | Path | None = None) -> Launched | None:
        """Start a server in the background (it outlives the window; Stop on its page ends it).  None
        if it cannot be started (said)."""
        try:
            proc = _spawn_server(command, name, cwd)
        except OSError as e:
            QtWidgets.QMessageBox.warning(self, "insthub", f"Cannot start {name}.\n\n{e}")
            return None
        self._spawned.append(proc)
        self.say(f"Starting {name}...", 4000)
        QtCore.QTimer.singleShot(STARTED_MS, self.refresh)
        return proc

    def restart_server(self, s: Server, after: str = "", ask: bool = False, name: str | None = None) -> None:
        """Start a server again, to use a changed config: its service, or one the window started (this
        one, or an earlier one: started_here).  `ask`: confirm first (a click on Restart; not after
        Save, which asked already)."""
        done = f"{after}; " if after else ""
        if s.key in self.restarting:
            self.say(f"{s.name} is restarting", 4000)
            return
        if not (s.service or self.started_here(s)):
            self.say(f"{done}restart {s.name} where you started it, to use the changes", 8000)
            return
        if ask and not self.confirm(f"Restart {s.name}?", f"Restart {s.name}?\n\nPrograms using it get an error "
                                    "for calls under way, then reconnect by themselves.", "Restart"):
            return
        mark, over = self._restarting(s)
        if s.service:
            name = s.service["name"]
            what = "restart" if s.origin == "local" else "start"
            failed = []

            def run():
                try:
                    getattr(service, what)(name)
                except BaseException:
                    failed.append(True)
                    raise

            self.act(f"{'Restarting' if what == 'restart' else 'Starting'} {service.PREFIX}{name}", run,
                     f"{done}{service.PREFIX}{name} {what}ed", after=lambda: over() if failed else None)
            return
        proc = next((p for p in self._spawned if p.pid == s.pid and p.running), None)
        if proc is not None:
            command, cwd = list(proc.process.args), proc.cwd
            proc.quiet = True  # (its end is not news)
        else:  # an earlier window started it: as its registry entry says
            command, cwd = s.entry["command"], s.entry["cwd"]
        name, asked = name or s.name, s.supports("stop")

        def stop_and_start():  # all on the worker: if the window is quit meanwhile, the server still starts
            if asked:
                self.backend.stop(s)  # it closes its instruments, then ends (a program that hosts it goes on)
            else:  # its Python holds an older insthub: SIGTERM (which on Windows ends it at once)
                proc.process.terminate()  # (an older insthub writes no mark: only this window can have started it)
            if proc is not None:  # this window's child: waited for, and ended if it goes on
                try:
                    proc.process.wait(ENDS_S)
                except subprocess.TimeoutExpired:
                    proc.process.terminate()
                    proc.process.wait(30)
            elif os.name == "posix":  # one an earlier window started: watched by its pid (Windows has no safe way)
                end = time.monotonic() + ENDS_S
                while registry._alive(s.pid) and time.monotonic() < end:
                    time.sleep(0.1)
                if registry._alive(s.pid):
                    os.kill(s.pid, signal.SIGTERM)
            return _spawn_server(command, name, cwd)

        def started(new):
            self._spawned.append(new)
            if s.name in self.autostart:  # listed: under the name it takes now (Save and restart may rename it)
                entry = self.autostart[s.name]
                self.listed_once_up[new.pid] = (s.name, entry["file"], entry["python"])
            mark["proc"] = new
            self.say(f"{done}{name} restarted", 5000)
            QtCore.QTimer.singleShot(STARTED_MS, self.refresh)

        def failed(exc):
            self.say(f"Cannot restart {name}: {ui.error_text(exc)}", 8000)
            over()

        self.say(f"Restarting {name}...", 0)
        self.submit(self.actions, stop_and_start, started, failed, finish=True)

    def _restarting(self, s: Server) -> tuple[dict, object]:
        """Note that a server restarts: one restart at a time, and the page on show comes back once a
        scan sees its new process (see render).  Returns (the mark, `over`: what forgets it, when the
        restart failed); it is forgotten by itself after 30 s, if the server did not come back."""
        key = s.key
        mark = {"key": key, "old": s.pid, "proc": None, "unit": (s.service or {}).get("name")}
        self.restarting[key] = mark

        def over():
            if self.restarting.get(key) is mark:  # (not a later restart's)
                del self.restarting[key]
                self.render()

        QtCore.QTimer.singleShot(30_000, over)
        return mark, over

    def update_plan(self, s: Server) -> list[str]:
        """What Update does for a server, as steps of service.plan: for a service, what that rule says
        (its unit written anew when it is stale; a restart when it runs and its unit or its code
        changed); for a server the window started (started_here) that runs older code, a restart; else
        nothing (a server started in a terminal is restarted there)."""
        if s.service:
            return service.plan(s.service, s.outdated)
        return ["restart"] if s.outdated and self.started_here(s) else []

    def update_servers(self, servers: list[Server]) -> None:
        """Update on a server's page or card, and Update all on the Servers page: after one question
        that lists what each server gets (what restarts, and what is old about a unit written anew), a
        service is brought up to date by service.update on a worker (which looks again and decides by
        the same rule), and a server the window started is restarted as Restart does."""
        plans = [(s, steps) for s in servers if (steps := self.update_plan(s)) and s.key not in self.restarting]
        if not plans:
            return
        title = f"Update {plans[0][0].name}?" if len(plans) == 1 else f"Update {len(plans)} servers?"

        def told(s: Server, steps: list[str]) -> str:
            stale = (s.service or {}).get("stale")
            return f"{s.name}: {service.plan_text(steps)}" + (f" (its unit: {stale})" if stale else "")

        text = "\n".join(told(s, steps) for s, steps in plans)
        if any("restart" in steps for _, steps in plans):
            text += "\n\nPrograms using a server that restarts get an error for calls under way, then reconnect by themselves."
        if not self.confirm(title, text, "Update"):
            return
        for s, _ in plans:
            if not s.service:
                self.restart_server(s)  # (asked above)
        names = [s.service["name"] for s, _ in plans if s.service]
        if not names:
            return
        overs = {s.service["name"]: self._restarting(s)[1] for s, steps in plans if s.service and "restart" in steps}
        records = []

        def run():
            records.extend(service.update(names))
            if any(r.error for r in records):
                raise BusError("\n\n".join(r.text() for r in records))
            return records

        def after():  # a restart that did not happen: its page need not wait for it
            restarted = {r.name for r in records if "restart" in r.done}
            for name, over in overs.items():
                if name not in restarted:
                    over()

        units = ", ".join(f"{service.PREFIX}{name}" for name in names)
        self.act(f"Updating {units}", run,
                 lambda done: "; ".join(f"{service.PREFIX}{r.name}: {r.outcome or 'up to date'}" for r in done),
                 after=after)

    def set_login(self, s: Server, on: bool) -> None:
        """Start a service at every login, or no longer."""
        name = s.service["name"]
        if name in self.login_pending:  # the last change is not done yet
            return
        self.login_pending[name] = on  # what the switch shows until systemd has done it (and a scan saw it)
        shown = getattr(self.server_page, "server", None)
        if shown is not None and (shown.service or {}).get("name") == name:
            self.server_page.login.setEnabled(False)  # now, not at the next refresh: no second click meanwhile

        def over():
            if self.login_pending.get(name) == on:
                self.login_pending.pop(name, None)

        failed = []

        def change():
            try:
                (service.enable if on else service.disable)(name)
            except BaseException:
                failed.append(True)
                raise

        def after():  # done: what the switch shows comes from the scans again (at once if it was refused)
            if failed:
                over()
                self.render()
            else:
                QtCore.QTimer.singleShot(2 * self._refresh_ms + 300, over)

        self.act(f"{'Enabling' if on else 'Disabling'} {service.PREFIX}{name} at login", change,
                 f"{service.PREFIX}{name} " + ("starts at every login" if on else "no longer starts at login"),
                 after=after)

    def set_with_window(self, name: str, on: bool, file: str | Path | None = None,
                        python: str | Path | None = None, instead_of: str | None = None) -> None:
        """Start a server whenever the window opens (autostart.toml lists it, with the `file` it runs and
        its `python`), or no longer.  `instead_of`: the name it was listed under, taken off the list (it
        took another: listed_once_up).  What its switch shows meanwhile is in autostart_pending."""
        if name in self.autostart_pending:  # the last change is not written yet
            return
        self.autostart_pending[name] = on
        self.render()  # (its switch: now, not at the next refresh, so that a second click waits)

        def written(listed):  # the list as written, shown at once (a scan begun before it read the file as it was)
            self.autostart, self._autostart_writes = listed, self._autostart_writes + 1
            return f"{name} starts whenever this window opens" if on else f"{name} no longer starts with this window"

        def change():
            if instead_of is not None:
                remove_autostart(instead_of)
            return add_autostart(name, file, python) if on else remove_autostart(name)

        self.act(f"{'Adding' if on else 'Removing'} {name} {'to' if on else 'from'} {autostart_file().name}",
                 change, written, after=lambda: (self.autostart_pending.pop(name, None), self.render()))

    def add_device_dialog(self) -> None:
        """Add a device to a server that runs from a .toml config (which one, if there are several)."""
        editable = [(s, f) for s in self._ordered() if (f := toml_config(s)) is not None]
        if not editable:
            QtWidgets.QMessageBox.information(
                self, "Add a device", "No server here runs from a .toml config file that this window can change "
                "(a .py server is changed in its code). New server... makes one.")
            return
        key = editable[0][0].key
        if len(editable) > 1:
            labels = [f"{s.name}   ({f})" for s, f in editable]
            choice, ok = QtWidgets.QInputDialog.getItem(self, "Add a device", "To which server?", labels, 0, False)
            if not ok:
                return
            key = editable[labels.index(choice)][0].key
        self.edit_config(key, add=True)

    def edit_config(self, key: str, select: str | None = None, add: bool = False) -> None:
        """Change a server's config file in the window (its comments are kept); `add`: with a new
        device in it already, to fill in."""
        s = self.servers.get(key)
        path = toml_config(s) if s is not None else None
        if path is None:
            self.say("Its server does not run from a .toml config file that this computer can open", 6000)
            return
        try:
            dialog = forms.ServerDialog(self, path, server=s, select=select, add=add)
        except (OSError, ValueError, TypeError, UnicodeDecodeError) as e:
            QtWidgets.QMessageBox.warning(self, "insthub", f"Cannot read {path}.\n\n{e}")
            return
        dialog.exec()

    def edit_file(self, path: str | Path, line: int | None = None, kind: str = "") -> file_window.FileEditor | None:
        """Open a file in a window of its own, to read and change all of it (file_window.FileEditor;
        `kind`, for what it offers and checks: "recipes", "server", "devices" or ""): the window
        that has it open already, if one has, comes to the front.  `line` (from 1): the cursor goes
        there.  None if it cannot be read as text (said, with a way to open it elsewhere)."""
        path = Path(path).expanduser()
        key = file_window.FileEditor.key_of(path)
        window = self.file_editors.get(key)
        if window is None:
            try:
                window = file_window.FileEditor(self, path, kind)
            except (OSError, ValueError, SyntaxError) as e:  # (UnicodeDecodeError is a ValueError)
                if self.confirm("insthub", f"Cannot open {path} here.\n\n{getattr(e, 'strerror', None) or e}",
                                "Open in your editor") and not pages.open_path(path):
                    self.say(f"Cannot open {path}")
                return None
            self.file_editors[key] = window
        _front(window)
        if line is not None:
            window.go_to(line)
        return window

    def started_here(self, s: Server) -> bool:
        """Whether the window started that server, so that it can start it again: this window (and it
        still runs), or an earlier one, as the server's registry entry says, with its command line."""
        entry = s.entry or {}
        return (s.pid is not None and any(p.pid == s.pid and p.running for p in self._spawned)) or \
            (entry.get("started_by") == "window" and bool(entry.get("command")))

    def start_simulator(self) -> None:
        self.start_server([sys.executable, "-m", "insthub", "sim"], "sim")

    def new_server_dialog(self) -> None:
        forms.ServerDialog(self).exec()

    def add_service_dialog(self) -> None:
        forms.ServiceDialog(self).exec()

    def remote_dialog(self) -> None:
        forms.RemoteDialog(self).exec()

    # -- the tray -------------------------------------------------------------
    def bring_up(self, select: tuple | None = None) -> None:
        """Show the window in front, optionally with a server or device shown."""
        _front(self)
        if select is not None and select[1] in self.servers:
            if select[0] == "server":
                self.open_server(select[1])
            else:
                self.open_device(select[1], select[2])

    def set_start_at_login(self, on: bool) -> None:
        """Start this window at login, in the tray, or no longer: the switch on Settings and the tray's
        item.  If that cannot be written (a folder of another user's), said, and both show what is so
        (the tray's at the next look)."""
        try:
            launcher.set_autostart(on)
        except OSError as e:
            self.say(f"Cannot change whether this window starts at login: {e}", 10000)
            self.settings_page.login.set_quietly(launcher.autostart())

    def _watch_health(self) -> None:
        """Keep the tray up to date, and say so when something that worked breaks."""
        now: dict[tuple, tuple] = {}  # key -> (status, headline, explanation, what to select)
        for s in self.servers.values():
            status, word, sentence = server_state(s)
            if s.origin == "service":
                now["service", s.name] = (status, f"{service.PREFIX}{s.name}: {word}", sentence, ("server", s.key))
                continue
            now["server", s.key] = (status, f"{s.name}: {word}", sentence, ("server", s.key))
            if s.service:
                now["service", s.service["name"]] = (GOOD, "", "", None)
            for name in s.probe["devices"] if s.probe else ():
                status, word, sentence = device_state(s.device(name), s.origin == "local")
                now["device", s.key, name] = (status, f"{name} on {s.name}: {word}", sentence, ("device", s.key, name))
        if self.tray is not None:
            for key, (status, headline, sentence, select) in now.items():
                if status == BAD and self._health.get(key) in (GOOD, BUSY):  # it worked until just now
                    self.tray.alert(headline, sentence, select)
            problems = [headline for status, headline, _, _ in now.values() if status == BAD]
            agents = [f"{name} on {', '.join(servers)}" for name, servers in self.agents().values()]
            self.tray.refresh(self._ordered(), problems, agents)
        self._health = {key: value[0] for key, value in now.items()}

    def showEvent(self, event) -> None:
        self._timer.setInterval(self._refresh_ms)
        self.refresh()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        self._timer.setInterval(max(self._refresh_ms, HIDDEN_REFRESH_MS))  # only the tray is looking
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        if self.tray is not None and not self._quitting:
            event.ignore()  # to the tray; the window keeps watching (and what was typed in it)
            self.hide()
            self.tray.hint_once()
            return
        if not self._quitting and not self._closed and not self.ask_unsaved("close the window"):
            event.ignore()  # (closing it ends the program; quit() has asked already)
            return
        self._shutdown()
        super().closeEvent(event)

    def quit(self) -> None:
        """Close the window for good (the servers keep running); first, if a code box has edits not
        saved, whether to save them."""
        if not self.ask_unsaved("quit"):
            return
        self._quitting = True
        handed = self.use_activation_token()  # (Quit in the tray menu: while the window is still shown)
        self._shutdown()
        self.close()
        app = QtWidgets.QApplication.instance()
        if app is not None and self.tray is not None:  # without a tray, closing the last window quits by itself
            if handed:  # the event loop sends it to the desktop the next time it waits: one more turn, then end
                QtCore.QTimer.singleShot(0, app.quit)
            elif not systray._hand_back_token(app.quit):  # (the window hidden in the tray: one of a pixel takes it)
                app.quit()

    def use_activation_token(self) -> bool:
        """Give back the activation token a click on the tray icon or in its menu came with
        (systray._activation_token), by activating the window with it while it is still shown, so that the
        desktop stops showing insthub as starting; call it just before the window hides or closes.
        True if there was one: it reaches the desktop the next time the event loop waits."""
        handle = self.windowHandle()
        if handle is None or not self.isVisible() or not systray._activation_token():
            return False
        handle.requestActivate()  # (Qt activates with the token it was handed, and forgets it)
        return True

    def _shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._timer.stop()
        self._keep_unsaved()  # (before the files' windows close: theirs too)
        if self.tray is not None:
            self.tray.hide()
        for dialog in self._logs.values():
            dialog.close()
        for window in list(self.file_editors.values()):  # (asked about already, if the window was quit)
            window.close_now()
        for job in self._runs:
            job.stop()  # (it returns at once, and the program waits to kill one that goes on; one already
            #              stopping is left to finish its finally blocks: a second stop does nothing)
        self.probes.shutdown()
        self.actions.shutdown()
        threading.Thread(target=self.backend.close, daemon=True).start()

    def _keep_unsaved(self) -> None:
        """The program ends with code typed and not saved, and nobody was asked (SIGTERM or Ctrl-C,
        as when the computer logs out or shuts down, which may end it hidden in the tray): each is
        kept in a copy of its file next to it (.lab.unsaved.py: the file as it would be saved), only
        yours to read, and the next start offers to open it (_offer_kept).  (Quit and closing the
        window ask first, and leave nothing to keep.)"""
        log = logging.getLogger("insthub")
        kept = []
        for owner in self._unsaved_owners():
            box = owner.code
            try:
                found = owner.unsaved_copy()
                if found is None:
                    continue
                path, text = Path(found[0]), found[1]
                copy = _copy_path(path)
                data = recipes.encode_text(copy, text)
                fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # (a new file, private)
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
            except (OSError, ValueError) as e:  # (then the log has it, as a last resort)
                log.warning("changes not saved could not be kept (%s): %s\n%s", e, box.accessibleName(),
                            box.text_for_save())
                continue
            log.warning("changes not saved (%s) are kept in %s", box.accessibleName() or path.name, copy)
            kept.append(str(copy))
        if kept:
            self.settings.setValue("unsaved-copies", "\n".join(dict.fromkeys([*self._copies_kept(), *kept])))
            self.settings.sync()

    def _copies_kept(self) -> list[str]:
        """The copies _keep_unsaved() made that the next start offers (the setting "unsaved-copies")."""
        return [p for p in str(self.settings.value("unsaved-copies", "") or "").split("\n") if p]

    def _offer_kept(self) -> None:
        """At the start: open the copies of what the program kept as it ended last time with changes
        not saved (_keep_unsaved), if you say so; asked once, the copies stay where they are."""
        listed = self._copies_kept()
        if self._closed or not listed:
            return
        self.settings.remove("unsaved-copies")
        copies = [Path(p) for p in listed if Path(p).is_file()]
        if copies and self.confirm(
                "Changes not saved", "insthub ended last time with changes that were not saved, without asking "
                "about them (the computer logged out or shut down, or insthub was stopped). They are kept in:\n\n"
                + "\n".join(f"• {p}" for p in copies) + "\n\nOpen them, to take what you need?", "Open them"):
            for path in copies:
                self.edit_file(path)


def _copy_path(path: Path) -> Path:
    """Where a copy of changes not saved to `path` goes: next to it, .lab.unsaved.py (.lab.unsaved-2.py
    if there is one already): hidden, never a file of recipes, and coloured as its file."""
    for n in range(1, 1000):
        copy = path.with_name(f".{path.stem}.unsaved{'' if n == 1 else f'-{n}'}{path.suffix}")
        if not copy.exists():
            return copy
    raise FileExistsError(f"too many copies of {path.name} kept already")


# ---------------------------------------------------------------- starting
def _screen(platform: str, display: str) -> str:
    """'' for this computer's own screen; for an X display on another computer (what
    `ssh -X` sets: localhost:10.0), that display, as part of a file name.  So a window
    shown elsewhere through ssh is not taken for this desktop's window, nor brings it up."""
    if platform != "xcb" or display.partition(":")[0] in ("", "unix"):
        return ""
    return "-" + "".join(c if c.isalnum() or c in ".-" else "_" for c in display)


def _single_instance(tray_only: bool):
    """Make sure only one window runs on a screen: if one does already, bring it
    up (unless started for the tray only) and return None; else return the
    listener that later starts will reach."""
    import importlib

    network = importlib.import_module(f"{BINDING}.QtNetwork")
    screen = _screen(QtGui.QGuiApplication.platformName(), os.environ.get("DISPLAY", ""))
    name = f"insthub-gui-{os.environ.get('USERNAME', 'user')}{screen}" if os.name == "nt" \
        else str(registry.runtime_dir() / f".gui{screen}.sock")  # a leading dot: never a server's socket name
    probe = network.QLocalSocket()
    probe.connectToServer(name)
    if probe.waitForConnected(500):
        if not tray_only:  # with the activation token this start came with, for the window to use (systray)
            probe.write(f"show {os.environ.get('XDG_ACTIVATION_TOKEN', '')}".rstrip().encode() + b"\n")
            probe.waitForBytesWritten(500)
        probe.disconnectFromServer()
        return None
    network.QLocalServer.removeServer(name)  # left behind by a window that crashed
    listener = network.QLocalServer()
    listener.listen(name)  # if this fails (e.g. the path is too long), run anyway, just without the check
    return listener


def _answer_knocks(listener, window: Manager) -> None:
    """Bring the window up when another `insthub gui` is started: it knocks on `listener` with "show",
    or "show TOKEN", the activation token the desktop started it with, for the window to use."""

    def knocked():
        while (sock := listener.nextPendingConnection()) is not None:
            def read(sock=sock):
                while sock.canReadLine():
                    token = bytes(sock.readLine()).decode(errors="replace").strip().partition(" ")[2]
                    if token:
                        systray._set_activation_token(token)
                    window.bring_up()

            sock.readyRead.connect(read)
            sock.disconnected.connect(sock.deleteLater)
            read()  # what arrived before the connection above was made

    listener.newConnection.connect(knocked)


def main(tray_only: bool = False) -> int:
    """Open the manager window and run until it is closed (or, with a tray, until Quit)."""
    app = application()
    app.setApplicationName("insthub")
    app.setDesktopFileName(launcher.APP_ID)  # how the desktop matches the window to its launcher icon
    app.setWindowIcon(QtGui.QIcon(str(launcher.ICON)))
    listener = _single_instance(tray_only)
    if listener is None:
        return 0  # already running: it has been brought up
    ui.desktop_dark()  # note the desktop's palette before the window replaces it
    app.setStyle("Fusion")  # draws the same on every desktop, and follows the stylesheet closely
    tray = QtWidgets.QSystemTrayIcon.isSystemTrayAvailable()
    app.setQuitOnLastWindowClosed(not tray)
    window = Manager(tray=tray, style_app=True)
    _answer_knocks(listener, window)
    if not (tray_only and tray):
        window.show()
    code = run(app)
    window.finish()
    return code
