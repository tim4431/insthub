"""A file in a window of its own, from the manager window (`insthub gui`): a recipes file, a
server's config, devices.toml, to read and change all of it (FileEditor; one per file, see
Manager.edit_file).  Also what it shares with a recipe's code box (cookbook.py): the bar that
says that the file changed on disk (_DiskBar), and what `insthub check` says of a recipes file
(_marks).
"""
from __future__ import annotations

import logging
import math
import os
import time
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

from . import complete, editor, recipes
from . import widgets as ui
from .inventory import BAD, BUSY, server_file
from .pages import _Header, _links, open_path
from .qt import QAction, QtCore, QtGui, QtWidgets

if TYPE_CHECKING:
    from .manager import Manager

Qt = QtCore.Qt


# ---------------------------------------------------------------- shared with a recipe's code box
def _marks(path: Path, span: tuple, text: str) -> list:
    """What `insthub check` says of these lines of a recipes file (recipes.check_file), as problems
    of a code box that shows them (its line 1: the span's first): what makes a recipe unusable,
    and notes as warnings."""
    problems, notes = recipes.check_file(path)
    lines, found = text.split("\n"), []
    for p, severity in [*((p, "error") for p in problems), *((n, "warning") for n in notes)]:
        if isinstance(p, recipes.FileProblem) and p.line is not None and span[0] <= p.line <= span[1]:
            row = lines[p.line - span[0]] if p.line - span[0] < len(lines) else ""
            found.append(complete.Problem(p.line - span[0] + 1, len(row) - len(row.lstrip()), None, p.message,
                                          severity))
    return found


def _os_error_text(e: OSError) -> str:
    """Why a file was not written, as an OSError says it: "Permission denied: /home/me/lab.py"."""
    return f"{e.strerror}: {e.filename}" if e.strerror and e.filename else str(e) or type(e).__name__


class _DiskBar(QtWidgets.QFrame):
    """Above code with edits not saved (a recipe's, a file's in its window): its file changed on
    disk, or is gone.  Reload shows the file's version (the edits go); Keep mine keeps the edits
    (saving then asks first).  `what`: what the edits are to ("the code", "it")."""

    def __init__(self, reload, keep, what: str = "the code",
                 over: str = "the recipe in the file as it is now"):
        super().__init__()
        self.setProperty("notice", "busy")
        self._what = what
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


# ---------------------------------------------------------------- a file, in a window of its own
FILE_POLL_MS = 1000  #: how often a file open in its window is looked at, for changes made elsewhere
PROBLEMS_SHOWN = 3  #: problems listed under a file's text, at most (each is underlined in it)
_LANGUAGES = {".py": "python", ".toml": "toml"}


class FileEditor(QtWidgets.QDialog):
    """A file in a window of its own, to read and change all of it: a recipes file (`kind`
    "recipes"), a server's file ("server": its .toml config, or its .py), devices.toml
    ("devices"), any other (""): in colour (editor.CodeEdit), its lines numbered, what it may hold
    offered as you type (complete.py: the devices the window knows, insthub's keys, the drivers the
    extensions offer and their arguments), and what is wrong underlined and listed below it (a
    click goes there).  One per file: Manager.edit_file.

    Save (Ctrl+S) writes it in one step if the file is still the version shown; else it asks
    first (it was changed elsewhere meanwhile).  It is written by recipes.write_text: a .py file
    as Python reads it (its encoding and BOM kept), any other as UTF-8, either with its line ends;
    a link stays a link, a file that is read-only is not written (nor a recipes file another user
    may change: recipes.edit_blocker, then it is only shown).  Then the window takes it in:
    recipes are read again, a server that runs the file may be restarted (it asks), devices.toml
    is read again.  It looks at the file every second (FILE_POLL_MS): a change made elsewhere is
    shown at once while nothing is edited here; else a bar says so (Reload, Keep mine).  Closing it
    with edits not saved asks first (Manager.ask_unsaved), as quitting the window does."""

    def __init__(self, window: Manager, path: Path, kind: str = ""):
        super().__init__(window, Qt.WindowType.Window)
        stamp, text = recipes.read_text(path)  # (first: a file that cannot be read is not opened: edit_file)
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
        self._locked = recipes.edit_blocker(path, others=kind == "recipes")  # (not yours to write, say)
        self._read_only: str | None = None  # (that, or what its text holds; None until _shown says which)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(f"{path.name}[*] - insthub")  # ([*]: a mark while it has changes not saved)
        self.resize(900, 640)

        self.header = h = _Header(path.name)
        h.title.setProperty("role", "h2")
        h.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        h.badge.set_text("READ-ONLY")
        h.subtitle.setText(" · ".join(ui.esc(x) for x in (path.parent, self._what()) if x))
        self.open_button = ui.button("Open in your editor", "edit", tip=f"{path.name}, in your text editor",
                                     slot=self.open_outside)
        self.save_button = ui.button("Save", "check", kind="primary", tip="Write it to its file (Ctrl+S)",
                                     slot=self.save)
        for button in (self.open_button, self.save_button):
            h.actions.addWidget(button)
        self.disk = _DiskBar(self.reload, self.keep_mine, "it", "the file as it is now")
        self.code = editor.CodeEdit(_LANGUAGES.get(path.suffix.lower(), "text"), source=self._complete,
                                    checker=self._check)
        self.code.set_read_only(self._locked)
        self.code.setAccessibleName(path.name)
        self.code.saveRequested.connect(self.save)
        self.code.dirtyChanged.connect(lambda *_: self._edited())
        self.problems = _links(ui.label("", "small", wrap=True), self._go_to_problem)  # (a link per problem: a click
        self.problems.setTextFormat(Qt.TextFormat.RichText)                              # goes there)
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
        self.code.go_to(line, col)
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
            stamp, text = recipes.read_text(self.path)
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
        the editor cannot keep as it is (editor.unkeepable: CodeEdit.read_only_reason says so)."""
        self._stamp, self._clean, self._kept_over = stamp, text, None
        if self.code.is_dirty() or text != self.code.text_for_save():
            self.code.load_text(text, keep_place=keep_place)
        why = self.code.read_only_reason  # (the file's, else what its text holds)
        if why != self._read_only:
            self._read_only = why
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
                stamp, text = recipes.read_text(self.path)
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
            stamp = recipes.write_text(self.path, text, stamp)
        except recipes.ChangedOnDisk as e:
            self._look()  # (the bar)
            return str(e)
        except ValueError as e:
            return str(e)
        except OSError as e:
            return _os_error_text(e)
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
        ui.restyle(self.status, role="error" if error else "small")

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
        if event.key() == Qt.Key.Key_Escape:  # (the text takes its own Esc while it can be edited: CodeEdit)
            event.accept()  # (an editor's window: Esc never closes it, also from a button or read-only text)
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
