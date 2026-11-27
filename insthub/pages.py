"""The pages of the manager window (`insthub gui`), and what each shows.  A page
is filled in from what the window knows (inventory.Server) and never waits for
a server: anything it asks for goes through the window's workers.

    Sidebar        the way to each page; how many servers and devices, what is broken
    DevicesPage    a tile per device, in a section per server, with a search
    DevicePage     a device: its connection, its properties (to read and change), streams,
                   periodic tasks, state, commands (to run, or save as a recipe) and the
                   recipes that use it; Pause and Resume; an Open button for each UI of
                   its extension.  Its Settings and Commands tabs are the controls a panel
                   can embed too (controls.py)
    ServersPage    a card per server; Update all, when a server can be updated
    ServerPage     a server: its process, addresses, service (and whether it starts at
                   login, and whether its unit is out of date), devices and clients
    RecipesPage    every recipe, a tile each in a section per file, with a search; one opened
                   in place, to read and run (each in a process of its own): a control per
                   parameter, its code (in colour, to change and save: editor.CodeEdit), what
                   it prints; your recipes folder; a new recipes file
    AgentsPage     giving AI agents the instruments (insthub mcp); which are connected
    SettingsPage   how the window looks and behaves; the files insthub uses; whether the
                   window itself runs older code
    FileEditor     a file in a window of its own, to read and change all of it: a recipes file,
                   a server's config, devices.toml (in colour, with completions; saved only over
                   the version it read, else it asks)
    LogDialog      a server's output, followed live

device_view(), server_view() and recipe_view() say what a tile shows; widgets.py draws it.
"""
from __future__ import annotations

import json
import keyword
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

from . import (
    __version__,
    cli,
    complete,
    controls,
    editor,
    extensions,
    launcher,
    recipes,
    registry,
    service,
    tomlfile,
)
from . import widgets as ui
from .client import meta_text
from .device import busy_with
from .errors import BusError
from .inventory import (
    ACTION_TIMEOUT,
    BAD,
    BUSY,
    GOOD,
    IDLE,
    PAUSED,
    STALE,
    Server,
    ago,
    clock,
    device_state,
    mcp_command,
    paused_by,
    route,
    routes,
    server_file,
    server_state,
)
from .qt import BINDING, QtCore, QtGui, QtWidgets, Signal

if TYPE_CHECKING:
    from .manager import Manager

Qt = QtCore.Qt
QAction = getattr(QtGui, "QAction", None) or QtWidgets.QAction  # QtWidgets in Qt 5
PAUSE_TIP = ("Close the instrument session and refuse every command, property and periodic task until Resume, "
             "e.g. while you use the instrument by hand or with the vendor's software")
RESUME_TIP = "End the pause: its commands run again, and it reconnects if it was connected before"
RELEASE_TIP = ("Close the instrument session for other software for a moment; the next command, or the next run "
               "of a periodic task, opens it again (Pause keeps it closed)")
SIM_TIP = "Simulated: it talks to a simulator, not to an instrument, so its data is not a measurement."
OUTDATED = "OUT OF DATE"  #: the mark of a server that runs older code than its folders hold (or whose unit is old)


def open_path(path: str | Path) -> bool:
    """Open a file or folder with the desktop's own program for it."""
    return QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path)))


def _badge(status: str, text: str) -> str:
    """Rich text: a dot in the colour of a status, then the text."""
    return f"<span style='color:{ui.STATUS[status]}'>&#9679;</span>&nbsp;{ui.esc(text)}"


def outdated_text(s: Server, restart: str = "A restart loads the new code.") -> str:
    """Why a server runs older code than its folders hold, in a sentence, then `restart`: what
    loads the new code ("" when it runs what they hold)."""
    return f"Out of date: {'; '.join(s.outdated)}. {restart}".rstrip() if s.outdated else ""


def stale_text(s: Server) -> str:
    """What is old about the unit of a server's service, in a sentence ("" when nothing is)."""
    stale = (s.service or {}).get("stale")
    return f"Its unit is out of date: {stale}." if stale else ""


# ---------------------------------------------------------------- what tiles show
_KINDS = (("scope", ("scope", "oscillo", "dso", "digitizer")), ("camera", ("cam", "ccd", "cmos", "imag")),
          ("spectrum", ("spectr", "analyz", "fft", "osa")),
          ("synth", ("synth", "generator", "siggen", "awg", "dds")),
          ("bolt", ("psu", "power", "supply", "smu", "volt", "current")))


def _device_icon(name: str, kind: str) -> str:
    """An icon for a device, guessed from its name and class."""
    text = f"{name} {kind}".lower()
    return next((icon for icon, words in _KINDS if any(w in text for w in words)), "chip")


def _label(key: str) -> str:
    text = key.replace("_", " ").strip()
    return text[:1].upper() + text[1:]


def _figures(state: dict) -> tuple:
    """Up to six (label, value) pairs from a device's state: its plain values."""
    figures = []
    for key, value in state.items():
        plain = isinstance(value, (bool, int, float, str)) or (
            isinstance(value, (list, tuple)) and len(value) <= 4 and all(isinstance(v, (int, float)) for v in value))
        if plain and not (isinstance(value, str) and len(value) > 40):
            figures.append((_label(key), ui.format_value(value)))
        if len(figures) == 6:
            break
    return tuple(figures)


def _count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def _rate(per_second: float | None) -> str:
    if not per_second:
        return "-" if per_second == 0 else ""
    return f"{per_second:.0f} /s" if per_second >= 10 else f"{per_second:.2g} /s"


def _caption(s: Server, name: str, d: dict, preview: ui.Preview | None) -> str:
    parts = [f"{stream} {_rate(rate)}" for stream in d["streams"] if stream != "state"
             if (rate := s.rates.get((name, stream)))]
    if not parts and preview is not None and preview.time:
        parts.append(f"{preview.stream} · {ago(preview.age())} ago")
    watchers = d["status"]["subscribers"]
    if watchers:
        parts.append(f"{watchers} watching")
    if not parts:
        parts.append(_count(len(d["commands"]), "command"))
    return " · ".join(parts[:3])


def device_view(s: Server, name: str, previews: bool = True, server_shown: bool = True) -> ui.TileView:
    """What a device's tile shows: its kind and where it is (its address; its server, unless
    `server_shown` is False, on the server's own page), a preview of its stream if there is one
    (and `previews`), else the figures of its state, else what it is; why, if it is broken."""
    d = s.device(name)
    status, word, sentence = device_state(d, s.origin == "local")
    kind = d["type"] if d else ""
    where = (kind, d.get("address") if d else None, s.name if server_shown else None)
    about = (d.get("description") or d.get("doc") or "") if d else ""
    view = ui.TileView(title=name, subtitle=" · ".join(x for x in where if x), icon=_device_icon(name, kind),
                       status=status, word=word, tip=f"{name}: {sentence}" + (f"\n{about}" if about else ""))
    if d is not None and d.get("simulated"):
        view.badge, view.tip = "SIM", f"{view.tip}\n{SIM_TIP}"
    if d is None:
        if s.error:
            view.message = f"Its server does not answer: {s.error}"
        elif s.probe is None:
            view.word, view.message = "checking", "Asking its server..."
        return view
    preview = s.previews.get(name) if previews else None
    paused = d["status"].get("paused")
    if paused and word == "paused":
        view.icon = "pause"
        view.message = (f"Paused since {clock(paused['since'])} by {paused_by(paused, s.origin == 'local')}. "
                        "Nothing runs on it until it is resumed.")
    elif status == BAD or word == "pausing":
        view.message = sentence
    elif preview is not None:
        view.preview, view.stale = preview, preview.age() > STALE
    else:
        view.figures = _figures(s.probe["states"].get(name) or {})
        if not view.figures:  # what this one is (its description), else what its kind is (its docstring)
            view.message = d.get("description") or d["doc"] or (
                f"{d['type']}: {_count(len(d['commands']), 'command')}, "
                f"{_count(len(d['properties']), 'property', 'properties')}.")
    view.caption = _caption(s, name, d, preview)
    return view


def server_view(s: Server) -> ui.TileView:
    """What a server's card shows."""
    status, word, sentence = server_state(s)
    where = {"local": "This computer", "service": "Background service", "remote": "Another computer"}[s.origin]
    via = routes(s) if s.origin == "local" else ""
    view = ui.TileView(title=s.name, subtitle=f"{where} · {via}" if via else where,
                       icon="globe" if s.origin == "remote" else "servers", status=status, word=word, tip=sentence)
    stale = (s.service or {}).get("stale")
    if s.outdated or stale:
        view.badge = OUTDATED
        view.tip = "\n".join(x for x in (sentence, outdated_text(s), stale_text(s)) if x)
    if s.probe:
        devices = list(s.probe["devices"].values())
        connected = sum(1 for d in devices if d["status"]["connected"])
        figures = [("Connected", f"{connected} of {len(devices)}")]
        paused = sum(1 for d in devices if d["status"].get("paused"))
        if paused:
            figures.append(("Paused", str(paused)))
        if s.probe["clients"] is not None:
            figures.append(("Programs", str(len(s.probe["clients"]))))
        figures.append(("Answers in", f"{s.probe['latency'] * 1e3:.2f} ms"))
        view.figures = tuple(figures)
    else:
        view.message = sentence
    parts = [f"pid {s.pid}"] if s.pid and s.origin == "local" else [s.address or ""]
    if s.origin == "local" and s.started:
        parts.append(f"up {ago(time.time() - s.started)}")
    if s.service:
        parts.append("service, starts at login" if s.service["enabled"] else "service, not at login")
    view.caption = " · ".join(p for p in parts if p)
    return view


# ---------------------------------------------------------------- building blocks of the pages
def _fit(table: QtWidgets.QTableWidget) -> None:
    """Make a table exactly as tall as its rows, for one inside a scrolling page."""
    height = table.horizontalHeader().sizeHint().height() + table.verticalHeader().length() + 4
    table.setFixedHeight(height)


class _Facts(QtWidgets.QFrame):
    """A card of facts, a name on the left of each; a fact without text hides its row."""

    def __init__(self, title: str | None = None):
        super().__init__()
        self.setProperty("card", True)
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(18, 14, 18, 14)
        box.setSpacing(10)
        if title:
            box.addWidget(ui.label(title, "h2"))
        self.form = QtWidgets.QFormLayout()
        self.form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.form.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.form.setHorizontalSpacing(24)
        self.form.setVerticalSpacing(8)
        box.addLayout(self.form)
        box.addStretch(1)

    def row(self, name: str) -> QtWidgets.QLabel:
        field = ui.label("", wrap=True, select=True)
        field.setTextFormat(Qt.TextFormat.RichText)
        self.form.addRow(ui.label(name, "label"), field)
        return field

    def show_row(self, field: QtWidgets.QLabel, text: str | None) -> None:
        visible = bool(text)
        if field.text() != (text or ""):
            field.setText(text or "")
        field.setVisible(visible)
        self.form.labelForField(field).setVisible(visible)

    def control_row(self, name: str, control: QtWidgets.QWidget, hint: str = "") -> QtWidgets.QWidget:
        """A row with a control (a switch) and a line of explanation beside it."""
        row = QtWidgets.QWidget()
        layout = QtWidgets.QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(control)
        row.hint = ui.label(hint, "small", wrap=True)
        layout.addWidget(row.hint, 1)
        self.form.addRow(ui.label(name, "label"), row)
        return row

    def show_widget(self, field: QtWidgets.QWidget, visible: bool) -> None:
        field.setVisible(visible)
        self.form.labelForField(field).setVisible(visible)


class _Header(QtWidgets.QWidget):
    """The top of a page: the way back, its title and status, a line below, buttons on the right:
    beside the title, or in a row of their own below it when there is no room for both (a narrow
    window, a long name), so that no button is squeezed until its text is cut off."""

    def __init__(self, title: str = "", back: str | None = None, on_back=None):
        super().__init__()
        self.back = ui.button(back, "back", kind="link", slot=on_back) if back else None
        self.title = ui.label(title, "h1")
        self.badge = ui.Tag("SIM")  #: shown for a simulated device
        self.badge.setToolTip(SIM_TIP)
        self.badge.hide()
        self.pill = ui.Pill()
        self.pill.hide()
        self.subtitle = ui.label("", "muted", wrap=True, select=True)
        self.subtitle.setTextFormat(Qt.TextFormat.RichText)
        self.actions = QtWidgets.QHBoxLayout()
        self.actions.setSpacing(8)
        self._top = top = QtWidgets.QHBoxLayout()
        top.setSpacing(12)
        top.addWidget(self.title)
        top.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignVCenter)
        top.addStretch(1)
        top.addLayout(self.actions)
        self._below = QtWidgets.QHBoxLayout()  # the row of the buttons when they do not fit beside the title
        self._below.addStretch(1)
        self.actions_below = False
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(4)
        if self.back is not None:
            box.addWidget(self.back, 0, Qt.AlignmentFlag.AlignLeft)
        box.addLayout(top)
        box.addLayout(self._below)
        box.addWidget(self.subtitle)

    def event(self, event) -> bool:
        if event.type() in (QtCore.QEvent.Type.Resize, QtCore.QEvent.Type.LayoutRequest):  # (a button came or
            self._fit_actions()                                                               # went, a new title)
        return super().event(event)

    def _fit_actions(self) -> None:
        """The buttons beside the title if there is room for both at their full size, else below it."""
        beside = [w for w in (self.title, self.badge, self.pill) if not w.isHidden()]
        need = sum(w.sizeHint().width() + self._top.spacing() for w in beside) + self.actions.sizeHint().width()
        below = need > self.width()
        if below != self.actions_below:
            self.actions_below = below
            (self._top if below else self._below).removeItem(self.actions)
            (self._below if below else self._top).addLayout(self.actions)


class _Page(QtWidgets.QWidget):
    """A page: its header, then a body that scrolls (or, with scroll=False, fills the rest)."""

    def __init__(self, title: str = "", back: str | None = None, on_back=None, scroll: bool = True):
        super().__init__()
        self.setObjectName("page")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.header = _Header(title, back, on_back)
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.top = top = QtWidgets.QVBoxLayout()  # (its margins: see RecipesPage)
        top.setContentsMargins(28, 22, 28, 14)
        top.addWidget(self.header)
        outer.addLayout(top)
        if scroll:
            self.scroll, self.body = ui.scroll_page()
            outer.addWidget(self.scroll, 1)
        else:
            self.body = QtWidgets.QVBoxLayout()
            self.body.setContentsMargins(28, 4, 28, 22)
            self.body.setSpacing(14)
            outer.addLayout(self.body, 1)


def _sync_tiles(window: Manager, grid: ui.GridFlow, tiles: dict, s: Server, names: list[str], after=()) -> None:
    """Keep one tile per device in `tiles` (name -> Tile), in the order of `names` (then `after`)."""
    for name in [n for n in tiles if n not in names]:
        tile = tiles.pop(name)
        grid.removeWidget(tile)
        tile.deleteLater()
    for name in names:
        if name not in tiles:
            tile = tiles[name] = ui.Tile(parent=grid.parentWidget())
            tile.clicked.connect(lambda key=s.key, name=name: window.open_device(key, name))
            tile.menu_requested.connect(lambda pos, key=s.key, name=name: window.device_menu(key, name, pos))
    grid.set_order([*(tiles[n] for n in names), *after])


def _where(s: Server) -> str:
    if s.origin == "remote":
        return f"another computer · {s.address}"
    if s.origin == "service":
        return f"background service {service.PREFIX}{s.name}"
    return " · ".join(x for x in ("this computer", routes(s), "service" if s.service else "") if x)


# ---------------------------------------------------------------- Devices and Servers
class _Section(QtWidgets.QWidget):
    """A server's part of the Devices page: a heading, then a tile per device."""

    def __init__(self, window: Manager, key: str):
        super().__init__()
        self.window, self.key = window, key
        self.name = ui.button("", kind="section", tip="Show this server", slot=lambda: window.open_server(key))
        self.pill = ui.Pill()
        self.outdated = ui.Tag(OUTDATED)  #: shown while the server runs older code than its folders hold
        self.outdated.hide()
        self.detail = ui.label("", "muted")
        self.start = ui.button("Start", "start", tip="Start the service",
                               slot=lambda: window.service_action(window.servers[key], "start"))
        head = QtWidgets.QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(self.name)
        head.addWidget(self.pill)
        head.addWidget(self.outdated)
        head.addWidget(self.detail, 1)
        head.addWidget(self.start)
        self.grid_host = QtWidgets.QWidget()
        self.grid = ui.GridFlow(self.grid_host)
        self.note = ui.label("", "muted", wrap=True)
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 6)
        box.setSpacing(10)
        box.addLayout(head)
        box.addWidget(self.grid_host)
        box.addWidget(self.note)
        self.tiles: dict[str, ui.Tile] = {}

    def sync(self, s: Server, query: str, previews: bool) -> bool:
        """Show the server as it is now; returns whether anything in it matches `query`."""
        status, word, sentence = server_state(s)
        self.name.setText(s.name)
        self.pill.set(status, word)
        self.outdated.setVisible(bool(s.outdated))
        self.outdated.setToolTip(outdated_text(s))
        self.detail.setText(_where(s))
        names = s.device_names()
        _sync_tiles(self.window, self.grid, self.tiles, s, names)
        shown = 0
        for name in names:
            tile = self.tiles[name]
            tile.set_view(device_view(s, name, previews))
            d = s.device(name)
            found = f"{name} {d['type']} {d.get('address') or ''} {d.get('description') or ''}" if d else name
            match = not query or query in f"{found} {s.name}".lower()
            tile.setVisible(match)
            shown += match
        self.grid_host.setVisible(shown > 0)
        if s.origin == "service" or (s.error and not names):
            note = sentence
        elif not names:
            note = "Asking it which devices it has..." if s.probe is None else "It has no devices."
        else:
            note = ""
        self.note.setText(note)
        self.note.setVisible(bool(note) and not query)
        self.start.setVisible(s.origin == "service" and s.service["state"] in ("inactive", "failed"))
        return shown > 0 or not query


class _Welcome(QtWidgets.QFrame):
    """The Devices page while no server runs: what to do."""

    def __init__(self, window: Manager):
        super().__init__()
        self.setProperty("card", True)
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(28, 26, 28, 26)
        box.setSpacing(10)
        box.addWidget(ui.label("No instrument server is running", "h2"))
        box.addWidget(ui.label(
            "A server is a small program that holds the connections to its instruments; each instrument on it "
            "is a device. Once one runs, its devices appear here as tiles.", "muted", wrap=True))
        buttons = QtWidgets.QHBoxLayout()
        buttons.setSpacing(8)
        self.sim = ui.button("Try simulated instruments", "live", kind="primary",
                             tip="Start insthub sim: a scope, a generator, a camera and a spectrum analyzer",
                             slot=window.start_simulator)
        self.new = ui.button("New server...", "plus", tip="Write the config of a server for your instruments",
                             slot=window.new_server_dialog)
        buttons.addWidget(self.sim)
        buttons.addWidget(self.new)
        buttons.addStretch(1)
        box.addSpacing(4)
        box.addLayout(buttons)
        box.addSpacing(4)
        box.addWidget(ui.label("Or in a terminal:  insthub serve lab.toml   or   python my_server.py", "small",
                               select=True))


class DevicesPage(_Page):
    """Every device, a tile each, in a section per server."""

    def __init__(self, window: Manager):
        super().__init__("Devices")
        self.window = window
        self.search = QtWidgets.QLineEdit()
        self.search.setPlaceholderText("Search devices")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(ui.icon("search", "muted"), QtWidgets.QLineEdit.ActionPosition.LeadingPosition)
        self.search.setMinimumWidth(240)
        self.search.textChanged.connect(lambda *_: window.render())
        self.header.actions.addWidget(self.search)
        self.header.actions.addWidget(window.add_button())
        self.sections: dict[str, _Section] = {}
        self.welcome = _Welcome(window)
        self.welcome.hide()
        self.nothing = ui.label("", "muted")
        self.nothing.hide()
        self.body.addWidget(self.welcome)
        self.body.addWidget(self.nothing)
        self.body.addStretch(1)

    @property
    def tiles(self) -> dict:
        return {(key, name): tile for key, section in self.sections.items() for name, tile in section.tiles.items()}

    def sync(self, servers: list[Server], scanned: bool, previews: bool) -> None:
        query = self.search.text().strip().lower()
        keys = {s.key for s in servers}
        for key in [k for k in self.sections if k not in keys]:
            section = self.sections.pop(key)
            self.body.removeWidget(section)
            section.deleteLater()
        shown = 0
        for index, s in enumerate(servers):
            section = self.sections.get(s.key)
            if section is None:
                section = self.sections[s.key] = _Section(self.window, s.key)
                self.body.insertWidget(index, section)
            elif self.body.indexOf(section) != index:
                self.body.removeWidget(section)
                self.body.insertWidget(index, section)
            visible = section.sync(s, query, previews)
            section.setVisible(visible)
            shown += visible
        self.welcome.setVisible(scanned and not servers)
        self.nothing.setText(f"No device matches “{ui.esc(query)}”." if query else "")
        self.nothing.setVisible(bool(query) and not shown)
        total = sum(len(s.device_names()) for s in servers)
        broken = sum(1 for s in servers if s.probe for d in s.probe["devices"].values() if device_state(d)[0] == BAD)
        running = sum(1 for s in servers if s.origin != "service")
        text = f"{_count(total, 'device')} on {_count(running, 'server')}" if scanned else "Looking for servers..."
        paused = sum(1 for s in servers if s.probe for d in s.probe["devices"].values() if d["status"].get("paused"))
        if paused:
            text += f" · {paused} paused"
        if total and any(s.probe for s in servers):
            text += f" · <span style='color:{ui.STATUS[BAD]}'>{broken} not connected</span>" if broken \
                else " · all connected"
        self.header.subtitle.setText(text)


class ServersPage(_Page):
    """Every server: a card each."""

    def __init__(self, window: Manager):
        super().__init__("Servers")
        self.window = window
        self.update_all = ui.button("Update all", "up", tip="Load new code where a server runs older code, and "
                                    "write service units of an older insthub anew (it asks first, and says what "
                                    "restarts)", slot=lambda: window.update_servers(window._ordered()))
        self.header.actions.addWidget(self.update_all)
        self.header.actions.addWidget(window.add_button())
        self.grid_host = QtWidgets.QWidget()
        self.grid = ui.GridFlow(self.grid_host, min_width=300)
        self.note = ui.label("", "muted", wrap=True)
        self.body.addWidget(self.grid_host)
        self.body.addWidget(self.note)
        self.body.addStretch(1)
        self.tiles: dict[str, ui.Tile] = {}

    def sync(self, servers: list[Server], scanned: bool) -> None:
        keys = [s.key for s in servers]
        for key in [k for k in self.tiles if k not in keys]:
            tile = self.tiles.pop(key)
            self.grid.removeWidget(tile)
            tile.deleteLater()
        for s in servers:
            tile = self.tiles.get(s.key)
            if tile is None:
                tile = self.tiles[s.key] = ui.Tile(parent=self.grid_host)
                tile.clicked.connect(lambda key=s.key: self.window.open_server(key))
                tile.menu_requested.connect(lambda pos, key=s.key: self.window.server_menu(key, pos))
            tile.set_view(server_view(s))
        self.grid.set_order([self.tiles[k] for k in keys])
        self.update_all.setVisible(any(self.window.update_plan(s) for s in servers))
        self.note.setText("" if servers or not scanned else
                          "No server is running, none is installed as a service, and devices.toml lists none. "
                          "Add sets one up.")
        self.note.setVisible(not servers)
        running = sum(1 for s in servers if s.origin == "local")
        services = sum(1 for s in servers if s.service)
        remote = sum(1 for s in servers if s.origin == "remote")
        parts = [f"{running} running here"]
        if services:
            parts.append(f"{services} background service{'s' * (services != 1)}")
        if remote:
            parts.append(f"{remote} on other computers")
        problem = self.window._remote_error
        self.header.subtitle.setText(" · ".join(parts) + (f" · {ui.esc(problem)}" if problem else ""))


class ServerPage(_Page):
    def __init__(self, window: Manager):
        super().__init__("", back="Servers", on_back=lambda: window.show_page("servers"))
        self.window, self.server = window, None
        self.start = ui.button("Start", "start", kind="primary", tip="Start the service",
                               slot=lambda: window.service_action(self.server, "start"))
        self.restart = ui.button("Restart", "refresh", tip="Stop and start again, e.g. after changing its code or "
                                 "config", slot=self._restart)
        self.update_button = ui.button("Update", "up", slot=lambda: window.update_servers([self.server]))
        self.stop = ui.button("Stop", "stop", tip="Stop the server; its devices close their instruments",
                              slot=self._stop)
        self.logs = ui.button("Logs", "logs", tip="What the server printed", slot=lambda: window.show_logs(self.server))
        self.more = ui.button("", "more", kind="ghost", tip="More")
        self.more.setFixedWidth(38)
        menu = QtWidgets.QMenu(self.more)
        self.add_device = menu.addAction(ui.icon("plus"), "Add a device...")
        self.add_device.setToolTip("Another instrument in this server: written into its config, then it restarts")
        self.add_device.triggered.connect(lambda *_: window.edit_config(self.server.key, add=True))
        self.edit_file = menu.addAction(ui.icon("edit"), "Edit its config...")
        self.edit_file.setToolTip("Change its devices and their settings here; the file's comments are kept")
        self.edit_file.triggered.connect(lambda *_: window.edit_config(self.server.key))
        self.open_file = menu.addAction(ui.icon("file"), "Open its config file")
        self.open_file.setToolTip("All of it, as text, in a window of its own: in colour, with what it may hold "
                                  "offered as you type")
        self.open_file.triggered.connect(lambda *_: window.edit_file(server_file(self.server), kind="server"))
        self.open_outside = menu.addAction(ui.icon("edit"), "Open in your editor")
        self.open_outside.setToolTip("Its config file, in your text editor")
        self.open_outside.triggered.connect(lambda *_: open_path(server_file(self.server)))
        self.remove = menu.addAction(ui.icon("trash"), "Remove the service...")
        self.remove.setToolTip("Stop it and no longer start it at login")
        self.remove.triggered.connect(lambda *_: window.service_action(self.server, "remove"))
        self.forget = menu.addAction(ui.icon("trash"), "Remove from devices.toml...")
        self.forget.triggered.connect(lambda *_: window.forget_remote(self.server))
        self.more.setMenu(menu)
        for button in (self.start, self.restart, self.update_button, self.stop, self.logs, self.more):
            self.header.actions.addWidget(button)

        self.facts = _Facts()
        self.state = self.facts.row("State")
        self.code = self.facts.row("Code")  #: shown while it runs older code than its folders hold
        self.code.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                          | Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.code.linkActivated.connect(lambda link: window.update_servers([self.server]) if link == "update"
                                        else self._restart())
        self.process = self.facts.row("Process")
        self.reach = self.facts.row("Reached at")
        self.latency = self.facts.row("Answers in")
        self.service = self.facts.row("Service")
        self.unit = self.facts.row("Unit")  #: shown while its service's unit is out of date, or was not checked
        self.unit.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                          | Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.unit.linkActivated.connect(lambda *_: window.update_servers([self.server]))
        self.login = ui.Switch()
        self.login.toggled.connect(lambda on: window.set_login(self.server, bool(on)))
        self.login_row = self.facts.control_row("Starts at login", self.login)
        self.command = self.facts.row("Command")
        self.file = self.facts.row("Config")
        self.file.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                          | Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.file.linkActivated.connect(lambda *_: window.edit_config(self.server.key))
        self.devices = self.facts.row("Devices")
        self.body.addWidget(self.facts)
        self.devices_title = ui.label("Devices", "h2")
        self.grid_host = QtWidgets.QWidget()
        self.grid = ui.GridFlow(self.grid_host)
        self.tiles: dict[str, ui.Tile] = {}
        self.add_tile = ui.AddTile("Add a device", parent=self.grid_host)  # (last in the grid: see show_server)
        self.add_tile.clicked.connect(lambda: window.edit_config(self.server.key, add=True))
        self.clients_title = ui.label("Connected programs", "h2")
        self.clients = ui.table("Program", "Process", "Connected since", "Watching")
        self.clients_box = ui.boxed(self.clients)
        self.no_clients = ui.label("No other program is connected to it.", "muted")
        for widget in (self.devices_title, self.grid_host, self.clients_title, self.clients_box, self.no_clients):
            self.body.addWidget(widget)
        self.body.addStretch(1)

    def _stop(self) -> None:
        if self.server.service:
            self.window.service_action(self.server, "stop")
        else:
            self.window.stop_server(self.server)

    def _restart(self) -> None:
        self.window.restart_server(self.server, ask=True)  # (a service too: one restart at a time)

    def _restartable(self, s: Server) -> bool:
        """Whether saving its config can restart it (a service, or a server this window started)."""
        return bool(s.service) or (s.origin == "local" and self.window.started_here(s.pid))

    def show_server(self, s: Server) -> None:
        self.server = s
        status, word, sentence = server_state(s)
        h = self.header
        h.title.setText(s.name)
        h.pill.set(status, word)
        h.pill.show()
        h.subtitle.setText({"local": "Server on this computer", "service": "Background service, not running",
                            "remote": "Server on another computer, listed in devices.toml"}[s.origin])
        f = self.facts
        f.show_row(self.state, ui.esc(sentence))
        info = s.probe["info"] if s.probe else {}
        if s.origin == "local" and s.pid:
            started = f" · started {clock(s.started)}, {ago(time.time() - s.started)} ago" if s.started else ""
            f.show_row(self.process, f"pid {s.pid}{started}")
        elif info.get("pid"):
            f.show_row(self.process, f"pid {info['pid']} on that computer")
        else:
            f.show_row(self.process, None)
        f.show_row(self.reach, "<br>".join(
            f"<code>{ui.esc(a)}</code> &nbsp;{ui.muted(route(a, s.origin))}" for a in s.addresses))
        f.show_row(self.latency, f"{s.probe['latency'] * 1e3:.2f} ms" if s.probe else None)
        u = s.service
        if u:
            detail = f" ({u['sub']})" if u.get("sub") not in (None, "", "running", "dead", u["state"]) else ""
            told = service.restarts_text(u)
            f.show_row(self.service, f"{service.PREFIX}{ui.esc(u['name'])} · {ui.esc(u['state'])}{detail}"
                       + (f" · {told}" if told else ""))
            f.show_row(self.command, f"<code>{ui.esc(u['command'])}</code>")
            pending = self.window.login_pending.get(u["name"])
            on = bool(u["enabled"]) if pending is None else pending
            self.login.set_quietly(on)
            self.login.setEnabled(pending is None)
            self.login_row.hint.setTextFormat(Qt.TextFormat.RichText)
            self.login_row.hint.setText(
                "On: it is started when you log in." if on else
                f"Off: it runs only when you start it (Start, above, or "
                f"<code>insthub service start {ui.esc(u['name'])}</code>).")
        elif s.origin == "local":
            f.show_row(self.service, ui.muted(
                "none: started from this window, so it runs until it is stopped (or, with lingering off, you "
                "log out)" if self.window.started_here(s.pid) else
                "none: started by hand, so it stops when its terminal closes"))
            f.show_row(self.command, None)
        else:
            f.show_row(self.service, None)
            f.show_row(self.command, None)
        f.show_widget(self.login_row, bool(u))
        config = server_file(s)
        editable = config is not None and config.suffix == ".toml"
        f.show_row(self.file, (f"<code>{ui.esc(config)}</code>" + (" &nbsp;<a href='edit'>Edit...</a>" if editable else ""))
                   if config else None)
        if s.probe:
            devices = s.probe["devices"].values()
            connected = sum(1 for d in devices if d["status"]["connected"])
            paused = sum(1 for d in devices if d["status"].get("paused"))
            f.show_row(self.devices, f"{len(devices)} · {connected} connected" + (f" · {paused} paused" if paused else ""))
        elif s.declared:
            f.show_row(self.devices, ", ".join(ui.esc(n) for n in s.declared))
        else:  # a service that does not run: what its config holds
            devices = {}
            if editable:
                try:
                    devices = tomllib.loads(tomlfile.read(config)).get("devices", {})
                except (OSError, ValueError, UnicodeDecodeError):
                    pass
            names = list(devices) if isinstance(devices, dict) else []  # (`devices = 3`: the service says why)
            f.show_row(self.devices, (", ".join(ui.esc(n) for n in names) + " " + ui.muted("(from its config)"))
                       if names else None)

        running = s.origin == "local"
        mine = s.pid == os.getpid()
        restartable = running and self._restartable(s)
        self.start.setVisible(bool(u) and not running)
        self.stop.setVisible((bool(u) and running) or (running and not u and bool(s.pid) and not mine))
        self.restart.setVisible(restartable)
        steps = self.window.update_plan(s)
        self.update_button.setVisible(bool(steps))
        self.update_button.setToolTip(f"{service.plan_text(steps).capitalize()} (it asks first)" if steps else "")
        if stale_text(s):
            f.show_row(self.unit, _badge(BUSY, stale_text(s)) + " <a href='update'>Update</a> writes it anew, with the "
                       "same file and Python" + (", and restarts it." if "restart" in steps else
                                                 "; it does not run, so it is not started."))
        else:  # (not judged: Update leaves it as it is)
            unchecked = (u or {}).get("unchecked")
            f.show_row(self.unit, ui.muted(ui.esc(f"Not checked: {unchecked}, so Update leaves it as it is."))
                       if unchecked else None)
        if not s.outdated:
            f.show_row(self.code, None)
        elif "rewrite" in steps:  # (one Update does both, with one restart)
            f.show_row(self.code, _badge(BUSY, outdated_text(s, "")) + " <a href='update'>Update</a> loads the new "
                       "code and writes its unit anew.")
        elif restartable:  # (the link restarts it, as Restart above does)
            f.show_row(self.code, _badge(BUSY, outdated_text(s, "")) + " <a href='restart'>Restart</a> loads the new code.")
        else:
            f.show_row(self.code, _badge(BUSY, outdated_text(s, "Restart it where you started it to load the new code.")))
        self.logs.setVisible(self.window.log_source(s) is not None)
        self.open_file.setVisible(config is not None)
        self.open_outside.setVisible(config is not None)
        if config is not None:
            self.open_file.setText(f"Open {config.name} as text")
        self.edit_file.setVisible(editable)
        self.add_device.setVisible(editable)
        if editable:
            self.edit_file.setText(f"Edit {config.name}...")
            self.add_tile.set_detail(f"to {config.name}, then {'restart it' if self._restartable(s) else 'save'}")
            self.add_tile.setToolTip(f"Another instrument in this server: written into {config}"
                                     + ("; the server is then restarted to use it" if self._restartable(s) else
                                        "; restart the server where you started it to use it"))
        self.remove.setVisible(bool(u))
        self.forget.setVisible(s.origin == "remote" and bool(s.declared))  # (not one only [servers] names)
        self.more.setVisible(config is not None or bool(u) or s.origin == "remote")

        names = s.device_names()
        _sync_tiles(self.window, self.grid, self.tiles, s, names, after=[self.add_tile])
        for name in names:
            self.tiles[name].set_view(device_view(s, name, self.window.previews_on, server_shown=False))
            self.tiles[name].show()
        self.add_tile.setVisible(editable)
        self.devices_title.setVisible(bool(names) or editable)
        self.grid_host.setVisible(bool(names) or editable)
        clients = (s.probe["clients"] if s.probe else None) or []
        ui.fill(self.clients, [[c["program"], f"pid {c['pid']}" if c.get("pid") else (c.get("peer") or ""),
                                clock(c["since"]) if c.get("since") else "",
                                ", ".join(c.get("subscriptions", ())) or "-"] for c in clients])
        _fit(self.clients)
        self.clients_title.setText(f"Connected programs ({len(clients)})")
        reported = s.probe is not None and s.probe["clients"] is not None
        self.clients_title.setVisible(reported)
        self.clients_box.setVisible(reported and bool(clients))
        self.no_clients.setVisible(reported and not clients)


# ---------------------------------------------------------------- a device
class _InWindow:
    """How the device page's settings and commands (controls.py) reach the device it shows: through
    the window's workers, so that it never waits for a server and nothing arrives after it closed
    (reading a property gives up after 10 s), and with the window's own dialog to confirm."""

    def __init__(self, page: DevicePage):
        super().__init__()
        self.page = page

    def call(self, method: str, args: tuple, kwargs: dict, done, failed) -> None:
        s, device, window = self.page.server, self.page.name, self.page.window
        if s is None or not s.address:
            return
        address, timeout = s.address, 10.0 if method == "$get" else ACTION_TIMEOUT
        window.submit(window.actions, lambda: window.backend.call(address, device, method, *args, kwargs=kwargs,
                                                                  timeout=timeout), done, failed)

    def confirm(self, title: str, text: str, action: str) -> bool:
        return self.page.window.confirm(title, text, action)


class _Settings(_InWindow, controls.Settings):
    """The device page's Settings tab."""


class _Commands(_InWindow, controls.Commands):
    """The device page's Commands tab, with Save as recipe (a panel's Commands has none)."""

    def __init__(self, page: DevicePage):
        super().__init__(page)
        self.save_button = ui.button("Save as recipe...", "file", slot=self.save_recipe,
                                     tip="Keep this command, with these arguments, as a recipe: a Python "
                                         "function in your recipes folder, which runs with one click from the "
                                         "Recipes tab, or with  insthub run NAME")
        self.line.addWidget(self.save_button)
        self._chosen()

    def _chosen(self) -> None:
        super()._chosen()
        if (button := getattr(self, "save_button", None)) is not None:  # (not yet while controls.Commands is made)
            name = self.current()
            button.setEnabled(name is not None and not name.startswith("$"))

    def save_recipe(self) -> None:
        """Save the chosen command, with the arguments typed, as a recipe: a function in your recipes
        folder's file for this device (recipes.save), replacing one of that name once you agree.  A
        name that another of your files has for a recipe is asked about first: `insthub run NAME`
        would then have to say which."""
        name, device = self.current(), self.page.name
        if name is None or device is None:
            return
        try:
            positional, keyword = cli.parse_params(cli.split_arguments(self.args.text()))
        except ValueError as e:
            self.result.setPlainText(f"Cannot read the arguments: {e}")
            return
        window = self.page.window
        path = recipes.save_path(device)
        call = f"{device}.{name} {self.args.text().strip()}".rstrip()
        recipe = name if name.isidentifier() and not name.startswith("_") else ""
        while True:
            recipe, ok = QtWidgets.QInputDialog.getText(
                window, "Save as recipe", f"Save  {call}  as a recipe: a Python function in\n{path}\n\n"
                "Run it later from the Recipes tab, or with  insthub run NAME.  Its name:", text=recipe)
            recipe = recipe.strip()
            if not ok or not recipe:
                return
            mine = recipes.read_file(path)[0] if path.is_file() else []
            old = next((r for r in reversed(mine) if r.name == recipe), None)  # (the one save() replaces: the last)
            others = [r for file in recipes.your_files() if file != path
                      for r in recipes.read_file(file)[0] if r.name == recipe]
            if old is not None or not others or window.confirm(  # (with `old`, there are two of that name already)
                    f"Another recipe called {recipe}?",
                    f"Another of your recipes is called {recipe} "
                    f"({', '.join(f'{r.file.name}, line {r.line}' for r in others)}). With this one too, "
                    f"insthub run {recipe} and agents must say which one, as {others[0].full_name} or "
                    f"{path.stem}.{recipe}.\n\nSave it as {recipe} all the same? Cancel to choose another name.",
                    f"Save as {recipe}"):
                break
        if old is not None and not window.confirm(
                f"Replace {recipe}?", f"{path.name} has a recipe named {recipe} already (line {old.line}: "
                f"{old.title}).\n\nReplace it with this one? The rest of the file stays as it is.", "Replace"):
            return
        try:
            saved = recipes.save(recipe, device, name, positional, keyword)
        except (ValueError, OSError) as e:
            QtWidgets.QMessageBox.warning(window, "Save as recipe", f"Cannot save the recipe.\n\n{e}")
            return
        window.recipes_changed()
        window.say(f"Saved the recipe {recipe} in {saved}", 6000)


# ---------------------------------------------------------------- recipes
CODE_LINES = 14  #: lines of a recipe's code shown at most on a device's page, before it scrolls
CODE_LINES_LEAST = 12  #: lines of a recipe's code shown at least (the page scrolls if it has not the room)
_AT_LINE = re.compile(r"(.+\.py):(\d+): .*\(so none of its recipes can be used\)$")  #: recipes._parse's words
RESULT_SHOWN = 200_000  #: characters of what a recipe returned shown at most, as many as of what it printed
SIDE_BY_SIDE = 760  #: the width from which a recipe's code and output are side by side, else one above the other


def _result_text(result) -> str:
    """What a recipe returned, as the output box shows it: "Result: 5", or "Result:" and its JSON
    lines; the first RESULT_SHOWN characters of a long one, and how much is left out.  (It can take
    a while: on a worker.)"""
    if result is None:
        return "(no result)"
    shown = cli._show(result)
    if len(shown) > RESULT_SHOWN:
        cut = shown.rfind("\n", 0, RESULT_SHOWN) + 1 or RESULT_SHOWN  # (at the end of a line, if it has lines)
        shown = f"{shown[:cut].rstrip()}\n... and {len(shown) - cut:,} more characters, not shown"
    return f"Result:\n{shown}" if "\n" in shown else f"Result: {shown}"


def _cut(old: str, new: str, tries: int = 64) -> int | None:
    """How many characters to cut from the start of `old` for `new` to go on from what is left: 0
    if `new` starts with `old`; None if it does not go on from it.  (A Run keeps only the last
    characters a recipe printed, and drops whole lines from the start.)"""
    if new.startswith(old):
        return 0
    end = new.find("\n") + 1
    if not end:
        return None
    first = new[:end]  # its first line: a whole line of `old`
    at = old.find(first, 1)
    for _ in range(tries):  # (a line printed many times is found at many places)
        if at < 0:
            return None
        if old[at - 1] == "\n" and new.startswith(old[at:]):
            return at
        at = old.find(first, at + 1)
    return None


def _units(text: str) -> int:
    """The length of `text` as Qt counts it (UTF-16: a character beyond U+FFFF is two)."""
    return len(text) if text.isascii() else len(text.encode("utf-16-le")) // 2


def _uses(r: recipes.Recipe) -> str:
    """What a recipe uses of each of its devices, briefly, as rich text:
    "Uses <b>synth</b>: frequency = ..., rf() · <b>sa</b>: center"."""
    parts = []
    for device in r.devices:
        used = dict.fromkeys(u.text()[len(device) + 1:] for u in r.uses if u.device == device)  # (sa.ch1: a dot)
        parts.append(f"<b>{ui.esc(device)}</b>" + (f": {ui.esc(', '.join(used))}" if used else ""))
    if r.named_later:
        parts.append("a device named only when it runs, which is not checked first")
    if not parts:
        return 'Uses no device that insthub can see (it looks for <code>insthub.device("NAME")</code> in the code)'
    return "Uses " + " · ".join(parts)


def _code_box(placeholder: str = "", wrap: bool = False, language: str | None = None,
              gutter: bool = True) -> QtWidgets.QPlainTextEdit:
    """A read-only box of monospace text: code in `language` ("python", "toml"; editor.CodeEdit: in
    colour, with line numbers unless not `gutter`, editable once setReadOnly(False)), or else what a
    program printed."""
    if language is not None:
        box = editor.CodeEdit(language, read_only=True, gutter=gutter)  # (it has the font, the corner...)
        box.setPlaceholderText(placeholder)
        box.setMinimumHeight(72)
        return box
    box = QtWidgets.QPlainTextEdit()
    box.setProperty("role", "code")
    box.setReadOnly(True)
    box.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
    if not wrap:
        box.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
    box.setCornerWidget(QtWidgets.QWidget())  # (where the two scroll bars meet: the box's own background)
    box.setUndoRedoEnabled(False)  # (nothing to undo; and no copy kept of what is cut from it)
    box.setPlaceholderText(placeholder)
    box.setMinimumHeight(72)
    return box


def _lines_high(box: QtWidgets.QPlainTextEdit, lines: int) -> int:
    """The height of a box that shows that many lines."""
    return box.fontMetrics().lineSpacing() * lines + 22


def _key(r) -> tuple | None:
    """What a recipe is known by while it is shown: its file and name."""
    return (str(r.file), r.name) if r is not None else None


def recipe_state(window: Manager, r: recipes.Recipe) -> tuple[str, str, str]:
    """(status, word, caption) of a recipe: that it cannot be used; that it runs now (started from
    this window: Manager.recipe_run), and for how long; how its last run from here ended
    (Manager.recipe_ends), and when; or "ready"."""
    if r.error:
        return BAD, "cannot be used", ""
    run = window.recipe_run(r)
    if run is not None:
        return BUSY, "stopping" if run.stopping else "running", f"{run.elapsed:.1f} s"
    ended = window.recipe_ends.get(_key(r))
    if ended is not None:
        status, word, took, when = ended
        age = time.time() - when
        return status, word, f"in {took:.2f} s · " + ("just now" if age < 10 else f"{ago(age)} ago")
    return IDLE, "ready", ""


def recipe_view(r: recipes.Recipe, state: tuple = (IDLE, "ready", "")) -> ui.TileView:
    """What a recipe's tile shows: its name, the devices it uses, what it does and its parameters,
    and its `state`, as recipe_state() says it."""
    status, word, caption = state
    devices = [*r.devices, *(["one named when it runs"] if r.named_later else [])]
    where = f"{r.full_name} · {r.where()}" + (f" · {r.file.name}, line {r.line}" if r.file else "")
    said = r.title if r.title != r.name else ""  # (a recipe without a docstring is titled by its name)
    return ui.TileView(title=r.name, subtitle=" · ".join(devices) or "no device", icon="recipe", status=status,
                       word=word, caption=caption, message=f"Cannot be used: {r.error}" if r.error else said,
                       chips=tuple(p.text() for p in r.params.values()), badge="DANGEROUS" if r.dangerous else "",
                       tip="\n".join(x for x in (where, said, r.doc) if x))


def _found_by(r: recipes.Recipe) -> str:
    """What a search finds a recipe by: its names, what it does, its devices and its file."""
    return " ".join([r.full_name, r.title, *r.devices, r.file.name if r.file else ""]).lower()


class _RecipeGroup(QtWidgets.QWidget):
    """Recipes, a tile each, in a grid: on the Recipes page, those of a file, under its name (a
    click opens the file, in a window of its own) and where it is from; on a device's page
    (`file` None), those that use the device, with no heading."""

    def __init__(self, owner: _Recipes, file: Path | None):
        super().__init__()
        self.owner, self.file = owner, file
        self.name = ui.button(file.name if file else "", kind="section", tip=f"Open {file}, to read and change it",
                              slot=lambda: owner.edit_file(file))
        self.detail = ui.label("", "muted")
        self.detail.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        head = QtWidgets.QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(self.name)
        head.addWidget(self.detail, 1)
        self.grid_host = QtWidgets.QWidget()
        self.grid = ui.GridFlow(self.grid_host)
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 6)
        box.setSpacing(10)
        if file is not None:
            box.addLayout(head)
        box.addWidget(self.grid_host)
        self.tiles: dict[tuple, ui.Tile] = {}

    def sync(self, listed: list, query: str) -> int:
        """Show these recipes, those that match `query`; returns how many match."""
        keys = [_key(r) for r in listed]
        for key in [k for k in self.tiles if k not in keys]:
            tile = self.tiles.pop(key)
            self.grid.removeWidget(tile)
            tile.deleteLater()
        for key in keys:
            if key not in self.tiles:
                tile = self.tiles[key] = ui.Tile(parent=self.grid_host)
                tile.clicked.connect(lambda key=key: self.owner.open_recipe(key))
                tile.menu_requested.connect(lambda pos, key=key: self.owner.recipe_menu(key, pos))
        self.grid.set_order([self.tiles[k] for k in keys])
        shown = 0
        for r in listed:
            tile = self.tiles[_key(r)]
            tile.set_view(recipe_view(r, recipe_state(self.owner.window, r)))
            match = not query or query in _found_by(r)
            tile.setVisible(match)
            shown += match
        if self.file is not None and listed:
            self.detail.setText(f"{listed[0].where()} · {_count(len(listed), 'recipe')}")
            self.detail.setToolTip(str(self.file))
        self.grid_host.setVisible(shown > 0)
        return shown


# -- a recipe's parameters ---------------------------------------------------------
def _param_kind(p: recipes.Param) -> str:
    """The control a recipe's parameter gets: "choice" (a list of its choices), "switch" (true or
    false), "number" (a spin box with its unit and limits), "text" (a str: taken as it is typed) or
    "value" (read as on the command line: 2500, true, [1, 2], or else text)."""
    annotation = p.annotation.replace(" ", "")
    default = p.default if p.literal else None
    if p.meta.get("choices"):
        return "choice"
    if isinstance(default, bool) or (annotation == "bool" and p.required):
        return "switch"
    if isinstance(default, (int, float)) and annotation in ("", "int", "float"):
        return "number"
    if isinstance(default, str) or annotation == "str":
        return "text"
    return "value"


def _param_hint(p: recipes.Param) -> str:
    """What a parameter's row says under its name: its docstring, its limits and unit, and whether
    it must be given (its choices are in its list)."""
    meta = {k: v for k, v in p.meta.items() if k != "choices"}
    return " · ".join(x for x in (p.doc, meta_text(meta), "required" if p.required else "") if x)


class _Control:
    """The control of one parameter of a recipe (see _Params), and what it says to pass."""

    def __init__(self, p: recipes.Param, changed, submitted):
        self.p, self.kind = p, _param_kind(p)
        annotation = p.annotation.replace(" ", "")
        self.number_only = annotation in ("int", "float")  # (a field for one: what is typed must be a number)
        self.integer = annotation == "int" or (not annotation and p.literal and type(p.default) is int)
        if self.kind == "number":
            box = ui.NumberBox()
            box.set_meta(p.meta)
            if self.integer:
                box.setDecimals(0)
                if p.meta.get("step") is None:
                    box.setSingleStep(1)
                    box.setStepType(QtWidgets.QAbstractSpinBox.StepType.DefaultStepType)
            if box.fits(float(p.default)):
                box.valueChanged.connect(lambda *_: changed())
                box.submitted.connect(submitted)
                self.widget: QtWidgets.QWidget = box
            else:  # (beyond what a spin box shows: typed instead)
                box.deleteLater()
                self.kind = "value"
        if self.kind == "choice":
            self.choices = list(p.meta["choices"])
            combo = QtWidgets.QComboBox()
            combo.addItems([controls._edit_text(c) for c in self.choices])
            combo.setPlaceholderText("choose one" if p.required else f"its default: {p.default_text}")
            combo.currentIndexChanged.connect(lambda *_: changed())
            self.widget = combo
        elif self.kind == "switch":
            self.widget = ui.Switch()
            self.widget.toggled.connect(lambda *_: changed())
        elif self.kind in ("text", "value"):
            line = QtWidgets.QLineEdit()
            line.setPlaceholderText("required" + (f" · {p.annotation}" if p.annotation else "") if p.required
                                    else "(empty text)" if self.kind == "text" and isinstance(p.default, str)
                                    else f"its default: {p.default_text}")
            line.textChanged.connect(lambda *_: changed())
            line.returnPressed.connect(submitted)
            self.widget = line
        self.widget.setAccessibleName(p.name)
        self.reset()

    def reset(self) -> None:
        """Show its default (or nothing, for one that must be given or whose default is not a literal)."""
        p, w = self.p, self.widget
        blocked = w.blockSignals(True)
        if self.kind == "number":
            w.setValue(float(p.default))
        elif self.kind == "choice":
            w.setCurrentIndex(self.choices.index(p.default) if p.literal and p.default in self.choices else -1)
        elif self.kind == "switch":
            w.set_quietly(bool(p.default) if p.literal else False)
        elif self.kind == "text":
            w.setText(p.default if p.literal and isinstance(p.default, str) else "")
        else:
            w.setText(p.default_text if p.literal else "")
        w.blockSignals(blocked)

    def given(self) -> tuple[bool, object]:
        """(whether to pass it, its value): only what differs from its default is passed, as `insthub
        run` passes only what is typed.  Raises ValueError for text that is not a number in the field
        of one that takes a number."""
        p, w = self.p, self.widget
        if self.kind == "number":
            value = round(w.value()) if self.integer else w.value()
            return value != p.default, value
        if self.kind == "choice":
            if w.currentIndex() < 0:
                return False, None
            value = self.choices[w.currentIndex()]
            return not p.literal or value != p.default, value
        if self.kind == "switch":
            return not p.literal or w.isChecked() != p.default, w.isChecked()
        text = w.text()
        if self.kind == "text":
            return (text != p.default if p.literal and isinstance(p.default, str) else bool(text)), text
        text = text.strip()
        if not text or (p.literal and text == p.default_text.strip()):
            return False, None
        value = cli._value(text)
        if self.number_only and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise ValueError(f"{p.name} takes a number: {text} is not one")
        return True, value


class _Params(QtWidgets.QFrame):
    """The parameters of a recipe, on a card, a row each: its name, what its docstring and metadata
    say of it, and its control (see _Control).  A recipe that takes other values by name (**kwargs)
    has a line for them too: NAME=VALUE.  values() is what to pass; Reset shows the defaults again.
    Enter in a field emits `submitted`.  It keeps what was typed while it shows the same recipe."""

    submitted = Signal()

    def __init__(self):
        super().__init__()
        self.setProperty("card", True)
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(18, 12, 18, 6)
        box.setSpacing(0)
        title = ui.label("Parameters")
        title.setFont(ui.scaled(title.font(), 1.0, QtGui.QFont.Weight.DemiBold))
        self.reset_button = ui.button("Reset", kind="link", tip="Show the defaults again", slot=self.reset)
        head = QtWidgets.QHBoxLayout()
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(self.reset_button)
        box.addLayout(head)
        box.addSpacing(2)
        self.rows = QtWidgets.QVBoxLayout()
        self.rows.setSpacing(0)
        box.addLayout(self.rows)
        self.controls: dict[str, _Control] = {}
        self.more: QtWidgets.QLineEdit | None = None
        self._for: tuple | None = None

    def load(self, r: recipes.Recipe) -> None:
        """Show the parameters of `r`, with their defaults, unless they are shown already."""
        params = tuple((p.name, p.default_text, p.annotation, p.doc, repr(p.meta)) for p in r.params.values())
        key = (_key(r), params, r.takes_more)
        if key == self._for:
            return
        self._for = key
        if self.isAncestorOf(QtWidgets.QApplication.focusWidget()):  # (not passed on as by Tab: no focus ring
            self.setFocus(Qt.FocusReason.OtherFocusReason)          # where it lands)
        while (item := self.rows.takeAt(0)) is not None:
            if item.widget() is not None:
                item.widget().hide()  # at once: deleteLater waits for the event loop
                item.widget().deleteLater()
        self.controls, self.more = {}, None
        for p in r.params.values():
            control = self.controls[p.name] = _Control(p, self._changed, self.submitted.emit)
            self._row(p.name, _param_hint(p), control.widget, control.kind == "switch")
        if r.takes_more:
            self.more = QtWidgets.QLineEdit()
            self.more.setPlaceholderText('NAME=VALUE ...   e.g.  gain=2 label="two words"')
            self.more.setAccessibleName("Other values")
            self.more.textChanged.connect(lambda *_: self._changed())
            self.more.returnPressed.connect(self.submitted.emit)
            self._row("Other values", "it takes values by name besides these: each is passed on", self.more)
        self.setVisible(bool(self.controls) or self.more is not None)
        self._changed()

    def _row(self, name: str, hint: str, control: QtWidgets.QWidget, small: bool = False) -> None:
        if self.rows.count():
            line = QtWidgets.QFrame()
            line.setFixedHeight(1)
            line.setProperty("role", "rule")
            self.rows.addWidget(line)
        row = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(row)
        grid.setContentsMargins(0, 8, 0, 8)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(2)
        title = ui.label(name)
        title.setFont(ui.scaled(title.font(), 1.0, QtGui.QFont.Weight.Medium))
        grid.addWidget(title, 0, 0)
        if hint:
            grid.addWidget(ui.label(hint, "small", wrap=True), 1, 0)
        align = Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignLeft if small else Qt.AlignmentFlag(0))
        grid.addWidget(control, 0, 1, 2 if hint else 1, 1, align)
        grid.setColumnStretch(0, 3)
        grid.setColumnStretch(1, 2)
        self.rows.addWidget(row)

    def values(self) -> dict:
        """What to pass, by name.  Raises ValueError for what cannot be read; its `control` is the
        control that has it."""
        values = {}
        for name, control in self.controls.items():
            try:
                passed, value = control.given()
            except ValueError as e:
                e.control = control.widget
                raise
            if passed:
                values[name] = value
        if self.more is not None and self.more.text().strip():
            try:
                positional, more = cli.parse_params(cli.split_arguments(self.more.text()))
                if positional:
                    raise ValueError(f"give each as NAME=VALUE: {cli._show(positional[0])} has no name")
                if taken := [k for k in more if k in self.controls]:
                    raise ValueError(f"{taken[0]} has a field of its own")
            except ValueError as e:
                e.control = self.more
                raise
            values.update(more)
        return values

    def control(self, name: str) -> QtWidgets.QWidget:
        """The control of a parameter (by its name)."""
        return self.controls[name].widget

    def mark(self, widgets) -> None:
        """Outline these controls in red, and put the cursor in the first, until something changes."""
        for widget in widgets:
            widget.setProperty("invalid", True)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
        if widgets:
            widgets[0].setFocus()

    def missing(self, r: recipes.Recipe, values: dict) -> list:
        """The controls of the parameters that must be given and are not, in `values`."""
        return [self.controls[p.name].widget for p in r.params.values()
                if p.required and p.name not in values and p.name in self.controls]

    def reset(self) -> None:
        for control in self.controls.values():
            control.reset()
        if self.more is not None:
            self.more.clear()
        self._changed()

    def _changed(self) -> None:
        for widget in [c.widget for c in self.controls.values()] + [self.more]:
            if widget is not None and widget.property("invalid"):
                widget.setProperty("invalid", False)
                widget.style().unpolish(widget)
                widget.style().polish(widget)
        try:
            typed = bool(self.values())
        except ValueError:
            typed = True
        self.reset_button.setEnabled(typed)


# -- a recipe's code -----------------------------------------------------------------
def _read_code(r: recipes.Recipe) -> tuple | None:
    """A recipe's code as its file is now: (the file's stamp, the recipe as read with it, its lines
    (its span), the file's text before them, after them); None if the file no longer has it, or
    changed while it was read.  (The stamp is taken first: write_span() replaces those lines only
    if the file is still that version.)"""
    stamp = recipes.stamp(r.file)
    try:
        found, _ = recipes.read_file(r.file, r.origin, r.python)
        lines = recipes._decoded(r.file.read_bytes()).split("\n")  # (as Python counts lines, as spans do)
    except (OSError, ValueError, SyntaxError):
        return None
    fresh = next((x for x in found if x.name == r.name), None)
    if fresh is None or stamp is None or recipes.stamp(r.file) != stamp:
        return None
    first, last = fresh.span
    return (stamp, fresh, "\n".join(lines[first - 1:last]), "".join(line + "\n" for line in lines[:first - 1]),
            "".join("\n" + line for line in lines[last:]))


def _read_only(path: Path, others: bool = True) -> str:
    """Why the code of a recipes file cannot be changed in the window ("" if it can): it must be a
    file of this user's to write, in a folder no other user may change, as insthub runs no recipe
    another user may change (extensions._others, as recipes.available() asks; not `others`: any
    file this user may write, as a server's config)."""
    try:
        real = tomlfile._target(path)  # (what a save writes: links followed, but not one another user made)
    except OSError as e:
        return e.strerror or str(e)
    for place in (real, real.parent) if others else ():
        who = extensions._others(place)
        if who:
            return who
    if not os.access(real, os.W_OK):
        return f"{path.name} is read-only for you"
    if not os.access(real.parent, os.W_OK):
        return f"its folder, {real.parent}, is read-only for you"
    return ""


def _marks(path: Path, span: tuple, text: str) -> list:
    """What `insthub check` says of these lines of a recipes file (recipes.check_file), as problems
    of a code box that shows them (its line 1: the span's first): what makes a recipe unusable,
    and notes as warnings."""
    problems, notes = recipes.check_file(path)
    lines, prefix, found = text.split("\n"), f"{path}:", []
    for said, severity in [*((p, "error") for p in problems), *((n, "warning") for n in notes)]:
        line, _, message = said.removeprefix(prefix).partition(": ")
        if said.startswith(prefix) and line.isdigit() and span[0] <= int(line) <= span[1]:
            row = lines[int(line) - span[0]] if int(line) - span[0] < len(lines) else ""
            found.append(complete.Problem(int(line) - span[0] + 1, len(row) - len(row.lstrip()), None, message,
                                          severity))
    return found


class _DiskBar(QtWidgets.QFrame):
    """Above code with edits not saved (a recipe's, a file's in its window): its file changed on
    disk, or is gone.  Reload shows the file's version (the edits go); Keep mine keeps the edits
    (saving then asks first).  `what`: what the edits are to ("the code", "it")."""

    def __init__(self, reload, keep, what: str = "the code",
                 over: str = "the recipe in the file as it is now"):
        super().__init__()
        self.setObjectName("disk")
        self._what = what
        tint = ui.color(ui.STATUS[BUSY])  # (see through: the same on a light page and a dark one)
        rgb = f"{tint.red()}, {tint.green()}, {tint.blue()}"
        self.setStyleSheet(f"QFrame#disk {{ background: rgba({rgb}, 0.10); border: 1px solid rgba({rgb}, 0.45); "
                           "border-radius: 10px; }")
        self.text = ui.label("", wrap=True, select=True)
        self.text.setTextFormat(Qt.TextFormat.RichText)
        self.reload = ui.button("Reload", "refresh", slot=reload, tip=f"Show {what} as the file has it now: your "
                                                                       "changes here are thrown away")
        self.keep = ui.button("Keep mine", slot=keep, tip="Keep your changes: saving then asks before it writes "
                                                          f"them over {over}")
        row = QtWidgets.QHBoxLayout(self)
        row.setContentsMargins(14, 8, 10, 8)
        row.setSpacing(8)
        row.addWidget(self.text, 1)
        row.addWidget(self.reload, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.keep, 0, Qt.AlignmentFlag.AlignVCenter)
        self.hide()

    def say(self, path: Path, changed: bool, gone: bool = False) -> None:
        """Show that `path` changed on disk, or is not there any more (`gone`: nothing to reload), or hide."""
        text = (f"<b>{ui.esc(path.name)}</b> {'is not on disk any more' if gone else 'changed on disk'}. "
                + ui.muted(f"Your changes to {self._what} here are not saved."))
        if changed and text != self.text.text():
            self.text.setText(text)
        if changed and gone == self.reload.isVisibleTo(self):
            self.reload.setVisible(not gone)
        if changed == self.isHidden():
            self.setVisible(changed)


class _Panes(QtWidgets.QWidget):
    """Boxes, each under its caption: side by side when there is room (SIDE_BY_SIDE), else one above
    the other."""

    def __init__(self, *panes):
        super().__init__()
        self.box = QtWidgets.QBoxLayout(QtWidgets.QBoxLayout.Direction.LeftToRight, self)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(12)
        self.box.setSizeConstraint(QtWidgets.QLayout.SizeConstraint.SetMinAndMaxSize)  # (no taller than its boxes
        for caption, widget, share in panes:                                           # get: each caption on its box)
            column = QtWidgets.QVBoxLayout()
            column.setSpacing(4)
            caption.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
            column.addWidget(caption)
            column.addWidget(widget, 1)
            self.box.addLayout(column, share)  # (its share of the room: the code more than what it prints)

    def side_by_side(self) -> bool:
        return self.box.direction() == QtWidgets.QBoxLayout.Direction.LeftToRight

    def resizeEvent(self, event) -> None:
        wide = event.size().width() >= SIDE_BY_SIDE
        if wide != self.side_by_side():
            self.box.setDirection(QtWidgets.QBoxLayout.Direction.LeftToRight if wide
                                  else QtWidgets.QBoxLayout.Direction.TopToBottom)
            self.box.setSpacing(12 if wide else 14)
        super().resizeEvent(event)


class _Recipes(QtWidgets.QWidget):
    """Recipes to read and run (see recipes.py): a tile each, which says whether it runs now or how
    its last run here ended.  A click on one opens it in place: what it does and uses, a control
    for each of its parameters, its code, and Run.  Run asks its devices first (recipes.check, on
    a worker) and runs nothing if one is missing or lacks what it uses; it asks you before what is
    marked dangerous.  The recipe then runs in a process of its own (recipes.start): the window
    never runs its code.  What it prints comes into the output box while it runs, then what it
    returned or why it failed; Stop ends it.  One runs at a time here, and its tile says so on
    every page.  The device page shows the recipes that use its device; the Recipes page
    (`every`), all of them, a section per file.  `empty` is what is shown instead while there is
    none.  `opened` says whether a recipe is open (True) or the tiles are shown (False).

    Its code (editor.CodeEdit: the recipe's lines of its file, numbered as there) can be changed
    where the file is yours to change (_read_only) and the box keeps its text as it is
    (editor.unkeepable): Save or Ctrl+S (also from a parameter) writes them back in its file
    (recipes.write_span) if the file is still as it was read, and Run saves first, unless the code
    is not Python (then nothing is saved or run; Save writes it, and says the file's recipes
    cannot be used until it is fixed).  Edits not saved are never replaced: if the file changes
    meanwhile, its other lines only, the recipe's are followed (_follow); else a bar says so
    (Reload, Keep mine), and the window asks before it leaves them (Manager.ask_unsaved).  Open
    file: all of its file, in a window of its own (FileEditor), at the recipe (saved first, if you
    say so)."""

    opened = Signal(bool)

    def __init__(self, window: Manager, empty: QtWidgets.QWidget, every: bool = False):
        super().__init__()
        self.window, self.empty, self.every = window, empty, every
        self._recipes: list = []
        self._chosen_key: tuple | None = None  # (file, name) of the recipe open
        self._output_for: tuple | None = None  # of the recipe whose run (or refusal) the output box shows
        self._code_for: tuple | None = None  # (recipe, its file's stamp) whose code is shown
        self._shown: recipes.Recipe | None = None  # the recipe whose code the box holds, as last read or saved
        self._span: tuple | None = None  # the lines of its file the box holds (first, last): what a save replaces
        self._stamp: tuple | None = None  # the file's stamp (recipes.stamp) when they were read, or last written
        self._around = ("", "")  # the file's text before and after them, as read with them (for completions)
        self._clean = ""  # their text as the file has it (what an edit is compared with)
        self._marks: list = []  # what `insthub check` says of them (complete.Problem), shown while unchanged
        self._read_only = ""  # why the code cannot be changed here ("" if it can)
        self._keep_mine = False  # "Keep mine": the next save asks, then writes over the file as it is now
        self._held = False  # saved here: it stays open even if its list no longer has it (renamed, say)
        self._completer: tuple = (None, None)  # (complete.PyContext, its source) of the code box
        self._run: recipes.Run | None = None  # under way (or ended, until what it returned is read)
        self._checking = False  # asking its devices
        self._stopping = False
        self._notes = ""  # what the check said besides problems, for the status line
        self._printed = ""  # what the output box holds
        self._query = ""  # what the tiles are searched for
        self._scrolled = 0  # where the tiles were scrolled to when a recipe was opened

        # the tiles
        self.warning = ui.label("", wrap=True, select=True)  # the files that cannot be read
        self.warning.setTextFormat(Qt.TextFormat.RichText)
        self.warning.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                             | Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.warning.linkActivated.connect(self._open_broken)
        self._broken: list = []  # (file, line) of each file the warning links to
        self.notice = QtWidgets.QFrame()
        self.notice.setProperty("notice", "bad")
        inside = QtWidgets.QVBoxLayout(self.notice)
        inside.setContentsMargins(14, 10, 14, 10)
        inside.addWidget(self.warning)
        self.notice.hide()
        self.empty.hide()
        self.nothing = ui.label("", "muted")  # what the search found none of
        self.nothing.hide()
        self.groups: dict = {}  # file (None on a device's page) -> _RecipeGroup
        self.listing = QtWidgets.QWidget()
        self.list_box = QtWidgets.QVBoxLayout(self.listing)
        self.list_box.setContentsMargins(0, 0, 0, 0)
        self.list_box.setSpacing(14)
        for widget in (self.notice, self.empty, self.nothing):
            self.list_box.addWidget(widget)
        self.list_box.addStretch(1)

        # the recipe open
        self.head = _Header("", back="All recipes" if every else "Recipes", on_back=self.close_recipe)
        self.head.title.setProperty("role", "h1" if every else "h2")
        self.head.badge.set_text("DANGEROUS")
        self.head.badge.setToolTip("Marked dangerous (@recipe(dangerous=True)): you are asked before it runs")
        self.run_button = ui.button("Run", "start", kind="primary", slot=self.run,
                                    tip="Ask its devices whether they have what it uses, then run it in a process "
                                        "of its own")
        self.stop_button = ui.button("Stop", "stop", slot=self.stop,
                                     tip="End it as Ctrl-C would (its finally blocks run); for good 3 s later")
        self.open_button = ui.button("Open file", "file", slot=self._open_file,
                                     tip="All of its file, in a window of its own, to read and change")
        self.save_button = ui.button("Save", "check", slot=self.save,
                                     tip="Write your changes to its code into its file (Ctrl+S)")
        self.save_button.hide()  # (where its code may be changed; it is enabled while there is something to save)
        for button in (self.save_button, self.run_button, self.stop_button, self.open_button):
            self.head.actions.addWidget(button)
        self.title = ui.label("", "muted", wrap=True, select=True)  # the rest of its docstring
        self.title.setTextFormat(Qt.TextFormat.RichText)
        self.about = ui.label("", "small", wrap=True, select=True)  # what it uses
        self.about.setTextFormat(Qt.TextFormat.RichText)
        self.params = _Params()
        self.params.submitted.connect(self.run)
        self.code_caption = ui.label("Code", "small")
        self.code_caption.setTextFormat(Qt.TextFormat.RichText)
        self.code = _code_box(language="python")
        self.code.saveRequested.connect(self.save)
        self.code.dirtyChanged.connect(lambda *_: self._edited())
        self.code.set_source(self._completions)
        self.code.set_checker(self._problems)
        self.disk = _DiskBar(self.reload_code, self.keep_mine)  # (the file changed under edits not saved)
        self.output_caption = ui.label("Output", "small")
        self.output = _code_box("What it prints, then what it returns, appears here.", wrap=True)
        for widget in (self.code, self.output):  # as tall as each other: as the room there is
            if not every:  # (on a device's page, as tall as CODE_LINES at most; the Recipes page: all it has)
                widget.setMaximumHeight(_lines_high(widget, CODE_LINES))
            widget.setMinimumHeight(_lines_high(widget, 5))
            widget.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Ignored)
        self.code.setMinimumHeight(_lines_high(self.code, CODE_LINES_LEAST))  # (enough to edit in)
        self.panes = _Panes((self.code_caption, self.code, 3), (self.output_caption, self.output, 2))
        self.status = ui.label("", "small", wrap=True, select=True)
        self.detail = QtWidgets.QWidget()
        inside = QtWidgets.QVBoxLayout(self.detail)
        inside.setContentsMargins(0, 0, 0, 0)
        inside.setSpacing(10)
        inside.addWidget(self.head)
        inside.addWidget(self.title)
        inside.addWidget(self.about)
        inside.addSpacing(2)
        inside.addWidget(self.params)
        inside.addWidget(self.disk)
        inside.addWidget(self.panes, 1)
        inside.addWidget(self.status)
        if not every:
            inside.addStretch()  # (what is left once the boxes are as tall as they get; the Recipes page: theirs)
        self.detail.hide()
        save = QAction(self)  # (Ctrl+S also with the focus in a parameter, or on a button)
        save.setShortcut(QtGui.QKeySequence(QtGui.QKeySequence.StandardKey.Save))
        save.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        save.triggered.connect(lambda *_: self.save() if self.is_open() and self.code.is_dirty() else None)
        self.addAction(save)

        self.area, content = ui.scroll_page(margins=(0, 0, 0, 0), spacing=0)  # (it scrolls in a window too small)
        content.addWidget(self.listing, 1)
        content.addWidget(self.detail, 1)
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(0, 0 if every else 12, 0, 0)
        box.addWidget(self.area)
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(150)
        self._timer.timeout.connect(self._tick)
        self._buttons()

    def busy(self) -> bool:
        """Whether a recipe is being checked or runs."""
        return self._checking or self._run is not None

    def is_open(self) -> bool:
        """Whether a recipe is open (else the tiles are shown)."""
        return not self.detail.isHidden()

    @property
    def tiles(self) -> dict:
        """The tiles shown, by recipe name (full name where two have the same)."""
        tiles = {key: tile for group in self.groups.values() for key, tile in group.tiles.items()}
        names = [r.name for r in self._recipes]
        return {r.name if names.count(r.name) == 1 else r.full_name: tiles[_key(r)]
                for r in self._recipes if _key(r) in tiles}

    def load(self, found: tuple | None, fresh: bool = False) -> int:
        """Show (recipes, the files that cannot be read) as recipes.available() or for_device() found
        them (None: not known yet).  `fresh`: for another device than before, so the recipe open (and
        what it printed) goes, unless one runs or its code has edits not saved (the window asks
        before it opens another device: Manager.ask_unsaved).  Returns how many recipes there are."""
        listed, problems = found if found is not None else ([], [])
        if fresh and not self.busy() and not self.code.is_dirty():
            self._say("")
            self.status.clear()
            self.close_recipe()
        self._recipes = list(listed)
        self._sync_tiles()
        self._broken = []  # (the files that are not Python now: each with a link that opens it here, to fix it)
        rows = []
        for p in problems:
            m = _AT_LINE.match(p)
            row = _badge(BAD, p)
            if m is not None and Path(m.group(1)).is_file():
                self._broken.append((Path(m.group(1)), int(m.group(2))))
                row += f" · <a href='{len(self._broken) - 1}'>Open it here</a>"
            rows.append(row)
        text = "<br>".join(rows)
        if text != self.warning.text():
            self.warning.setText(text)
        self.notice.setVisible(bool(problems))
        self.empty.setVisible(found is not None and not listed)
        if self.is_open():
            if self.current() is None and not self.busy() and not self._printed and not self._held \
                    and not self.code.is_dirty():
                self.close_recipe()  # (it is gone from its file, and left nothing to read)
            else:
                self._chosen()
        return len(listed)

    def _open_broken(self, link: str) -> None:
        """A file that is not Python now (none of its recipes has a tile), in its window, at the line
        Python stops at."""
        if link.isdigit() and int(link) < len(self._broken):
            self.edit_file(*self._broken[int(link)])

    def search(self, text: str) -> None:
        """Show only the tiles of the recipes whose names, description, devices or file have `text`."""
        self._query = text.strip().lower()
        self._sync_tiles()

    def _sync_tiles(self) -> None:
        groups: dict = {}
        for r in self._recipes:
            groups.setdefault(r.file if self.every else None, []).append(r)
        for file in [f for f in self.groups if f not in groups]:
            group = self.groups.pop(file)
            self.list_box.removeWidget(group)
            group.deleteLater()
        shown = 0
        for index, (file, listed) in enumerate(groups.items()):
            group = self.groups.get(file)
            if group is None:
                group = self.groups[file] = _RecipeGroup(self, file)
            if self.list_box.indexOf(group) != 2 + index:  # (after the notice and what says there is none)
                self.list_box.removeWidget(group)
                self.list_box.insertWidget(2 + index, group)
            matches = group.sync(listed, self._query)
            group.setVisible(matches > 0)
            shown += matches
        self.nothing.setText(f"No recipe matches “{ui.esc(self._query)}”." if self._query else "")
        self.nothing.setVisible(bool(self._query and self._recipes) and not shown)

    def _find(self, key: tuple) -> recipes.Recipe | None:
        return next((r for r in self._recipes if _key(r) == key), None)

    def current(self) -> recipes.Recipe | None:
        """The recipe open, as it was last read (None if none is, or it is no longer in its file)."""
        return self._find(self._chosen_key) if self._chosen_key is not None else None

    def choose(self, name: str) -> None:
        """Open a recipe by its name (or full name), as a click on its tile does."""
        self.open_recipe(_key(next(r for r in self._recipes if name in (r.name, r.full_name))))

    def open_recipe(self, key: tuple) -> None:
        r = self._find(key)
        if r is None:
            return
        if self.is_open() and key != self._chosen_key and not self._may_leave(f"open {r.name}"):
            return
        self._held = False
        if key != self._output_for and not self.busy():  # what was printed was another recipe's
            self._notes = ""
            self._say("")
            self.status.clear()
        if not self.is_open():
            self._scrolled = self.area.verticalScrollBar().value()
        self._chosen_key = key
        self.listing.hide()
        self.detail.show()
        self._chosen(fresh=True)
        self.area.verticalScrollBar().setValue(0)
        self.opened.emit(True)

    def close_recipe(self) -> None:
        """Back to the tiles (a recipe that runs goes on running: its tile says so); first, if its
        code has edits not saved, the window asks whether to save them."""
        if not self.is_open():
            return
        r = self.current() or self._shown
        if not self._may_leave(f"close {r.name}" if r is not None else "close it"):
            return
        self._held = False
        key, self._chosen_key = self._chosen_key, None
        focused = self.detail.isAncestorOf(QtWidgets.QApplication.focusWidget())
        self.listing.show()
        self._sync_tiles()
        tile = next((g.tiles[key] for g in self.groups.values() if key in g.tiles), None)
        if focused:  # (on its tile: not passed on as by Tab, which would ring whatever is next)
            (tile if tile is not None and tile.isVisibleTo(self) else self).setFocus(Qt.FocusReason.OtherFocusReason)
        self.detail.hide()
        QtCore.QTimer.singleShot(0, lambda: self.area.verticalScrollBar().setValue(self._scrolled))
        self.opened.emit(False)

    def recipe_menu(self, key: tuple, pos) -> None:
        """The menu of a recipe's tile (menu_for), at `pos`."""
        menu = self.menu_for(key)
        if menu is not None:
            menu.exec(pos)

    def menu_for(self, key: tuple) -> QtWidgets.QMenu | None:
        """The menu of a recipe's tile: Run, its file (here, or in your editor), the command that runs it."""
        r = self._find(key)
        if r is None:
            return None
        menu = QtWidgets.QMenu(self)
        needs = any(p.required for p in r.params.values())
        run = menu.addAction(ui.icon("start"), "Run..." if needs else "Run")
        run.setEnabled(r.error is None and not self.busy())
        run.setToolTip("Open it to give what it needs" if needs else "Run it with its defaults")
        run.triggered.connect(lambda *_: self._run_from_menu(key, needs))
        here = menu.addAction(ui.icon("file"), "Open its file")
        here.setToolTip("In a window of its own, at this recipe, to read and change it")
        here.triggered.connect(lambda *_: self.edit_file(r.file, r.line))
        outside = menu.addAction(ui.icon("edit"), "Open in your editor")
        outside.setToolTip(f"{r.file.name if r.file else 'Its file'}, in your text editor")
        outside.triggered.connect(lambda *_: self.open_file(r.file))
        menu.addAction(ui.icon("copy"), "Copy the command that runs it").triggered.connect(
            lambda *_: self.window.copy(f"insthub run {r.full_name}"))
        menu.setToolTipsVisible(True)
        return menu

    def _run_from_menu(self, key: tuple, needs: bool) -> None:
        self.open_recipe(key)
        if needs:
            first = next((c.widget for c in self.params.controls.values() if c.p.required), None)
            if first is not None:
                first.setFocus()
        else:
            self.run()

    def _chosen(self, fresh: bool = False) -> None:
        """Show the recipe open as it is now (as it was last, if it is no longer in its file);
        `fresh`: just opened, so its code is read again whether or not its file changed."""
        r = self.current()
        if r is not None:
            h = self.head
            h.title.setText(r.name)
            h.badge.setVisible(r.dangerous)
            h.pill.show()
            said = r.title if r.title != r.name else ""
            h.subtitle.setText(ui.esc(said) or ui.muted("It has no docstring to say what it does."))
            paragraphs = [" ".join(x.split()) for x in r.doc.split("\n\n") if x.strip()]
            self.title.setText("<br>".join(ui.esc(x) for x in paragraphs))
            self.title.setVisible(bool(paragraphs))
            self.about.setText(_uses(r) + (f"<br><span style='color:{ui.STATUS[BAD]}'>Cannot be used: "
                                           f"{ui.esc(r.error)}</span>" if r.error else ""))
            self.params.load(r)
            self.params.setEnabled(r.error is None)
        self._refresh_code(force=fresh)
        self._buttons()

    def _refresh_code(self, force: bool = False) -> None:
        """Show the recipe's code as its file is now: read again when the file changes (`force`: in
        any case), unless the box holds edits not saved, which are never replaced: then the bar
        says that the file changed (Reload, Keep mine)."""
        r = self.current() or (self._shown if self._held else None)
        if r is None:
            return
        if self.code.is_dirty():  # (said of the file the code box was read from)
            shown = self._shown or r
            if recipes.stamp(shown.file) != self._stamp and not self._keep_mine:
                self._follow()
            self.disk.say(shown.file, recipes.stamp(shown.file) != self._stamp and not self._keep_mine)
            self._caption()
            return
        stamp = recipes.stamp(r.file)
        if force or self._code_for != (_key(r), stamp):
            self._load_code(r, keep_place=self._code_for is not None and self._code_for[0] == _key(r))
        self._caption()

    def _load_code(self, r: recipes.Recipe, keep_place: bool = False) -> None:
        """Show the code of `r` as its file has it now, to change if it may be (else read-only).
        `keep_place`: the same recipe again, so the cursor stays on its line."""
        read = _read_code(r)
        if read is None:  # its file no longer has it (or changed while it was read): as the list has it, to read
            self._read_only = "it is not in its file as the file is now"
            self.code.setReadOnly(True)
            self.code.read_only_reason = self._read_only
            if self._shown is None or _key(self._shown) != _key(r):
                self.code.load_text(r.source())
                self.code.set_first_line(r.span[0])
                self._shown, self._stamp, self._around, self._marks = r, None, ("", ""), []
                self._clean = self.code.text_for_save()
            self._span, self._code_for = None, (_key(r), recipes.stamp(r.file))
            return
        stamp, fresh, text, before, after = read
        self._read_only = _read_only(r.file) or editor.unkeepable(text)
        self.code.setReadOnly(bool(self._read_only))
        self.code.read_only_reason = self._read_only
        if self.code.is_dirty() or text != self.code.text_for_save():
            self.code.load_text(text, keep_place=keep_place)
        self.code.set_first_line(fresh.span[0])
        self.code.setAccessibleName(f"The code of {fresh.name} ({r.file.name})")
        self._shown, self._span, self._stamp, self._around, self._clean = fresh, fresh.span, stamp, (before, after), text
        self._marks = _marks(r.file, fresh.span, text)
        self._code_for = _key(r), stamp
        self._keep_mine = False
        self.disk.say(r.file, False)
        self.code.check_now()

    def _follow(self) -> bool:
        """The file of the code box (which has edits not saved) changed on disk: if the recipe's own
        lines are as they were read (another recipe of the file was changed, a line put above),
        take where they are now, and the file's version, without a word: a save then writes them
        there.  Whether it did (else the bar says that the file changed)."""
        r = self._shown
        read = _read_code(r) if r is not None and self._span is not None else None
        if read is None or read[2] != self._clean:
            return False
        stamp, fresh, text, before, after = read
        self._shown, self._span, self._stamp, self._around = fresh, fresh.span, stamp, (before, after)
        self._code_for = _key(fresh), stamp
        self._marks = _marks(fresh.file, fresh.span, text)
        self.code.set_first_line(fresh.span[0])
        return True

    def _caption(self) -> None:
        """What the caption of the code says: where it is from, whether it is read-only (and why, on
        hover), whether it has edits not saved."""
        r = self._shown
        if r is None:
            return
        parts = [f"Code · {ui.esc(r.file.name)}, line {r.line} · {ui.esc(r.where())}"]
        if self._read_only:
            parts.append("read-only")
        if self.code.is_dirty():
            parts.append(f"<span style='color:{ui.current().accent}'>&#9679;</span>&nbsp;edited")
        text = " · ".join(parts)
        if text != self.code_caption.text():
            self.code_caption.setText(text)
        tip = f"{r.file}" + (f"\nRead-only: {self._read_only}" if self._read_only else "")
        if tip != self.code_caption.toolTip():
            self.code_caption.setToolTip(tip)

    def _edited(self) -> None:
        """The code box has edits not saved, or no longer has."""
        self._caption()
        self._buttons()

    def _may_leave(self, why: str) -> bool:
        """Whether the code box may be closed or show another recipe: it has no edits not saved, or
        the window asked (Manager.ask_unsaved), and they are saved or thrown away now."""
        return not self.code.is_dirty() or self.window.ask_unsaved(why, [self.code])

    # -- changing the code -------------------------------------------------------------
    def save(self) -> bool:
        """Write the code box into its file (Save, Ctrl+S), in place of the lines it was read from:
        see _save.  What stops it is said below the boxes.  Returns whether it is saved now (or
        had nothing to save)."""
        why = self._saving()
        if why:
            self._status(f"Not saved: {why}", error=True)
            self.window.say(f"Not saved: {why}", 8000)
        return not why

    def _saving(self) -> str:
        """_save(), and why it failed if it raised (an exception would end the window, and with it
        what is typed in it)."""
        try:
            return self._save()
        except Exception as e:  # (logged, and said)
            logging.getLogger("insthub").exception("saving the code of a recipe failed")
            return ui.error_text(e)

    def _save(self) -> str:
        """Write the code box into its file, in place of the lines it was read from, if the file is
        still the version they were read from, or only its other lines changed (_follow); else the
        bar says that it changed, and nothing is written.  After Keep mine, ask, then in place of
        the recipe as the file has it now (at its end, if it has none of that name now).  The
        file is read again at once (Manager.recipes_changed): its tiles and parameters, and the
        recipe it holds now (under its new name, if it was renamed).  Returns why it is not saved
        ("" if it is, or there was nothing to save)."""
        if not self.code.is_dirty():
            return ""
        if self._shown is not None and self._span is not None and recipes.stamp(self._shown.file) != self._stamp:
            self._follow()  # (another part of the file changed: its lines are where they are now)
        r, span, stamp = self._shown, self._span, self._stamp
        if r is None or span is None or self._read_only:
            return f"its code cannot be changed here: {self._read_only or 'it was not read from its file'}"
        text = self.code.text_for_save()
        name = r.file.name
        if self._keep_mine and recipes.stamp(r.file) != stamp:
            read = _read_code(r)
            if read is None:  # (renamed or gone there, or the file is not Python now): at its end, if you say so
                return self._save_at_end(r, text)
            if not self.window.confirm(
                    f"Save over {name}?", f"{name} changed on disk after the code of {r.name} was "
                    f"read here.\n\nWrite your version of {r.name} in place of {r.name} as the file has it now? "
                    "The rest of the file stays as it is.", "Save over"):
                return f"{name} changed on disk, and was not written over"
            stamp, span = read[0], read[1].span
        try:
            stamp = recipes.write_span(r.file, span[0], span[1], text, stamp)
        except ValueError as e:
            if "changed on disk" in str(e):
                self._keep_mine = False
                self.disk.say(r.file, True)
            return str(e)
        except OSError as e:
            return f"{e.strerror}: {e.filename}" if e.strerror and e.filename else str(e) or type(e).__name__
        self._saved(r, span[0], text, stamp)
        self._said_saved(r, span[0], text)
        return ""

    def _save_at_end(self, r: recipes.Recipe, text: str) -> str:
        """After Keep mine, the file has no recipe of that name now (renamed or deleted there): write
        the code at the end of the file, if you say so, the rest as it is (else it could be saved
        nowhere, only thrown away).  Why it is not saved ("" if it is)."""
        name = r.file.name
        if not self.window.confirm(
                f"Add {r.name} to {name}?", f"{name} changed on disk after the code of {r.name} was read here, "
                f"and it has no recipe {r.name} now.\n\nAdd your code at the end of {name}? The rest of the file "
                "stays as it is.", "Add at the end"):
            return f"{name} has no recipe {r.name} now, and your code was not written"
        try:
            stamp = recipes.stamp(r.file)  # (first: what is read is that version, or nothing is written)
            lines = recipes._decoded(r.file.read_bytes()).split("\n")
            kept = len(lines)
            while kept and not lines[kept - 1].strip():
                kept -= 1  # (the blank lines at its end: two, then the code)
            gap = "\n\n" if kept else ""
            stamp = recipes.write_span(r.file, kept + 1, len(lines), gap + text.removesuffix("\n") + "\n\n", stamp)
        except (ValueError, SyntaxError) as e:
            if "changed on disk" in str(e):
                self._keep_mine = False
                self.disk.say(r.file, True)
            return str(e)
        except OSError as e:
            return f"{e.strerror}: {e.filename}" if e.strerror and e.filename else str(e) or type(e).__name__
        first = kept + 1 + gap.count("\n")
        self._saved(r, first, text, stamp)
        self._said_saved(r, first, text)
        return ""

    def _said_saved(self, r: recipes.Recipe, first: int, text: str) -> None:
        """Say that the code was saved; and if it is not Python, that the file's recipes cannot be used
        until it is fixed (it is written all the same, as an editor does: it may be fixed later)."""
        errors = [p for p in complete.python_problems(text) if p.severity == "error"]
        if not errors:
            self.window.say(f"Saved {r.file.name}", 3000)
            if self.status.property("role") == "error":
                self.status.clear()  # (why it was not saved, or was saved broken, before: over now)
            return
        said = (f"Saved {r.file.name}, but line {first + errors[0].line - 1}: {errors[0].message}: none of its "
                "recipes can be used until it is fixed")
        self._status(said, error=True)
        self.window.say(said, 8000)

    def _saved(self, r: recipes.Recipe, first: int, text: str, stamp: tuple) -> None:
        """The code box was written to lines `first`... of the file of `r`, which is now `stamp`."""
        written = text.removesuffix("\n").split("\n") if text else []
        self._span, self._stamp, self._clean = (first, first + len(written) - 1), stamp, text
        self._keep_mine, self._held = False, True
        self.disk.say(r.file, False)
        self.code.mark_saved()
        self.code.set_first_line(first)
        found, _ = recipes.read_file(r.file, r.origin, r.python)  # (the window's list is read again too)
        held = [x for x in found if self._span[0] <= x.line <= self._span[1]]
        fresh = next((x for x in held if x.name == r.name), held[0] if held else None)
        if fresh is not None:
            if self._chosen_key == _key(r):
                self._chosen_key = _key(fresh)
            self._shown = fresh
        try:
            lines = recipes._decoded(r.file.read_bytes()).split("\n")
            first, last = self._span
            self._around = ("".join(line + "\n" for line in lines[:first - 1]),
                            "".join("\n" + line for line in lines[last:]))
        except (OSError, ValueError, SyntaxError):
            pass
        self._code_for = _key(self._shown), stamp
        self._marks = _marks(r.file, self._span, self._clean)
        self.code.check_now()
        self.window.recipes_changed(self._shown)  # (renders: this page shows it as it is now)
        self._chosen()

    def reload_code(self) -> None:
        """Show the code as its file has it now (the bar's Reload): the edits here are thrown away."""
        r = self._shown
        if r is not None:
            if _read_code(r) is None:
                self.window.say(f"{r.file.name} has no {r.name} now: your code is kept (Keep mine, Save: "
                                "at its end)", 8000)
                return
            self._load_code(r, keep_place=True)
            self._caption()
            self._buttons()
            self.window.recipes_changed(r)

    def keep_mine(self) -> None:
        """Keep the edits, although the file changed on disk (the bar's Keep mine): saving asks first."""
        self._keep_mine = True
        self.disk.hide()
        self._status("Your changes are kept: saving asks before it writes them over the recipe in its file")

    def _completions(self, text: str, pos: int, explicit: bool):
        """What the code box offers (complete.python_source): from the devices the window knows, with
        the rest of the file around the code, as read with it, so that its imports and the devices
        its top level names are known too."""
        r = self._shown
        current = self.current()
        context = self.window.python_context(tuple(current.params) if current is not None else (),
                                             str(r.file) if r is not None else None)
        if context is not self._completer[0]:  # (the same while nothing changed: it keeps its cache)
            self._completer = context, complete.python_source(context)
        before, after = self._around
        found = self._completer[1](before + text + after, len(before) + pos, explicit)
        if not found or found[0] < len(before):
            return None
        return found[0] - len(before), found[1]

    def _problems(self, text: str) -> list:
        """What is wrong with the code box: what makes it not Python, as it is typed; while it is as
        its file has it, what `insthub check` says of it too (_marks)."""
        found = complete.python_problems(text)
        return found or (list(self._marks) if text == self._clean else [])

    def _buttons(self) -> None:
        r = self.current()
        can_run = r is not None and r.error is None and not self.busy()
        if can_run != self.run_button.isEnabled():
            self.run_button.setEnabled(can_run)  # (the icon in the ink of the text: white only on blue)
            self.run_button.setIcon(ui.icon("start", ui.current().on_accent if can_run else None))
        run = self._run
        self.stop_button.setEnabled(run is not None and not run.done() and not run.stopping)  # (see stop)
        shown = r or self._shown  # (its file may be one that cannot be read now: open it to fix it)
        self.open_button.setEnabled(shown is not None and shown.file is not None)
        self.save_button.setVisible(self._shown is not None and not self._read_only)  # (Save: always there to
        self.save_button.setEnabled(self.code.is_dirty())                               # change, as in a file's window)
        if r is not None:
            self.head.pill.set(*recipe_state(self.window, r)[:2])
        elif self._shown is not None and self.is_open() and not self.busy():
            self.head.pill.set(BAD, "cannot be used")  # (not in its file's recipes now: renamed, or the file broken)

    def open_file(self, path: Path | None) -> None:
        """A recipes file, in your text editor."""
        if path is not None and not open_path(path):
            self.window.say(f"Cannot open {path}")

    def edit_file(self, path: Path | None, line: int | None = None) -> None:
        """A recipes file, in a window of its own (FileEditor), at `line` if given."""
        if path is not None:
            self.window.edit_file(path, line, kind="recipes")

    def _open_file(self) -> None:
        """Open file: all of the recipe's file, at it; first, if its code here has edits not saved,
        whether to save them (else the file's window would show it without them, and the one saved
        second would be refused)."""
        r = self.current() or self._shown
        if r is None or r.file is None:
            return
        if self.code.is_dirty() and not self.window.ask_unsaved(f"open {r.file.name}", [self.code]):
            return
        r = self.current() or self._shown  # (saved: where it is now)
        self.edit_file(r.file, r.line)

    def unsaved_copy(self) -> tuple | None:
        """(the file of the code box, the file's text with the box's code in it) while it has edits
        not saved: the copy the window keeps when the program ends without asking (Manager._shutdown)."""
        r = self._shown
        if r is None or r.file is None or self._span is None or not self.code.is_dirty():
            return None
        before, after = self._around
        return r.file, before + self.code.text_for_save() + after

    def _say(self, text: str) -> None:
        """Show `text` in the output box.  If it goes on from what is there (a Run keeps only the last
        characters a recipe printed, so lines may have gone from the start: see _cut), only what
        changed is changed, so the line you read stays in its place and what you selected stays
        selected.  The box follows the end if it was at the end."""
        old, box = self._printed, self.output
        if text == old:
            return
        bar = box.verticalScrollBar()
        value, follow = bar.value(), bar.value() >= bar.maximum() - 4
        cut = _cut(old, text) if old else None
        if cut is None:
            box.setPlainText(text)
            if not follow:
                bar.setValue(min(value, bar.maximum()))
        else:
            top = box.cursorForPosition(QtCore.QPoint(0, 0)).block()  # the first line in sight
            top_at, down = top.position(), value - top.firstLineNumber()  # (and how far into it, if it wraps)
            cursor = QtGui.QTextCursor(box.document())
            if cut:
                gone = _units(old[:cut])
                cursor.setPosition(gone, QtGui.QTextCursor.MoveMode.KeepAnchor)
                cursor.removeSelectedText()
            cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
            cursor.insertText(text[len(old) - cut:])
            if cut and not follow:
                top = box.document().findBlock(top_at - gone) if top_at >= gone else None
                bar.setValue(top.firstLineNumber() + down if top is not None else 0)
        self._printed = text
        if follow:
            bar.setValue(bar.maximum())

    def _status(self, text: str, error: bool = False) -> None:
        self.status.setText(ui.esc(text) + (f" · {ui.esc(self._notes)}" if self._notes and not error else ""))
        self.status.setProperty("role", "error" if error else "small")
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)

    # -- running ---------------------------------------------------------------
    def run(self) -> None:
        """Check the chosen recipe with the values typed, then run it (see the class docstring)."""
        r = self.current()
        if r is None or r.error or self.busy():
            return
        if self.code.is_dirty():  # (a run reads the file: what it runs is saved first)
            errors = [p for p in complete.python_problems(self.code.toPlainText()) if p.severity == "error"]
            if errors:  # (saved, the file's recipes could none of them be used: nothing is written, nor run)
                p = errors[0]
                self._output_for, self._notes = _key(r), ""
                self._say(f"Nothing ran, and nothing was saved: line {(self._span or r.span)[0] + p.line - 1}: "
                          f"{p.message}")
                self._status(f"{r.name}: not run", error=True)
                block = self.code.document().findBlockByNumber(p.line - 1)
                cursor = QtGui.QTextCursor(block)
                cursor.setPosition(block.position() + min(editor._u16(block.text(), p.col), block.length() - 1))
                self.code.setTextCursor(cursor)
                self.code.setFocus(Qt.FocusReason.OtherFocusReason)
                self._buttons()
                return
            why = self._saving()
            fresh = self.current()
            if why or fresh is None or fresh.error:
                self._output_for, self._notes = _key(fresh or r), ""
                self._say(f"Nothing ran: it could not be saved first: {why}" if why else
                          f"Nothing ran: {fresh.error}" if fresh is not None else
                          f"Nothing ran: {r.file.name} has no recipe {r.name} now")
                self._status(f"{r.name}: not run", error=True)
                self._buttons()
                return
            r = fresh
        self._output_for = _key(r)
        values: dict = {}
        try:
            values = self.params.values()
            recipes.check_values(r, values)
        except (ValueError, recipes.RecipeError) as e:
            self._notes = ""
            self._say(f"Nothing ran: {e}" if isinstance(e, recipes.RecipeError) else
                      f"Cannot read the parameters: {e}")
            self._status(f"{r.name}: not run", error=True)
            self.params.mark([e.control] if getattr(e, "control", None) is not None else
                             self.params.missing(r, values))
            return
        self._checking, self._notes = True, ""
        self._say("")
        self._status(f"{r.name}: asking {', '.join(r.devices)} first..." if r.devices else f"{r.name}: checking...")
        self._buttons()
        self._sync_tiles()

        def check():  # the recipe as its file is now: it may have changed since it was listed
            found, problems = recipes.read_file(r.file, r.origin, r.python)
            fresh = next((x for x in found if x.name == r.name), None)
            if fresh is None:
                raise recipes.RecipeError(problems[0] if problems else f"{r.file} has no recipe {r.name} any more")
            return fresh, recipes.check(fresh)

        def refused(exc):
            self._checking = False
            self._say(f"Nothing ran: {exc if isinstance(exc, recipes.RecipeError) else ui.error_text(exc)}")
            self._status(f"{r.name}: not run", error=True)
            self._buttons()

        self.window.submit(self.window.actions, check, lambda found: self._checked(*found, values), refused)

    def _checked(self, r: recipes.Recipe, found: recipes.Checked, values: dict) -> None:
        self._checking = False
        self._notes = " · ".join([*(["simulated: " + ", ".join(found.simulated)] if found.simulated else []),
                                  *found.notes])
        if found.problems:
            self._say("Nothing ran. insthub asked its devices first:\n"
                      + "\n".join(f"  {p}" for p in found.problems))
            self._status(f"{r.name}: not run", error=True)
            self._buttons()
            return
        if found.dangers and not self.window.confirm(
                f"Run {r.name}?", f"{r.full_name} uses what is marked dangerous: it can harm the instrument, the "
                "sample or a person.\n\n" + "\n".join(f"• {d}" for d in found.dangers) + "\n\nRun it?", "Run"):
            self._say("Not run.")
            self._status(f"{r.name}: not run")
            self._buttons()
            return
        try:
            self._run = self.window.start_recipe(r, values)
        except (recipes.RecipeError, OSError) as e:
            self._say(f"Nothing ran: {e}")
            self._status(f"{r.name}: not run", error=True)
            self._buttons()
            return
        self._stopping = False
        self._timer.start()
        self._tick()

    def _tick(self) -> None:
        run = self._run
        if run is None:
            self._timer.stop()
            return
        self._say(run.output())
        self._sync_tiles()
        if not run.done():
            self._status(f"{run.recipe.name}: {'stopping' if self._stopping else 'running'} · {run.elapsed:.1f} s")
            self._buttons()
            return
        self._timer.stop()
        self._buttons()
        self.window.submit(self.window.actions, lambda: _result_text(run.wait(0)),  # (read from a file, written out)
                           lambda said: self._ended(run, said), lambda exc: self._ended(run, "", exc))

    def _ended(self, run: recipes.Run, said: str, exc: BaseException | None = None) -> None:
        """`run` has ended: `said` is what it returned (_result_text), or `exc` why it failed."""
        if run is not self._run:
            return
        self._run = None
        name, took = run.recipe.name, f"{run.elapsed:.2f} s"
        printed = (getattr(exc, "output", "") or run.output()).rstrip("\n")
        if exc is not None:
            said = str(exc) if isinstance(exc, recipes.RecipeError) else ui.error_text(exc)
            self._status(f"{name} was stopped after {took}" if self._stopping else f"{name} failed after {took}",
                         error=not self._stopping)
            ended = (IDLE, "stopped") if self._stopping else (BAD, "failed")
        else:
            self._status(f"{name}: done in {took}")
            ended = (GOOD, "done")
        self.window.recipe_ends[_key(run.recipe)] = (*ended, run.elapsed, time.time())
        self._say(f"{printed}\n\n{said}" if printed else said)
        self._buttons()
        self._sync_tiles()

    def stop(self) -> None:
        """End the recipe that runs (see recipes.Run.stop); returns at once.  Once: Stop is not offered
        again while it stops, since a second interrupt would cut its finally blocks short (it is ended
        for good 3 s later all the same)."""
        run = self._run
        if run is not None and not run.done() and not run.stopping:
            self._stopping = True
            run.stop()
            self._tick()


class DevicePage(_Page):
    def __init__(self, window: Manager):
        super().__init__("", back="Devices", on_back=window.go_back, scroll=False)
        self.window, self.server, self.name = window, None, None
        self.connect_now = ui.button("Connect now", "power",
                                     tip="Open the instrument session now, without waiting for a command",
                                     slot=lambda: window.device_action(self.server, self.name, "$open"))
        self.release = ui.button(
            "Release", "release",
            tip="Close the instrument session so that other software (e.g. the vendor's) can use the instrument. "
                "The next command or periodic task opens it again; stop the periodic tasks to keep it closed.",
            slot=lambda: window.device_action(self.server, self.name, "$release"))
        self.pause = ui.button("Pause", "pause", slot=self._pause_or_resume)
        self.live = ui.button("Live view", "live", tip="Live plots of its streams, in a window of their own",
                              slot=lambda: window.live_view(self.server, self.name))
        self.more = ui.button("", "more", kind="ghost", tip="More")
        self.more.setFixedWidth(38)
        menu = QtWidgets.QMenu(self.more)
        self.edit_file = menu.addAction(ui.icon("edit"), "Edit in its config...")
        self.edit_file.setToolTip("Its driver, its arguments, whether it opens at start; the file's comments are kept")
        self.edit_file.triggered.connect(lambda *_: window.edit_config(self.server.key, self.name))
        menu.addAction(ui.icon("copy"), "Copy its name").triggered.connect(lambda *_: window.copy(self.name))
        self.more.setMenu(menu)
        self.ui_buttons = QtWidgets.QHBoxLayout()  # Open <title>, or Open with a menu of its UIs (see _show_uis)
        self.ui_buttons.setSpacing(8)
        self._uis_shown: tuple | None = None
        for button in (self.connect_now, self.release, self.pause, self.live):
            self.header.actions.addWidget(button)
        self.header.actions.addLayout(self.ui_buttons)
        self.header.actions.addWidget(self.more)

        self.facts = _Facts()
        self.instrument = self.facts.row("Instrument")
        self.instrument.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                                | Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.instrument.linkActivated.connect(lambda *_: window.edit_config(self.server.key, self.name))
        self.activity = self.facts.row("Activity")
        self.requests = self.facts.row("Requests")
        self.via = self.facts.row("Server")
        self.extension = self.facts.row("Extension")
        self.watchers = self.facts.row("Watched by")
        self.preview_box, inside = ui.card(margins=(12, 12, 12, 10), spacing=6)
        self.preview = ui.PreviewView()
        self.preview.setToolTip("Right-click to choose the stream it shows")
        self.preview_box.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.preview_box.customContextMenuRequested.connect(
            lambda pos: window.preview_menu(self.server, self.name, self.preview_box.mapToGlobal(pos)))
        self.preview_caption = ui.label("", "small")
        inside.addWidget(self.preview, 1)
        inside.addWidget(self.preview_caption)
        top = QtWidgets.QHBoxLayout()
        top.setSpacing(14)
        top.addWidget(self.facts, 3)
        top.addWidget(self.preview_box, 2)
        self.body.addLayout(top)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setDocumentMode(True)
        self.props = _Settings(self)
        self.props.changed.connect(lambda prop, value: window.say(f"{self.name}.{prop} = {ui.short(value)}"))
        self.streams = ui.table("Stream", "Data", "Rate", "Last frame", "Watchers", "Description")
        self.tasks = ui.table("Periodic task", "Every", "Running", "Runs", "Errors", "Last error")
        self.state = ui.table("Key", "Value")
        self.commands = _Commands(self)
        self.no_recipes = ui.label("", "muted", wrap=True, select=True)  # (see show_device)
        self.no_recipes.setTextFormat(Qt.TextFormat.RichText)
        self.recipes = _Recipes(window, self.no_recipes)
        self._switches: dict[str, ui.Switch] = {}
        for widget, title in ((self.props, "Settings"), (self._pad(self.streams), "Streams"),
                              (self._pad(self.tasks), "Periodic tasks"), (self._pad(self.state), "State"),
                              (self.commands, "Commands"), (self.recipes, "Recipes")):
            self.tabs.addTab(widget, title)
        self.body.addWidget(self.tabs, 1)

    @staticmethod
    def _pad(table) -> QtWidgets.QWidget:
        host = QtWidgets.QWidget()
        box = QtWidgets.QVBoxLayout(host)
        box.setContentsMargins(0, 12, 0, 0)
        box.addWidget(ui.boxed(table))
        return host

    def task_switch(self, task: str) -> ui.Switch:
        return self._switches[task]

    def _pause_or_resume(self) -> None:
        d = self.server.device(self.name) if self.server else None
        paused = bool(d and d["status"].get("paused"))
        self.window.device_action(self.server, self.name, "$resume" if paused else "$pause")

    def _show_uis(self, s: Server, name: str) -> str | None:
        """An Open button for each UI of the device's extension (found on a worker: none until then);
        returns why it has none, when that is not up to its extension (it is not installed here)."""
        ext, uis, why = self.window.device_uis(s, name) or (None, [], None)
        if (s.key, name, ext, uis) != self._uis_shown:
            self._uis_shown = (s.key, name, ext, uis)
            while self.ui_buttons.count():
                button = self.ui_buttons.takeAt(0).widget()
                button.hide()  # (at once: deleteLater waits for the event loop)
                button.deleteLater()
            if len(uis) == 1:
                self.ui_buttons.addWidget(ui.button(f"Open {uis[0].title}", "window",
                                                    slot=lambda: self.window.open_ui(self.server, self.name, ext,
                                                                                     uis[0])))
            elif uis:  # one button, its menu listing them: a button for each would crowd the header
                button = ui.button("Open", "window")
                menu = QtWidgets.QMenu(button)
                menu.setToolTipsVisible(True)
                for u in uis:
                    action = menu.addAction(ui.icon("window"), u.title)
                    action.setToolTip(f"Its {u.kind}, in a window of its own")
                    action.triggered.connect(lambda *_, u=u: self.window.open_ui(self.server, self.name, ext, u))
                button.setMenu(menu)
                self.ui_buttons.addWidget(button)
        can, why_not = self.window.can_open(s)
        for i in range(self.ui_buttons.count()):
            button = self.ui_buttons.itemAt(i).widget()
            button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Fixed, QtWidgets.QSizePolicy.Policy.Fixed)  # (never cut)
            button.setEnabled(can)
            what = f"{uis[0].kind}" if len(uis) == 1 else "UIs (" + ", ".join(u.title for u in uis) + ")"
            button.setToolTip(why_not or f"{ext.title}'s {what} for it, in a window of its own (run with "
                                         f"{ext.python})")
        return why

    def show_device(self, s: Server, name: str) -> None:
        changed = (s, name) != (self.server, self.name)
        self.server, self.name = s, name
        d = s.device(name)
        status, word, sentence = device_state(d, s.origin == "local")
        h = self.header
        h.title.setText(name)
        h.pill.set(status, word)
        h.pill.show()
        what = ui.esc(d["type"]) if d else ("device listed in devices.toml" if s.origin == "remote" else "device")
        about = [x for x in ((d.get("address"), d.get("description") or d.get("doc")) if d else ()) if x]
        h.subtitle.setText(" · ".join([what, *(ui.esc(x) for x in about)]))
        f = self.facts
        config = server_file(s)
        editable = config is not None and config.suffix == ".toml"
        fix = f" &nbsp;<a href='edit'>Edit in {ui.esc(config.name)}...</a>" if editable and status == BAD else ""
        f.show_row(self.instrument, _badge(status, sentence) + fix)
        reachable = d is not None
        if d:
            st = d["status"]
            if st["busy"]:
                waiting = f", {st['queued']} more waiting" if st["queued"] else ""
                running = ui.esc(busy_with(st)) if st["busy"].startswith("$") else f"<code>{ui.esc(st['busy'])}</code>"
                activity = f"busy with {running}{waiting}" if st["busy"].startswith("$") else f"running {running}{waiting}"
            elif st.get("opening"):
                activity = "opening the instrument session"
            else:
                activity = "idle"
            f.show_row(self.activity, activity)
            f.show_row(self.requests, f"{st['calls']:,} handled · {st['errors']:,} failed")
        else:
            f.show_row(self.activity, None)
            f.show_row(self.requests, None)
        how = route(s.address, s.origin) if s.address else ""
        pid = f" (pid {s.pid})" if s.origin == "local" and s.pid else ""
        f.show_row(self.via, f"{ui.esc(s.name)}{pid} · {ui.muted(how)}" + (
            f"<br>{_badge(BUSY, outdated_text(s, f'A restart of {s.name} loads the new code.'))}"
            if s.outdated else ""))
        why = self._show_uis(s, name)
        f.show_row(self.extension, ui.esc(f"{d['extension']} {d.get('extension_version') or ''}".rstrip())
                   + (f"<br>{ui.muted(ui.esc(why))}" if why else "") if d and d.get("extension") else None)
        h.badge.setVisible(bool(d and d.get("simulated")))
        watching = {}
        reported = bool(s.probe) and s.probe["clients"] is not None
        for c in s.probe["clients"] if reported else ():
            streams = [sub.partition("/")[2] for sub in c.get("subscriptions", ()) if sub.startswith(name + "/")]
            if streams:
                watching[c["program"]] = watching.get(c["program"], []) + streams
        nobody = "no other program" if reported else "not reported (the server runs an older insthub)"
        f.show_row(self.watchers, "; ".join(f"{ui.esc(p)} ({', '.join(map(ui.esc, v))})" for p, v in watching.items())
                   or (ui.muted(nobody) if reachable else None))
        connected = bool(d and d["status"]["connected"])
        paused = bool(d and d["status"].get("paused"))
        self.connect_now.setEnabled(reachable and not connected and not paused)
        self.release.setEnabled(reachable and connected)
        self.release.setToolTip(RELEASE_TIP)
        can_pause, why_not = self.window.can_pause(d)
        self.pause.setEnabled(paused or can_pause)
        self.pause.setText("Resume" if paused else "Pause")
        self.pause.setToolTip(RESUME_TIP if paused else why_not or PAUSE_TIP)
        live_ok, why = self.window.can_view(s, d)
        self.live.setEnabled(reachable and live_ok)
        self.live.setToolTip("Live plots of its streams, in a window of their own" if live_ok else why)
        if self.pause.property("kind") != ("primary" if paused else None):  # a paused device stands out: Resume
            self.pause.setProperty("kind", "primary" if paused else None)
            self.pause.style().unpolish(self.pause)
            self.pause.style().polish(self.pause)
        self.pause.setIcon(ui.icon("start" if paused else "pause", "on_accent" if paused else None))
        self.edit_file.setVisible(editable)
        if editable:
            self.edit_file.setText(f"Edit in {config.name}...")

        preview = s.previews.get(name) if self.window.previews_on else None
        self.preview_box.setVisible(preview is not None)
        if preview is not None:
            stale = preview.age() > STALE
            self.preview.set_preview(preview, stale)
            rate = s.rates.get((name, preview.stream))
            when = f"last frame {ago(preview.age())} ago" if stale else _rate(rate)
            kind = d["streams"].get(preview.stream, {}).get("kind") if d else None
            self.preview_caption.setText(" · ".join(x for x in (preview.stream, kind, when) if x))

        now = time.time()
        streams = {n: st for n, st in d["streams"].items() if n != "state"} if d else {}  # state: its own tab
        ui.fill(self.streams, [[n, st["kind"] or "nothing yet", _rate(s.rates.get((name, n))),
                                f"{ago(now - st['time'])} ago" if st["time"] else "never",
                                st["subscribers"], st["doc"]] for n, st in sorted(streams.items())])
        tasks = sorted((d["tasks"] if d else {}).items())
        ui.fill(self.tasks, [[n, f"{t['interval']:g} s" if t["interval"] else "continuously", "",
                              f"{t['runs']:,}", t["errors"], t["last_error"] or ""] for n, t in tasks])
        if changed or list(self._switches) != [n for n, _ in tasks]:
            self._switches = {}
            for row, (task, _) in enumerate(tasks):
                switch = self._switches[task] = ui.Switch()
                switch.toggled.connect(lambda on, task=task: self.window.task_action(self.server, self.name, task,
                                                                                     bool(on)))
                cell = QtWidgets.QWidget()
                inner = QtWidgets.QHBoxLayout(cell)
                inner.setContentsMargins(10, 0, 10, 0)
                inner.addWidget(switch)
                inner.addStretch(1)
                self.tasks.setCellWidget(row, 2, cell)
            self.tasks.horizontalHeader().resizeSection(2, 90)
        for task, t in tasks:
            self._switches[task].set_quietly(t["enabled"])
            self._switches[task].setToolTip(
                f"{task} is {'on' if t['enabled'] else 'off'}; it does not run while the device is paused" if paused
                else f"{task} is {'running' if t['enabled'] else 'stopped'}; click to "
                     f"{'stop' if t['enabled'] else 'start'} it")
        state = s.probe["states"].get(name, {}) if s.probe else {}
        ui.fill(self.state, [[k, ui.short(v)] for k, v in state.items()])
        self.props.load(d, (s.key, name))  # (the same device also when a probe failed: d is None)
        self.commands.load(d, (s.key, name))
        if changed:
            self.recipes.head.back.setText(f"Recipes that use {name}")
            self.no_recipes.setText(
                f"No recipe uses {ui.esc(name)} yet. A recipe is a Python function you keep in a .py file in "
                f"<code>{ui.esc(recipes.folder())}</code>, to run by name; it is listed here when its code calls "
                f"<code>insthub.device(\"{ui.esc(name)}\")</code>. Or run a command in the Commands tab, then "
                "<b>Save as recipe...</b>")
        used_by = self.recipes.load(self.window.device_recipes(name), fresh=changed)
        counts = (len(d["properties"]) if d else 0, len(streams), len(tasks), len(state), len(d["commands"]) if d else 0,
                  used_by)
        for i, (title, count) in enumerate(zip(("Settings", "Streams", "Periodic tasks", "State", "Commands", "Recipes"),
                                               counts, strict=True)):
            self.tabs.setTabText(i, f"{title} ({count})" if count else title)
        if changed and d:  # open on the tab that has something to show
            self.tabs.setCurrentIndex(next((i for i, n in enumerate(counts) if n), 0))


# ---------------------------------------------------------------- Recipes
_EXAMPLE = '''\
# redpitaya.py, in your recipes folder
import insthub


def square(freq: float = 1e3, volt: float = 0.5):
    """Square wave out of OUT1."""
    rp = insthub.device("redpitaya")
    rp.sour_set(1, func="SQUARE", volt=volt, freq=freq)
    rp.tx_txt("OUTPUT1:STATE ON")
'''


class _NoRecipes(QtWidgets.QFrame):
    """The Recipes page while there is no recipe: what one is, and where to write one."""

    def __init__(self, page: RecipesPage):
        super().__init__()
        self.setProperty("card", True)
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(28, 26, 28, 26)
        box.setSpacing(10)
        box.addWidget(ui.label("No recipes yet", "h2"))
        text = ui.label(
            "A recipe is a Python function that you keep in a file, to run it by name: from here, from the page "
            "of each device it uses, with <code>insthub run NAME</code>, or from a script. Each public function "
            f"of a .py file in your recipes folder, <code>{ui.esc(recipes.folder())}</code>, is one. Or run a "
            "command on a device's page, then <b>Save as recipe...</b>", "muted", wrap=True, select=True)
        text.setTextFormat(Qt.TextFormat.RichText)
        box.addWidget(text)
        example = _code_box(language="python", gutter=False)
        example.setPlainText(_EXAMPLE.rstrip("\n"))
        example.setFixedHeight(_lines_high(example, len(_EXAMPLE.splitlines())))
        box.addWidget(example)
        buttons = QtWidgets.QHBoxLayout()
        buttons.setSpacing(8)
        self.new_button = ui.button("New recipe file...", "plus", kind="primary", slot=page.new_file,
                                    tip="A .py file in your recipes folder, opened here to write recipes in")
        buttons.addWidget(self.new_button)
        buttons.addWidget(ui.button("Open the recipes folder", "folder", slot=page.open_folder,
                                    tip="Write a .py file in it with your text editor (it is made if missing)"))
        buttons.addStretch(1)
        box.addSpacing(4)
        box.addLayout(buttons)
        box.addStretch(1)  # (any height to spare goes below, not between the lines)


class RecipesPage(_Page):
    """Every recipe this computer knows of (recipes.available()), a tile each in a section per
    file, with a search; one opened takes the whole page, under a way back to the tiles.  Your
    recipes folder."""

    def __init__(self, window: Manager):
        super().__init__("Recipes", scroll=False)
        self.window = window
        self.search = QtWidgets.QLineEdit()
        self.search.setPlaceholderText("Search recipes")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(ui.icon("search", "muted"), QtWidgets.QLineEdit.ActionPosition.LeadingPosition)
        self.search.setMinimumWidth(240)
        self.new_button = ui.button("New recipe file...", "plus", slot=self.new_file,
                                    tip=f"A .py file in your recipes folder, {recipes.folder()}, opened here to write "
                                        "recipes in")
        self.folder_button = ui.button("Open folder", "folder", slot=self.open_folder,
                                       tip=f"Your recipes folder, {recipes.folder()}: each .py file in it holds "
                                           "recipes")
        self.header.actions.addWidget(self.search)
        self.header.actions.addWidget(self.new_button)
        self.header.actions.addWidget(self.folder_button)
        self.view = _Recipes(window, _NoRecipes(self), every=True)
        self.view.opened.connect(self._opened)
        self.search.textChanged.connect(self.view.search)
        self.body.addWidget(self.view, 1)

    def _opened(self, recipe: bool) -> None:
        """A recipe opened (its own header, with the way back, takes this one's place) or closed."""
        self.header.setVisible(not recipe)
        self.top.setContentsMargins(28, 18 if recipe else 22, 28, 0 if recipe else 14)

    def sync(self, found: tuple | None) -> None:
        """Show every recipe, as recipes.available() found them (None: not known yet)."""
        count = self.view.load(found)
        files = len({r.file for r in found[0]}) if found else 0
        self.search.setVisible(bool(count))
        self.new_button.setVisible(found is None or bool(count))  # (else the page says what one is, with it)
        self.header.subtitle.setText(
            "Reading the recipes..." if found is None else
            "Snippets you keep as Python functions, to run by name" if not count else
            f"{_count(count, 'recipe')} in {_count(files, 'file')} · each runs in a process of its own · yours are "
            f"the .py files in <code>{ui.esc(recipes.folder())}</code>")

    def open_folder(self) -> None:
        """Open your recipes folder (made first, if it is missing)."""
        folder = recipes.folder()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.window.say(f"Cannot make {folder}: {e}", 8000)
            return
        if not open_path(folder):
            self.window.say(f"Cannot open {folder}")

    def new_file(self) -> None:
        """A new recipes file in your folder (made first, if it is missing), its name asked: what
        recipes writes at the top of one, then opened in a window of its own to write recipes in.
        A name a file has already is refused, as one that cannot hold recipes (_new_file_problem)."""
        folder = recipes.folder()
        name, ok = QtWidgets.QInputDialog.getText(self, "New recipe file", f"The name of the file, in {folder}:",
                                                  text="")
        if not ok or not name.strip():
            return
        path = folder / f"{name.strip().removesuffix('.py')}.py"
        why = _new_file_problem(name.strip(), path)
        if why:
            QtWidgets.QMessageBox.warning(self, "New recipe file", why)
            return
        try:
            recipes.write_source(path, recipes._NEW_FILE + "\n\n", None)  # (None: only while no file has the name)
        except (OSError, ValueError) as e:
            QtWidgets.QMessageBox.warning(self, "New recipe file", f"Cannot make {path}: {e}")
            return
        self.window.recipes_changed(file=path)
        opened = self.window.edit_file(path, kind="recipes")
        if opened is not None:
            opened.go_to(opened.code.blockCount())  # (where the first recipe goes)


def _new_file_problem(name: str, path: Path) -> str:
    """Why a new recipes file cannot be `path`, named `name` as typed ("" if it can): its name is
    a Python module's, as recipes files beside it import it; one that starts with _ holds no
    recipes (recipes.your_files); one that hides a module from the recipes, or a file that is
    there already, is not taken."""
    stem = path.stem
    if not stem.isidentifier() or keyword.iskeyword(stem) or Path(name).name != name:  # (no folder in it)
        return (f"“{name}” cannot be the name of a recipes file: it is used as the name of a Python module, so "
                "it is letters, digits and _, as lab or bench_2.")
    if stem.startswith("_"):
        return f"{path.name} would hold no recipes: insthub reads no file whose name starts with _."
    if path.exists() or path.is_symlink():
        return f"{path.parent} has a file {path.name} already: open it from its section, or choose another name."
    if recipes._hides_module(path):
        return (f"{path.name} would hide Python's module {stem} from your recipes, which import from their own "
                "folder first: choose another name.")
    return ""


# ---------------------------------------------------------------- AI agents and Settings
def _claude(*args: str) -> subprocess.CompletedProcess:
    """Run Claude Code's command line (`claude mcp ...`)."""
    return subprocess.run(["claude", *args], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)


def _copyable(window: Manager, text: str) -> QtWidgets.QWidget:
    line = QtWidgets.QLineEdit(text)
    line.setProperty("role", "code")
    line.setReadOnly(True)
    line.setCursorPosition(0)
    copy = ui.button("Copy", "copy", tip="Copy to the clipboard", slot=lambda: window.copy(text))
    row = QtWidgets.QWidget()
    layout = QtWidgets.QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    layout.addWidget(line, 1)
    layout.addWidget(copy)
    return row


class AgentsPage(_Page):
    """AI agents on the bus: giving one access through `insthub mcp`, and which are connected now."""

    def __init__(self, window: Manager):
        super().__init__("AI agents")
        self.window = window
        self._asking = False
        self.header.subtitle.setText(
            "An AI agent such as Claude Code can use the instruments through <code>insthub mcp</code>: list them, "
            "read their documentation, call commands, set properties and take live traces. While it does, it is "
            "listed among the programs connected to a server, and the tray says when one starts. A device you "
            "pause stays paused for agents too: they see it, and are told not to resume it.")
        command = mcp_command()
        self.add = ["mcp", "add", "--scope", "user", "insthub", "--", *command]

        claude, box = ui.card()
        head = QtWidgets.QHBoxLayout()
        head.addWidget(ui.label("Claude Code", "h2"))
        head.addStretch(1)
        self.setup = ui.button("Set up", "check", kind="primary", tip="Runs: " + shlex.join(["claude", *self.add]),
                               slot=lambda: self._run("Setting up insthub for Claude Code", self.add))
        self.remove = ui.button("Remove", "trash", tip="Runs: claude mcp remove --scope user insthub",
                                slot=lambda: self._run("Removing insthub from Claude Code",
                                                       ["mcp", "remove", "--scope", "user", "insthub"]))
        head.addWidget(self.setup)
        head.addWidget(self.remove)
        box.addLayout(head)
        self.status = ui.label("", wrap=True)
        self.status.setTextFormat(Qt.TextFormat.RichText)
        box.addWidget(self.status)
        box.addWidget(ui.label("The command it runs:", "small"))
        box.addWidget(_copyable(window, shlex.join(["claude", *self.add])))

        other, box2 = ui.card()
        box2.addWidget(ui.label("Other agents", "h2"))
        box2.addWidget(ui.label("Claude Desktop and other MCP clients take this in their own settings "
                                "(docs/agents.md explains the rest):", "muted", wrap=True))
        box2.addWidget(_copyable(window, json.dumps({"mcpServers": {"insthub": {"command": command[0],
                                                                                "args": command[1:]}}})))
        now, box3 = ui.card()
        box3.addWidget(ui.label("Connected now", "h2"))
        self.connected = ui.label("", wrap=True)
        self.connected.setTextFormat(Qt.TextFormat.RichText)
        box3.addWidget(self.connected)
        for widget in (claude, other, now):
            self.body.addWidget(widget)
        self.body.addStretch(1)

    def check(self) -> None:
        """Ask Claude Code whether it has insthub (in a worker: it starts `insthub mcp` to check it)."""
        self.show_connected()
        if shutil.which("claude") is None:
            self.status.setText("Not installed here (there is no <code>claude</code> command); other agents take "
                                "the settings below.")
            self.setup.hide()
            self.remove.hide()
            return
        if self._asking:
            return
        self._asking = True
        self.status.setText("asking...")
        self.setup.hide()
        self.remove.hide()
        self.window.submit(self.window.actions, lambda: _claude("mcp", "get", "insthub").returncode == 0,
                           self._answered, self._failed)

    def _answered(self, registered: bool) -> None:
        self._asking = False
        self.status.setText(_badge(GOOD, "set up, for all your projects") if registered else "not set up yet")
        self.setup.setVisible(not registered)
        self.remove.setVisible(registered)

    def _failed(self, exc) -> None:
        self._asking = False
        self.status.setText(f"cannot ask it: {ui.esc(exc)}")

    def _run(self, doing: str, args: list[str]) -> None:
        def run():
            result = _claude(*args)
            if result.returncode != 0:
                raise BusError((result.stderr or result.stdout).strip() or f"exit status {result.returncode}")

        self.window.act(doing, run, f"{doing}: done", after=self.check)

    def show_connected(self) -> None:
        agents = self.window.agents()
        self.connected.setText("<br>".join(f"{ui.esc(name)} (pid {pid}), using {', '.join(map(ui.esc, servers))}"
                                           for pid, (name, servers) in agents.items())
                               or ui.muted("No agent is connected right now."))


def _setting(title: str, detail: str, *controls) -> QtWidgets.QWidget:
    """A row of a settings card: a title, a line of detail under it (`row.hint`), controls on the right."""
    row = QtWidgets.QWidget()
    layout = QtWidgets.QHBoxLayout(row)
    layout.setContentsMargins(0, 6, 0, 6)
    layout.setSpacing(10)
    text = QtWidgets.QVBoxLayout()
    text.setSpacing(2)
    text.addWidget(ui.label(title))
    row.hint = ui.label(detail, "small", wrap=True, select=True)
    row.hint.setTextFormat(Qt.TextFormat.RichText)
    row.hint.setVisible(bool(detail))
    text.addWidget(row.hint)
    layout.addLayout(text, 1)
    for control in controls:
        layout.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
    return row


class SettingsPage(_Page):
    THEMES = (("system", "Same as the desktop"), ("light", "Light"), ("dark", "Dark"))

    def __init__(self, window: Manager):
        super().__init__("Settings")
        self.window = window
        settings = window.settings
        self.header.subtitle.setText("How this window looks and behaves. Your servers are not affected.")

        self.outdated_card, box0 = ui.card()  #: first on the page, shown while this window runs older code
        self.outdated = ui.label("", wrap=True, select=True)
        self.outdated.setTextFormat(Qt.TextFormat.RichText)
        box0.addWidget(self.outdated)
        self.outdated_card.hide()
        self.outdated.hide()

        look, box = ui.card()
        box.addWidget(ui.label("Appearance", "h2"))
        self.theme = QtWidgets.QComboBox()
        for key, text in self.THEMES:
            self.theme.addItem(text, key)
        self.theme.currentIndexChanged.connect(self._theme_chosen)
        box.addWidget(_setting("Theme", "", self.theme))
        self.previews = ui.Switch(window.previews_on)
        self.previews.toggled.connect(lambda on: (settings.setValue("previews", bool(on)), window.render()))
        box.addWidget(_setting("Live previews on tiles", "The last frame each device published, fetched once a "
                               "second. Fetching it never makes an instrument acquire.", self.previews))

        tray, box2 = ui.card()
        box2.addWidget(ui.label("Notifications and startup", "h2"))
        self.notify = ui.Switch(settings.value("notify", True, type=bool))
        self.notify.toggled.connect(lambda on: settings.setValue("notify", bool(on)))
        box2.addWidget(_setting("Notify me when something breaks", "A device loses its instrument, a server stops "
                                "answering or a service fails; also when an AI agent starts.", self.notify))
        self.login = ui.Switch(launcher.autostart())
        self.login.toggled.connect(lambda on: launcher.set_autostart(bool(on)))
        self.login_row = _setting("Start this window at login, in the tray", "Runs <code>insthub gui --tray</code> "
                                  "when you log in. Each server has its own Starts at login switch, on its page.",
                                  self.login)
        box2.addWidget(self.login_row)
        self.menu_add = ui.button("Add", "plus", tip="Add insthub to the applications menu and the desktop",
                                  slot=self._install)
        self.menu_remove = ui.button("Remove", "trash", tip="Remove the launcher (and Start at login)",
                                     slot=self._uninstall)
        self.menu_row = _setting("In the applications menu", "So that insthub starts from an icon; on GNOME, "
                                 "right-click it in the dock to pin it.", self.menu_add, self.menu_remove)
        box2.addWidget(self.menu_row)
        if not sys.platform.startswith("linux"):
            self.login_row.hide()
            self.menu_row.hide()

        files, box3 = ui.card()
        box3.addWidget(ui.label("Files", "h2"))
        self.paths: dict[str, QtWidgets.QLabel] = {}
        for key, title in (("runtime", "Running servers"), ("devices", "Devices on other computers"),
                           ("services", "Background services"), ("settings", "Settings of this window")):
            open_button = ui.button("Open", "folder" if key in ("runtime", "services") else "file",
                                    slot=lambda key=key: self._open(key),
                                    tip="In your file manager" if key in ("runtime", "services") else
                                    "In your text editor")
            extra = [ui.button("Add...", "plus", tip="Add devices of a server on another computer",
                               slot=window.remote_dialog),
                     ui.button("Edit", "edit", tip="Here, in colour, with what it may hold offered as you type",
                               slot=self._edit_devices)] if key == "devices" else []
            row = _setting(title, "", *extra, open_button)
            self.paths[key] = row.hint
            box3.addWidget(row)

        exts, box5 = ui.card()
        box5.addWidget(ui.label("Extensions", "h2"))
        box5.addWidget(ui.label("Folders that add drivers, and windows, for their instruments; each has an "
                                "<code>insthub-extension.toml</code>. New server offers their devices.", "small",
                                wrap=True))
        self.ext_rows = QtWidgets.QVBoxLayout()  # one per extension (see _show_extensions)
        self.ext_rows.setSpacing(0)
        box5.addLayout(self.ext_rows)
        box5.addWidget(ui.button("Add folder...", "plus", tip="Add an extension's folder to your list (the same as "
                                 "insthub ext add FOLDER)", slot=self._add_extension), 0, Qt.AlignmentFlag.AlignLeft)

        about, box4 = ui.card()
        box4.addWidget(ui.label("About", "h2"))
        version = QtCore.qVersion()
        box4.addWidget(ui.label(f"insthub {__version__} · Python {sys.version.split()[0]} "
                                f"(<code>{ui.esc(sys.executable)}</code>) · {BINDING} on Qt {version}", "small",
                                wrap=True, select=True))
        for widget in (self.outdated_card, look, tray, files, exts, about):
            self.body.addWidget(widget)
        self.body.addStretch(1)

    def show_outdated(self, reasons: list[str]) -> None:
        """Say that this window runs older insthub code than the disk holds, and why (extensions.outdated_here),
        or nothing when it does not."""
        quit_how = "Quit in its tray menu" if self.window.tray is not None else "close it"
        self.outdated.setText(_badge(BUSY, f"This window runs older insthub code: {'; '.join(reasons)}.") +
                              f" To load the new code, quit it ({quit_how}) and start it again; your servers "
                              "keep running." if reasons else "")
        self.outdated.setVisible(bool(reasons))
        self.outdated_card.setVisible(bool(reasons))

    def show_notice(self) -> None:
        """Show this page at its top, where it says that this window runs older code (the sidebar's link)."""
        self.window.show_page("settings")
        self.scroll.verticalScrollBar().setValue(0)

    def _theme_chosen(self) -> None:
        self.window.settings.setValue("theme", self.theme.currentData())
        self.window.apply_theme()

    def _locations(self) -> dict[str, Path]:
        return {"runtime": registry.runtime_dir(), "devices": registry.devices_file(), "services": service.unit_dir(),
                "settings": Path(self.window.settings.fileName())}

    def _open(self, key: str) -> None:
        path = self._locations()[key]
        if key == "devices" and not self._devices_file(path):
            return
        if not path.exists():
            self.window.say(f"{path} does not exist yet")
        elif not open_path(path):
            self.window.say(f"cannot open {path}")

    def _edit_devices(self) -> None:
        """devices.toml in a window of its own (made first, if it is missing)."""
        path = self._locations()["devices"]
        if self._devices_file(path):
            self.window.edit_file(path, kind="devices")

    def _devices_file(self, path: Path) -> bool:
        """Make devices.toml if it is missing, with a few lines that say what it holds; False if it
        cannot be made (said)."""
        if path.exists():
            return True
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# Devices on other computers, found by name from this one:\n#\n# [devices]\n"
                            '# awg = "tcp://192.168.1.20:8701"\n')
        except OSError as e:
            self.window.say(f"Cannot make {path}: {e}", 8000)
            return False
        return True

    def _install(self) -> None:
        self.window.act("Adding insthub to the applications menu", lambda: launcher.install(desktop=True),
                        "insthub is in the applications menu", after=self.sync)

    def _uninstall(self) -> None:
        self.window.act("Removing the launcher", launcher.uninstall, "launcher removed", after=self.sync)

    def _find_extensions(self) -> None:
        self.window.submit(self.window.actions, extensions.discover, self._show_extensions)  # (it asks systemd)

    def _show_extensions(self, found: list) -> None:
        """A row per extension: what it is, where it was found, and what is wrong with it."""
        while self.ext_rows.count():
            row = self.ext_rows.takeAt(0).widget()
            row.hide()  # (at once: deleteLater waits for the event loop)
            row.deleteLater()
        for ext in found:
            kind, _, name = ext.source.partition(":")
            where = {"insthub": "comes with insthub", "added": "in your list", "service": f"used by the service {name}",
                     "server": f"used by the server {name}, running here"}.get(kind, ext.source)
            detail = " · ".join(ui.esc(x) for x in (ext.id, ext.version, where) if x) + \
                f"<br><code>{ui.esc(ext.folder)}</code>"
            if ext.error:
                detail += "<br>" + _badge(BAD, ext.error)
            elif ext.hidden_by:
                detail += f"<br>Not used: the one in <code>{ui.esc(Path(ext.hidden_by).parent)}</code> has its id"
            remove = [ui.button("Remove", "trash", tip="Take it off your list (the folder stays as it is)",
                                slot=lambda folder=ext.folder: self._remove_extension(folder))] \
                if ext.source == "added" else []
            self.ext_rows.addWidget(_setting(ext.title or ext.folder.name, detail, *remove))

    def _add_extension(self) -> None:
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "An extension's folder", str(Path.home()))
        if not path:
            return
        try:
            ext = extensions.add_folder(path)
        except ValueError as e:
            QtWidgets.QMessageBox.warning(self, "Add an extension", str(e))
            return
        self.window.say(f"Added {ext.title or ext.folder}" + (f"; it cannot be used yet: {ext.error}" if ext.error
                                                              else ""), 8000)
        self._find_extensions()

    def _remove_extension(self, folder: Path) -> None:
        try:
            removed = extensions.remove_folder(folder)
        except ValueError as e:
            self.window.say(str(e), 8000)
            return
        self.window.say(f"Took {', '.join(removed)} off your extensions")
        self._find_extensions()

    def sync(self) -> None:
        settings = self.window.settings
        blocked = self.theme.blockSignals(True)
        self.theme.setCurrentIndex(max(0, self.theme.findData(settings.value("theme", "system"))))
        self.theme.blockSignals(blocked)
        self.previews.set_quietly(self.window.previews_on)
        self.notify.set_quietly(settings.value("notify", True, type=bool))
        self.login.set_quietly(launcher.autostart())
        installed = (launcher.data_dir() / "applications" / f"{launcher.APP_ID}.desktop").is_file()
        self.menu_add.setText("Update" if installed else "Add")
        self.menu_remove.setVisible(installed)
        for key, path in self._locations().items():
            self.paths[key].setText(f"<code>{ui.esc(path)}</code>")
            self.paths[key].show()
        self._find_extensions()


# ---------------------------------------------------------------- the frame of the window
class Sidebar(QtWidgets.QWidget):
    def __init__(self, window: Manager):
        super().__init__()
        self.setObjectName("sidebar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setFixedWidth(224)
        logo = QtWidgets.QLabel()
        logo.setPixmap(QtGui.QIcon(str(launcher.ICON)).pixmap(28, 28))
        brand = QtWidgets.QHBoxLayout()
        brand.setSpacing(10)
        brand.addWidget(logo)
        brand.addWidget(ui.label("insthub", "brand"))
        brand.addStretch(1)
        self.nav = {name: ui.NavButton(text, icon) for name, text, icon in (
            ("devices", "Devices", "devices"), ("servers", "Servers", "servers"), ("recipes", "Recipes", "recipe"),
            ("agents", "AI agents", "agents"), ("settings", "Settings", "settings"))}
        group = QtWidgets.QButtonGroup(self)
        group.setExclusive(True)
        for name, button in self.nav.items():
            group.addButton(button)
            button.clicked.connect(lambda *_, name=name: window.show_page(name))
        self.summary = ui.label("", "small", wrap=True)
        self.summary.setTextFormat(Qt.TextFormat.RichText)
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.summary.linkActivated.connect(lambda *_: window.settings_page.show_notice())  # (this window is out of date)
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(14, 18, 14, 14)
        box.setSpacing(2)
        box.addLayout(brand)
        box.addSpacing(18)
        for name in ("devices", "servers", "recipes", "agents"):
            box.addWidget(self.nav[name])
        box.addStretch(1)
        box.addWidget(self.summary)
        box.addSpacing(10)
        box.addWidget(self.nav["settings"])

    def select(self, name: str) -> None:
        self.nav[name].setChecked(True)

    def sync(self, servers: list[Server], agents: int, scanned: bool, outdated: list[str] = ()) -> None:
        """Show the counts and what is wrong; `outdated`: why this window runs older code, if it does."""
        total = sum(len(s.device_names()) for s in servers)
        broken_devices = sum(1 for s in servers if s.probe for d in s.probe["devices"].values()
                             if device_state(d)[0] == BAD)
        broken_servers = sum(1 for s in servers if server_state(s)[0] == BAD)
        self.nav["devices"].set_count(str(total) if scanned else "", alert=bool(broken_devices))
        self.nav["servers"].set_count(str(len(servers)) if scanned else "", alert=bool(broken_servers))
        self.nav["agents"].set_count(str(agents) if agents else "")
        running = sum(1 for s in servers if s.origin != "service")
        lines = [f"{_count(running, 'server')} · {_count(total, 'device')}"]
        if agents:
            lines.append(f"{_count(agents, 'AI agent')} connected")
        paused = sum(1 for s in servers if s.probe for d in s.probe["devices"].values() if d["status"].get("paused"))
        if paused:
            lines.append(_badge(PAUSED, f"{paused} paused"))
        if broken_devices:
            lines.append(_badge(BAD, f"{broken_devices} not connected"))
        if broken_servers:
            lines.append(_badge(BAD, f"{_count(broken_servers, 'server')} in trouble"))
        if outdated:
            lines.append(f"<span style='color:{ui.STATUS[BUSY]}'>&#9679;</span>&nbsp;"
                         "<a href='settings'>This window runs older code</a>")
        self.summary.setText("<br>".join(lines))


# ---------------------------------------------------------------- a file, in a window of its own
FILE_POLL_MS = 1000  #: how often a file open in its window is looked at, for changes made elsewhere
PROBLEMS_SHOWN = 3  #: problems listed under a file's text, at most (each is underlined in it)
_LANGUAGES = {".py": "python", ".toml": "toml"}


def _read_text(path: Path) -> tuple:
    """(the file's stamp (recipes.stamp), taken first; its text): a .py file as Python reads it (its
    coding line and BOM honoured), any other as UTF-8 with its own line ends (tomlfile.read).
    Raises OSError, or ValueError and SyntaxError for a file that cannot be read as text."""
    stamp = recipes.stamp(path)
    data = path.read_bytes()
    return stamp, recipes._decoded(data) if path.suffix == ".py" else data.decode("utf-8")


def _write_text(path: Path, text: str, stamp) -> tuple:
    """Write all of a file that is not Python (TOML) as tomlfile.write() does: in one step, as UTF-8,
    a link kept (its target is written), its permissions and group kept, a file that is read-only
    not written; and only if it is still the version `stamp` says (None: there is no such file),
    else ValueError "x changed on disk", and nothing is written.  Its line ends are those of
    `text` (CodeEdit.text_for_save: those it had).  Returns its new stamp."""
    now = recipes.stamp(path)
    if now != stamp:
        why = "a file of that name was made meanwhile" if stamp is None else \
            "it is not there any more" if now is None else "since it was read"
        raise ValueError(f"{path.name} changed on disk ({why}): nothing was written")
    tomlfile.write(path, text)
    return recipes.stamp(path)


class FileEditor(QtWidgets.QDialog):
    """A file in a window of its own, to read and change all of it: a recipes file (`kind`
    "recipes"), a server's file ("server": its .toml config, or its .py), devices.toml
    ("devices"), any other (""): in colour (editor.CodeEdit), its lines numbered, what it may hold
    offered as you type (complete.py: the devices the window knows, insthub's keys, the drivers the
    extensions offer and their arguments), and what is wrong underlined and listed below it (a
    click goes there).  One per file: Manager.edit_file.

    Save (Ctrl+S) writes it in one step if the file is still the version shown; else it asks
    first (it was changed elsewhere meanwhile).  A .py file is written by recipes.write_source
    (its encoding, BOM and line ends kept), any other by tomlfile.write (UTF-8, its line ends
    kept): a link stays a link, a file that is read-only is not written (nor a recipes file
    another user may change: _read_only, then it is only shown).  Then the window takes it in:
    recipes are read again, a server that runs the file may be restarted (it asks), devices.toml
    is read again.  It looks at the file every second (FILE_POLL_MS): a change made elsewhere is
    shown at once while nothing is edited here; else a bar says so (Reload, Keep mine).  Closing it
    with edits not saved asks first (Manager.ask_unsaved), as quitting the window does."""

    def __init__(self, window: Manager, path: Path, kind: str = ""):
        super().__init__(window, Qt.WindowType.Window)
        stamp, text = _read_text(path)  # (first: what cannot be read is not opened; edit_file says why)
        self.window, self.path, self.kind = window, path, kind
        self.key = self.key_of(path)
        self._stamp = stamp  # the file's stamp when the text shown was read, or last written
        self._clean = text  # that text (what the checks of `insthub check` are about)
        self._kept_over: tuple | None = None  # Keep mine: (the file's stamp then,): a later change is said again
        self._marks: list = []  # what `insthub check` says of a recipes file (complete.Problem)
        self._made: tuple = (None, None)  # (what the completions were made from, their source)
        self._text = ""  # the text completions were last asked for (_args_of reads its tables)
        self._tables: tuple = ("", {})  # (a text, its [devices] tables): of the last text that could be read
        self._servers_seen: tuple = (-math.inf, [])  # (when, the servers that run this file)
        self._asked = False  # (closing without asking: the window asked, or quits)
        self._locked = _read_only(path, others=kind == "recipes")  # (the file's: not yours to write)
        self._read_only = self._locked or editor.unkeepable(text)  # (that, or what its text holds: see _shown)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(f"{path.name}[*] - insthub")  # ([*]: a mark while it has changes not saved)
        self.resize(900, 640)

        self.header = h = _Header(path.name)
        h.title.setProperty("role", "h2")
        h.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        h.badge.set_text("READ-ONLY")
        h.badge.setToolTip(f"It cannot be changed here: {self._read_only}")
        h.badge.setVisible(bool(self._read_only))
        h.subtitle.setText(" · ".join(ui.esc(x) for x in (path.parent, self._what()) if x))
        self.open_button = ui.button("Open in your editor", "edit", tip=f"{path.name}, in your text editor",
                                     slot=self.open_outside)
        self.save_button = ui.button("Save", "check", kind="primary", tip="Write it to its file (Ctrl+S)",
                                     slot=self.save)
        self.save_button.setVisible(not self._read_only)
        for button in (self.open_button, self.save_button):
            h.actions.addWidget(button)
        self.disk = _DiskBar(self.reload, self.keep_mine, "it", "the file as it is now")
        language = _LANGUAGES.get(path.suffix.lower(), "text")
        self.code = editor.CodeEdit(language, read_only=bool(self._read_only), source=self._complete,
                                    checker=self._check, accept_on_enter=language != "toml")  # (TOML: a value
        #   typed, as points = 100, is often the start of one offered, 1000: Enter starts a line, Tab takes one)
        self.code.setAccessibleName(path.name)
        self.code.read_only_reason = self._read_only
        self.code.saveRequested.connect(self.save)
        self.code.dirtyChanged.connect(lambda *_: self._edited())
        self.problems = ui.label("", "small", wrap=True)  # (a link per problem: a click goes there)
        self.problems.setTextFormat(Qt.TextFormat.RichText)
        self.problems.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse
                                              | Qt.TextInteractionFlag.TextSelectableByMouse)
        self.problems.linkActivated.connect(self._go_to_problem)
        self.problems.hide()
        self.status = ui.label("", "small", wrap=True, select=True)
        self.close_button = ui.button("Close", tip="Close this window (it asks first about changes not saved)",
                                      slot=self.close)
        for button in (self.open_button, self.save_button, self.close_button):
            button.setAutoDefault(False)  # (Enter belongs to the text)
        bottom = QtWidgets.QHBoxLayout()
        bottom.setSpacing(10)
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignBottom)
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(22, 18, 22, 16)
        box.setSpacing(10)
        box.addWidget(self.header)
        box.addWidget(self.disk)
        box.addWidget(self.code, 1)
        box.addWidget(self.problems)
        box.addLayout(bottom)
        for keys, slot in ((QtGui.QKeySequence.StandardKey.Save, self.save),
                           (QtGui.QKeySequence.StandardKey.Close, self.close)):  # (Ctrl+S also with the
            action = QAction(self)                                             # focus on a button)
            action.setShortcut(QtGui.QKeySequence(keys))
            action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            action.triggered.connect(lambda *_, slot=slot: slot())
            self.addAction(action)
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(FILE_POLL_MS)
        self._timer.timeout.connect(self._look)
        self._scroll = QtCore.QTimer(self)  # (once it is laid out: see go_to)
        self._scroll.setSingleShot(True)
        self._scroll.timeout.connect(self._scroll_to_cursor)
        self._shown(stamp, text)

    @staticmethod
    def key_of(path: Path) -> str:
        """What a file is known by, whatever the path to it: one window per file."""
        try:
            real = path.expanduser().resolve()
        except (OSError, RuntimeError):
            real = path.expanduser().absolute()
        return os.path.normcase(str(real))

    # -- what callers use ----------------------------------------------------------
    def go_to(self, line: int, col: int = 0) -> None:
        """Put the cursor on line `line` (from 1), at column `col` (from 0), the line near the top."""
        doc = self.code.document()
        block = doc.findBlockByNumber(max(0, min(int(line) - 1, doc.blockCount() - 1)))
        cursor = QtGui.QTextCursor(block)
        cursor.setPosition(block.position() + min(editor._u16(block.text(), max(0, col)), block.length() - 1))
        self.code.setTextCursor(cursor)
        self.code.setFocus(Qt.FocusReason.OtherFocusReason)
        self._scroll_to_cursor()
        self._scroll.start(0)

    def save(self) -> bool:
        """Write the text into its file (Save, Ctrl+S): see the class docstring.  What stops it is
        said at the bottom.  Returns whether it is saved now (or had nothing to save)."""
        try:
            why = self._save()
        except Exception as e:  # (logged, and said: an exception would end the window, and what is typed)
            logging.getLogger("insthub").exception("saving %s failed", self.path)
            why = ui.error_text(e)
        if why:
            self._say(f"Not saved: {why}", error=True)
        return not why

    def reload(self) -> None:
        """The file as it is now (the bar's Reload): the edits here are thrown away."""
        try:
            stamp, text = _read_text(self.path)
        except (OSError, ValueError, SyntaxError) as e:
            self._say(f"Cannot read {self.path.name}: {getattr(e, 'strerror', None) or e}", error=True)
            return
        self._shown(stamp, text, keep_place=True)
        self._say(f"Reloaded {self.path.name}")

    def keep_mine(self) -> None:
        """Keep the edits, although the file changed on disk (the bar's Keep mine): saving asks first."""
        self._kept_over = (recipes.stamp(self.path),)  # (a tuple: the file may be gone, its stamp None)
        self.disk.hide()
        self._say("Your changes are kept: saving asks before it writes them over the file as it is now")

    def open_outside(self) -> None:
        if not open_path(self.path):
            self._say(f"Cannot open {self.path} in another program", error=True)

    def close_now(self) -> None:
        """Close without asking (the window asked already, or quits)."""
        self._asked = True
        self.close()

    # -- the text and the file -----------------------------------------------------
    def _what(self) -> str:
        """What the file is, in a few words, under its name."""
        if self.kind == "recipes":
            return "your recipes" if recipes._same_file(self.path.parent, recipes.folder()) else "recipes"
        if self.kind == "server":
            names = ", ".join(dict.fromkeys(s.name for s in self._servers()))
            what = "the code" if self.path.suffix == ".py" else "the config"
            return f"{what} of {names}" if names else f"{what} of a server"
        return "devices on other computers, found by name from here" if self.kind == "devices" else ""

    def _shown(self, stamp, text: str, keep_place: bool = False) -> None:
        """Show the file's text as read with `stamp`: not dirty, no bar; read-only if it holds what
        the editor cannot keep as it is (editor.unkeepable)."""
        self._stamp, self._clean, self._kept_over = stamp, text, None
        if self.code.is_dirty() or text != self.code.text_for_save():
            self.code.load_text(text, keep_place=keep_place)
        why = self._locked or editor.unkeepable(text)
        if why != self._read_only or (why and not self.code.isReadOnly()):
            self._read_only = why
            self.code.setReadOnly(bool(why))
            self.code.read_only_reason = why
            self.header.badge.setToolTip(f"It cannot be changed here: {why}")
            self.header.badge.setVisible(bool(why))
            self.save_button.setVisible(not why)
        if why and not self._locked:
            self._say(f"Read-only: {why}")
        if self.kind == "recipes":
            self._marks = _marks(self.path, (1, text.count("\n") + 1), text)
        self.disk.say(self.path, False)
        self.code.check_now()
        self._edited()

    def _look(self) -> None:
        """Look at the file (every FILE_POLL_MS): changed elsewhere, it is shown as it is now while
        nothing is edited here; else the bar says so (not again after Keep mine, until it changes
        again)."""
        now = recipes.stamp(self.path)
        if now == self._stamp:
            self.disk.say(self.path, False)
            return
        if now is not None and not self.code.is_dirty():
            try:
                stamp, text = _read_text(self.path)
            except (OSError, ValueError, SyntaxError):
                stamp = None  # (not text now, or not readable: the bar says that it changed)
            if stamp == now:  # (else it changed again while it was read: looked at again in a second)
                self._shown(stamp, text, keep_place=True)
                return
            if stamp is not None:
                return
        self.disk.say(self.path, (now,) != self._kept_over, gone=now is None)

    def _save(self) -> str:
        """Write the text, if the file is still the version shown (else ask first); then the window
        takes it in (_saved).  Returns why it is not saved ("" if it is, or had nothing to save)."""
        name = self.path.name
        if self._read_only:
            return f"it cannot be changed here: {self._read_only}"
        if not self.code.is_dirty():
            return ""
        stamp, now = self._stamp, recipes.stamp(self.path)
        if now != stamp:  # changed elsewhere since it was read: ask (Keep mine said it would)
            gone = now is None
            if not self.window.confirm(
                    f"Write {name} again?" if gone else f"Save over {name}?",
                    f"{name} is not on disk any more.\n\nWrite your version of it again?" if gone else
                    f"{name} changed on disk after it was read here.\n\nWrite your version over it? What was "
                    "changed there is then lost; Cancel, then Reload, to see it first.",
                    "Write it" if gone else "Save over", self):
                return f"{name} changed on disk, and was not written over"
            stamp = now
        text = self.code.text_for_save()
        try:
            if self.path.suffix == ".py":
                stamp = recipes.write_source(self.path, text, stamp)
            else:
                stamp = _write_text(self.path, text, stamp)
        except ValueError as e:
            if "changed on disk" in str(e):
                self._look()  # (the bar)
            return str(e)
        except OSError as e:
            return f"{e.strerror}: {e.filename}" if e.strerror and e.filename else str(e) or type(e).__name__
        self._stamp, self._clean, self._kept_over = stamp, text, None
        self.code.mark_saved()
        self.disk.say(self.path, False)
        self._say(f"Saved {name}")
        self._saved()
        return ""

    def _saved(self) -> None:
        """The file was written: the window takes it in, as what it is (`kind`)."""
        if self.kind == "recipes":
            self._marks = _marks(self.path, (1, self._clean.count("\n") + 1), self._clean)
            self.code.check_now()
            self.window.recipes_changed(file=self.path)  # (its tiles, and a recipe of it open, now)
        elif self.kind == "devices":
            self.window.refresh()
        elif self.kind == "server":
            self._offer_restart()

    def _servers(self) -> list:
        """The servers the window knows that run this file (looked for at most once a second)."""
        when, found = self._servers_seen
        if time.monotonic() - when > 1:
            found = [s for s in self.window.servers.values()
                     if (f := server_file(s)) is not None and recipes._same_file(f, self.path)]
            self._servers_seen = time.monotonic(), found
        return found

    def _offer_restart(self) -> None:
        """After a server's file is saved: restart a server that runs it, if you say so (one the
        window can restart: a service, or one it started); else say how the change comes into use.
        A file that is wrong as saved (not TOML, a key config refuses, not Python) is no restart's:
        the server would stop, and not start again from it."""
        self._servers_seen = (-math.inf, [])
        name = self.path.name
        # (a service that does not run reads the file when it starts: nothing to restart)
        running = [s for s in self._servers() if s.origin == "local"]
        problems = complete.python_problems(self._clean) if self.path.suffix == ".py" else \
            complete.toml_problems(self._clean, "server")
        errors = [p for p in problems if p.severity == "error"]
        if running and errors:
            self._say(f"Saved {name}, but line {errors[0].line}: {errors[0].message}: not restarted, as "
                      f"{', '.join(dict.fromkeys(s.name for s in running))} could not start from it", error=True)
            return
        for s in running:
            if not (s.service or self.window.started_here(s.pid)):
                self._say(f"Saved {name}; restart {s.name} where you started it, to use it")
            elif self.window.confirm(f"Restart {s.name}?", f"Saved {name}. Restart {s.name} now, to use it?\n\n"
                                     "Programs using it get an error for calls under way, then reconnect by "
                                     "themselves.", "Restart now", self):
                self.window.restart_server(s, after=f"saved {name}")
            else:
                self._say(f"Saved {name}; restart {s.name} to use it")

    def _edited(self) -> None:
        """The text has edits not saved, or no longer has."""
        dirty = self.code.is_dirty()
        h = self.header
        if dirty and h.pill.isHidden():
            h.pill.set(BUSY, "edited")
            self.status.clear()
        h.pill.setVisible(dirty)
        self.save_button.setEnabled(dirty)
        self.setWindowModified(dirty)  # (the title's mark: in the taskbar too)

    def unsaved_copy(self) -> tuple | None:
        """(its file, its text) while it has edits not saved: the copy the window keeps when the
        program ends without asking (Manager._shutdown)."""
        return (self.path, self.code.text_for_save()) if self.code.is_dirty() else None

    def _say(self, text: str, error: bool = False) -> None:
        self.status.setText(text)
        if self.status.property("role") != ("error" if error else "small"):
            self.status.setProperty("role", "error" if error else "small")
            self.status.style().unpolish(self.status)
            self.status.style().polish(self.status)

    # -- completions and problems ----------------------------------------------------
    def _complete(self, text: str, pos: int, explicit: bool):
        """What the text offers here (complete.py), from what the window knows now."""
        self._text = text
        source = self._source()
        return source(text, pos, explicit) if source is not None else None

    def _source(self):
        """The completions' source for this file: made anew only when what it is made from changed
        (the devices described, the drivers offered), so that it keeps its cache."""
        if self.code.language == "python":
            key = self.window.python_context((), str(self.path))
            same = key is self._made[0]
        elif self.kind in ("server", "devices") and self.code.language == "toml":
            servers = self._servers() if self.kind == "server" else \
                [s for s in self.window.servers.values() if s.origin == "remote"]
            key = (self.kind, self.window.driver_offers() if self.kind == "server" else (),
                   tuple((s.key, id(s.probe), tuple(s.device_names())) for s in servers))
            same = key == self._made[0]
        else:
            return None
        if not same:
            if self.code.language == "python":
                source = complete.python_source(key)
            elif self.kind == "server":
                devices: dict[str, dict] = {}
                for s in self._servers():
                    for name in s.device_names():
                        devices.setdefault(name, s.device(name) or {})
                source = complete.toml_source(complete.TomlContext(drivers=key[1], devices=devices,
                                                                   args_of=self._args_of))
            else:
                known = dict.fromkeys(name for _, _, names in key[2] for name in names)  # (on other computers)
                source = complete.toml_source(complete.TomlContext(kind="devices", devices={n: {} for n in known}))
            self._made = key, source
        return self._made[1]

    def _args_of(self, driver: str):
        """The arguments of a driver's constructor (Manager.constructor_args: None until a worker has
        read them), from the folder its table says (`path`, from the config's folder)."""
        folder = ""
        if self._tables[0] != self._text:
            try:
                devices = tomllib.loads(self._text).get("devices")
                self._tables = self._text, devices if isinstance(devices, dict) else {}
            except tomllib.TOMLDecodeError:
                self._tables = self._text, self._tables[1]  # (half typed: the tables as they last were)
        for spec in self._tables[1].values():
            if isinstance(spec, dict) and spec.get("driver") == driver and isinstance(spec.get("path"), str):
                folder = spec["path"]
                break
        return self.window.constructor_args(driver, folder, self.path.parent)

    def _check(self, text: str) -> list:
        """What is wrong with the text (each underlined), listed below it: what makes it not Python
        or not TOML, as typed; what config says of a server file or devices.toml; while a recipes
        file is as saved, what `insthub check` says of it."""
        language = self.code.language
        if language == "python":
            found = complete.python_problems(text)
            if not found and self.kind == "recipes" and text == self._clean:
                found = list(self._marks)
        elif language == "toml":
            found = complete.toml_problems(text, {"server": "server", "devices": "devices"}.get(self.kind, "toml"))
        else:
            found = []
        self._list_problems(found)
        return found

    def _list_problems(self, problems: list) -> None:
        rows = []
        for p in problems[:PROBLEMS_SHOWN]:
            colour = ui.STATUS[BAD if p.severity == "error" else BUSY]
            rows.append(f"<span style='color:{colour}'>&#9679;</span>&nbsp;<a href='{p.line}:{p.col}'>Line {p.line}</a>"
                        f": {ui.esc(p.message)}")
        if len(problems) > PROBLEMS_SHOWN:
            rows.append(f"and {len(problems) - PROBLEMS_SHOWN} more, underlined in the text")
        text = "<br>".join(rows)
        if text != self.problems.text():
            self.problems.setText(text)
        self.problems.setVisible(bool(rows))

    def _go_to_problem(self, link: str) -> None:
        line, _, col = link.partition(":")
        if line.isdigit():
            self.go_to(int(line), int(col) if col.isdigit() else 0)

    def _scroll_to_cursor(self) -> None:
        """The cursor's line a few lines from the top, if it is not in sight."""
        bar, line = self.code.verticalScrollBar(), self.code.textCursor().blockNumber()
        rect = self.code.cursorRect()
        if not self.code.viewport().rect().contains(rect.center()) or bar.value() > line:
            bar.setValue(max(0, line - 3))

    # -- the window ----------------------------------------------------------------
    def showEvent(self, event) -> None:
        self._timer.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            event.accept()  # (an editor's window: Esc closes its completions, never the window)
            return
        super().keyPressEvent(event)

    def reject(self) -> None:
        self.close()  # (by way of closeEvent, which asks)

    def closeEvent(self, event) -> None:
        if not self._asked and not self.window.ask_unsaved("close it", [self.code]):
            event.ignore()
            return
        self._timer.stop()
        if self.window.file_editors.get(self.key) is self:
            del self.window.file_editors[self.key]
        event.accept()


class LogDialog(QtWidgets.QDialog):
    """The recent output of a server, refreshed while the dialog is open."""

    def __init__(self, window: Manager, title: str, load):
        super().__init__(window)
        self.window, self._load = window, load
        self._loading, self._last = False, None
        self.setWindowTitle(title)
        self.text = QtWidgets.QPlainTextEdit()
        self.text.setProperty("role", "code")
        self.text.setReadOnly(True)
        self.text.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
        self.text.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        self.follow = QtWidgets.QCheckBox("Follow new output")
        self.follow.setChecked(True)
        close = ui.button("Close", slot=self.hide)
        bottom = QtWidgets.QHBoxLayout()
        bottom.addWidget(self.follow)
        bottom.addStretch(1)
        bottom.addWidget(close)
        box = QtWidgets.QVBoxLayout(self)
        box.setContentsMargins(16, 16, 16, 14)
        box.addWidget(self.text)
        box.addLayout(bottom)
        self.resize(960, 540)
        self._timer = QtCore.QTimer(self)
        self._timer.timeout.connect(self.reload)
        self._timer.start(2000)

    def reload(self) -> None:
        if self._loading or not self.isVisible():
            return
        self._loading = True
        self.window.submit(self.window.actions, self._load, self._show, self._failed)

    def _show(self, text: str) -> None:
        self._loading = False
        if text == self._last:
            return
        self._last = text
        bar = self.text.verticalScrollBar()
        keep = None if self.follow.isChecked() else bar.value()
        self.text.setPlainText(text)
        bar.setValue(bar.maximum() if keep is None else keep)

    def _failed(self, exc) -> None:
        self._loading = False
        self.text.setPlainText(f"cannot read the log: {exc}")
