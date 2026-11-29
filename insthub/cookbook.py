"""Recipes in the manager window (`insthub gui`): a tile each, which says whether it runs now
or how its last run here ended; one opened in place, to read, change and run; the Recipes page.
The device page shows the recipes that use its device with the same widget (_Recipes).  A recipe
runs in a process of its own (recipes.start): the window never runs its code.

    recipe_view()  what a recipe's tile shows; recipe_state(), whether it runs or how it ended
    _Params        a control per parameter of the recipe open
    _Recipes       the tiles, and the recipe open: what it does and uses, its parameters, its code
                   (editor.CodeEdit, to change and save), Run and Stop, what it prints
    RecipesPage    every recipe, a section per file, with a search; your recipes folder; a new
                   recipes file
"""
from __future__ import annotations

import keyword
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from . import cli, complete, controls, editor, recipes
from . import widgets as ui
from .client import meta_text
from .file_window import _DiskBar, _marks, _os_error_text
from .inventory import BAD, BUSY, GOOD, IDLE, ago
from .pages import (
    _badge,
    _clear,
    _count,
    _Header,
    _links,
    _Page,
    _search,
    _sync_tiles,
    menu_action,
    open_path,
)
from .qt import QAction, QtCore, QtGui, QtWidgets, Signal

if TYPE_CHECKING:
    from .manager import Manager

Qt = QtCore.Qt


# ---------------------------------------------------------------- recipes
CODE_LINES = 14  #: lines of a recipe's code shown at most on a device's page, before it scrolls
CODE_LINES_LEAST = 12  #: lines of a recipe's code shown at least (the page scrolls if it has not the room)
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
        _sync_tiles(self.grid, self.tiles, [_key(r) for r in listed], self.owner.open_recipe, self.owner.recipe_menu)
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
        _clear(self.rows)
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
            ui.restyle(widget, invalid=True)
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
                ui.restyle(widget, invalid=False)
        try:
            typed = bool(self.values())
        except ValueError:
            typed = True
        self.reset_button.setEnabled(typed)


# -- a recipe's code -----------------------------------------------------------------
def _read_code(r: recipes.Recipe) -> recipes.Span | None:
    """A recipe's code as its file is now (recipes.read_span: the file's stamp, taken first, the
    recipe as read with it, its lines, and the file's text around them); None if the file no
    longer has it, or changed while it was read."""
    return recipes.read_span(r.file, r.name, origin=r.origin, python=r.python)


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
    where the file is yours to change (recipes.edit_blocker) and the box keeps its text as it is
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
        self._unfollowed: tuple | None = None  # the file's stamp when they could not be followed (_follow)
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
        self.warning = _links(ui.label("", wrap=True), self._open_broken)  # the files that cannot be read
        self.warning.setTextFormat(Qt.TextFormat.RichText)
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
        self.code = editor.CodeEdit("python", read_only=True)  # (in colour, numbered; editable once it may be)
        self.code.saveRequested.connect(self.save)
        self.code.dirtyChanged.connect(lambda *_: self._edited())
        self.code.set_source(self._completions)
        self.code.set_checker(self._problems)
        self.disk = _DiskBar(self.reload_code, self.keep_mine)  # (the file changed under edits not saved)
        self.output_caption = ui.label("Output", "small")
        self.output = QtWidgets.QPlainTextEdit()  # (monospace, wrapped, to read)
        self.output.setProperty("role", "code")
        self.output.setReadOnly(True)
        self.output.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        self.output.setCornerWidget(QtWidgets.QWidget())  # (where the two scroll bars meet: the box's own background)
        self.output.setUndoRedoEnabled(False)  # (nothing to undo; and no copy kept of what is cut from it)
        self.output.setPlaceholderText("What it prints, then what it returns, appears here.")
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
        """Show (recipes, the files that cannot be read) as recipes.available() or device_recipes() found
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
            row = _badge(BAD, p)
            if isinstance(p, recipes.FileProblem) and p.unusable and p.line is not None and p.file.is_file():
                self._broken.append((p.file, p.line))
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
        menu_action(menu, "start", "Run..." if needs else "Run", lambda: self._run_from_menu(key, needs),
                    "Open it to give what it needs" if needs else "Run it with its defaults",
                    r.error is None and not self.busy())
        menu_action(menu, "file", "Open its file", lambda: self.edit_file(r.file, r.line),
                    "In a window of its own, at this recipe, to read and change it")
        menu_action(menu, "edit", "Open in your editor", lambda: self.open_file(r.file),
                    f"{r.file.name if r.file else 'Its file'}, in your text editor")
        menu_action(menu, "copy", "Copy the command that runs it",
                    lambda: self.window.copy(f"insthub run {r.full_name}"))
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
            now = recipes.stamp(shown.file)
            if not self._keep_mine:
                self._follow(now)
            self.disk.say(shown.file, now != self._stamp and not self._keep_mine)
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
            self.code.set_read_only(self._read_only)
            if self._shown is None or _key(self._shown) != _key(r):
                self.code.load_text(r.source())
                self.code.set_first_line(r.span[0])
                self._shown, self._stamp, self._around, self._marks = r, None, ("", ""), []
                self._clean = self.code.text_for_save()
            self._span, self._code_for = None, (_key(r), recipes.stamp(r.file))
            return
        self.code.set_read_only(recipes.edit_blocker(r.file))
        if self.code.is_dirty() or read.text != self.code.text_for_save():
            self.code.load_text(read.text, keep_place=keep_place)
        self._read_only = self.code.read_only_reason  # (the file's, else what its text holds: unkeepable)
        self.code.setAccessibleName(f"The code of {read.recipe.name} ({r.file.name})")
        self._adopt(read.recipe, read.recipe.span, read.stamp, read.text, (read.before, read.after))
        self._keep_mine = False
        self.disk.say(r.file, False)
        self.code.check_now()

    def _adopt(self, r: recipes.Recipe, span: tuple, stamp, text: str, around: tuple) -> None:
        """The code box holds lines `span` of the file of `r` (the recipe as read with them), as the
        file has them at `stamp`, read or written: what a save replaces, `text` (what an edit is
        compared with), the text `around` them (for completions), what `insthub check` says of them."""
        self._shown, self._span, self._stamp, self._around, self._clean = r, span, stamp, around, text
        self._code_for, self._unfollowed = (_key(r), stamp), None
        self._marks = _marks(r.file, span, text)
        self.code.set_first_line(span[0])

    def _follow(self, now) -> None:
        """The file of the code box, which has edits not saved, is now the version `now` (its stamp):
        if that is not the one its lines were read from, and the recipe's own lines are as they were
        read (another recipe of the file was changed, a line put above), take where they are now,
        and the file's version, without a word: a save then writes them there (else the bar says
        that the file changed).  A version it cannot follow is not read again (_unfollowed)."""
        r = self._shown
        if r is None or self._span is None or now is None or now in (self._stamp, self._unfollowed):
            return
        read = _read_code(r)
        if read is None or read.text != self._clean:
            self._unfollowed = now
            return
        self._adopt(read.recipe, read.recipe.span, read.stamp, read.text, (read.before, read.after))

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
        if self._shown is not None:  # (another part of the file changed: its lines are where they are now)
            self._follow(recipes.stamp(self._shown.file))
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
            stamp, span = read.stamp, read.recipe.span
        return self._write(r, text, lambda: (span[0], recipes.write_span(r.file, span[0], span[1], text, stamp)))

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
        # (two blank lines, then the code: recipes.append_source)
        return self._write(r, text, lambda: recipes.append_source(r.file, text, recipes.stamp(r.file)))

    def _write(self, r: recipes.Recipe, text: str, write) -> str:
        """Write the code into the file of `r`: write() returns (its first line there, the file's stamp
        now), then the box holds it (_saved).  Why it is not written ("" if it is)."""
        try:
            first, stamp = write()
        except recipes.ChangedOnDisk as e:
            self._keep_mine = False
            self.disk.say(r.file, True)
            return str(e)
        except ValueError as e:
            return str(e)
        except OSError as e:
            return _os_error_text(e)
        self._saved(r, first, text, stamp)
        return ""

    def _said_saved(self, r: recipes.Recipe, first: int, text: str) -> None:
        """Say that the code was saved; and if it is not Python, that the file's recipes cannot be used
        until it is fixed (it is written all the same, as an editor does: it may be fixed later)."""
        errors = complete.python_problems(text)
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
        """The code box was written to lines `first`... of the file of `r`, which is now `stamp`: it
        holds them now, as the recipe the file has there (under its new name, if it was renamed);
        then that is said (_said_saved)."""
        written = text.removesuffix("\n").split("\n") if text else []
        span = (first, first + len(written) - 1)
        self._keep_mine, self._held = False, True
        self.disk.say(r.file, False)
        self.code.mark_saved()
        read = recipes.read_span(r.file, r.name, span, r.origin, r.python)  # (and so the window's list)
        fresh = read.recipe if read is not None and read.recipe is not None else r
        if self._chosen_key == _key(r):
            self._chosen_key = _key(fresh)
        self._adopt(fresh, span, stamp, text, (read.before, read.after) if read is not None else self._around)
        self.code.check_now()
        self.window.recipes_changed(self._shown)  # (renders: this page shows it as it is now)
        self._chosen()
        self._said_saved(r, first, text)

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
        ui.restyle(self.status, role="error" if error else "small")

    # -- running ---------------------------------------------------------------
    def run(self) -> None:
        """Check the chosen recipe with the values typed, then run it (see the class docstring)."""
        r = self.current()
        if r is None or r.error or self.busy():
            return
        if self.code.is_dirty():  # (a run reads the file: what it runs is saved first)
            errors = complete.python_problems(self.code.toPlainText())
            if errors:  # (saved, the file's recipes could none of them be used: nothing is written, nor run)
                p = errors[0]
                self._output_for, self._notes = _key(r), ""
                self._say(f"Nothing ran, and nothing was saved: line {(self._span or r.span)[0] + p.line - 1}: "
                          f"{p.message}")
                self._status(f"{r.name}: not run", error=True)
                self.code.go_to(p.line, p.col)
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
        lines = len(_EXAMPLE.splitlines())
        example = editor.CodeEdit("python", read_only=True, gutter=False, fit_lines=(lines, lines))
        example.setPlainText(_EXAMPLE.rstrip("\n"))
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
        self.search = _search("Search recipes")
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
        self.top.setContentsMargins(*((28, 18, 28, 0) if recipe else self.MARGINS))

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
