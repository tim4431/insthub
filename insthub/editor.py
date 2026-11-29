"""The code boxes of `insthub gui`: Python and TOML in colour, with line numbers, edited as in VS Code,
with a popup of completions that insthub's own engine (complete.py) fills.

    CodeEdit       a box of code (a QPlainTextEdit): colours, a gutter with the file's line numbers,
                   the current line and its matching bracket, VS Code's editing keys, a find bar
                   (Ctrl+F), completions (Tab takes one), problems underlined
    CodeLine       a one-line field (a QLineEdit: a command's arguments) with the same completions,
                   and no colours
    retheme_all()  recolour the code boxes of a window after the theme changed (ui.use)

A "source" says what to complete: source(text, pos, explicit) -> (start, items) or None, where each
item (complete.Item: text, kind, detail, doc, insert, danger, again, back, matched) would replace
text[start:pos], best first.  `explicit` is True for Ctrl+Space (and for Tab in a CodeLine); without it, the source
alone decides whether there is anything to show.  A "checker" finds problems: checker(text) ->
[complete.Problem] (line from 1, col and end_col from 0, message, severity "error" or "warning").
Both are plain functions: nothing here knows an instrument.

Colours come from Pygments, imported when the first box is shown (or asked what its cursor is in: a
string, a comment), not when a window that has one is built.  Without it (or if it fails) the text
has one colour, and all else works.  Keys, in a box that can be edited:

    Enter           keeps the indentation; one more after ':' (Python) or an open bracket
    :               (Python) after else, elif, except or finally: the line goes back to the
                    indent of its if, for, while or try
    Tab, Shift+Tab  indent or dedent the line, or each selected line, by the file's own indent
    Ctrl+], Ctrl+[  the same, wherever the cursor is in the line
    Ctrl+M          Tab moves the focus instead (again: it indents); Ctrl+Tab, Ctrl+Shift+Tab
                    always move it, out of the box
    ( [ { " '       close themselves; typing the closer steps over it; Backspace removes both
    Ctrl+/          comment or uncomment the line, or each selected line
    Alt+Up, Down    move the line (each selected line) up or down; with Shift, copy it there
    Ctrl+Shift+K    delete the line (each selected line)
    Ctrl+Enter      a new line below this one; Ctrl+Shift+Enter, above it
    Ctrl+L          select the line (again: the next one too)
    Home            to the first character of the line, then to its very start
    Ctrl+F          find (also when it is read-only): Enter the next, Shift+Enter the one before;
                    F3 and Shift+F3 the same once it is closed
    Ctrl+Space      the completions here: Tab takes the one selected (Enter too, unless the box
                    says not, or it is the very word typed), Esc closes them, Up and Down choose
    Ctrl+S          saveRequested (the box saves nothing itself)

The window's own keys (Esc goes back, Ctrl+F searches the devices) do not reach it while a box
needs them: an open popup or find bar takes Esc, and a box that can be edited takes it always.
"""
from __future__ import annotations

import functools
import logging
import math
import re

from . import widgets as ui
from .qt import QtCore, QtGui, QtWidgets, Signal

Qt = QtCore.Qt
_log = logging.getLogger("insthub")

LANGUAGES = ("python", "toml", "text")
_PAIRS = {"(": ")", "[": "]", "{": "}", '"': '"', "'": "'"}
_CLOSERS = set(_PAIRS.values())
_CLOSE_BEFORE = " \t)]};:,="  # (a bracket typed before one of these, or at the end of a line, closes itself)
_STRING_PREFIXES = {"r", "u", "f", "b", "t", "br", "rb", "fr", "rf", "tr", "rt"}  # (Python: f"..." closes too)
_DEDENT_AFTER = re.compile(r"\s*(return|pass|break|continue|raise)\b")
#: A clause whose ':' is being typed (its indent, its word), and the statements each goes on (Python).
_CLAUSE = re.compile(r"([ \t]*)(?:(else|finally)|(elif|except)\b.*?)[ \t]*")
_CLAUSES = {"else": ("if", "elif", "for", "while", "try", "except"), "elif": ("if", "elif"),
            "except": ("try", "except"), "finally": ("try", "except", "else")}
_OPENER = re.compile(r"(?:async[ \t]+)?([a-z]+)\b")
_TYPE_STATEMENT = re.compile(r"\s*type\s+[A-Za-z_]\w*\s*(\[.*\])?\s*=")  # (`type X = ...`: a keyword there)
_ASTRAL = re.compile("[\U00010000-\U0010ffff]")  # (two UTF-16 units each: Qt counts those, Python characters)
_BRACKET = re.compile(r"[()\[\]{}]")
_NAME_END = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")
_MOST = 200  #: completions shown at most
_CHECK_MS = 300  #: the checker runs this long after the last change
_FIND_MS = 100  #: an open find bar finds the matches again this long after the last change
_LOOK = 2000  #: lines looked through at most, for a matching bracket or the statement a clause goes on


def _logged(method):
    """A slot or event handler that logs what it raises: an exception that reaches Qt from PyQt ends
    the program, and with it what was typed and not saved."""
    @functools.wraps(method)
    def run(self, *args):
        try:
            return method(self, *args)
        except Exception:  # noqa: BLE001 - logged, and the editor goes on
            _log.exception("code editor: %s failed", method.__name__)
            return None
    return run


def _log_once(owner, what: str) -> None:
    """Log the exception being handled, the first time `owner` fails so (its `_failed`): one that
    would come again at each key, line or paint is said once."""
    if not owner._failed:
        owner._failed = True
        _log.exception("code editor: %s", what)


_ROLE_PROP = ui._flags(QtGui.QTextFormat.Property.UserProperty) + 1  # (a colour's role, kept in its format)


# ---------------------------------------------------------------- lexing: Pygments, one line at a time
# _lex_line is the loop of Pygments' RegexLexer.get_tokens_unprocessed (pygments/lexer.py), changed to
# return the state it ends in, and to stop at the end of the line (`while pos < len(text)`: a transition
# that matches nothing then waits for the next line, as it does when a whole document is lexed; without
# that, a TOML array that goes on over lines got errors).  Its notice:
#
#   Copyright (c) 2006-2022 by the respective authors (see AUTHORS file).
#   All rights reserved.
#
#   Redistribution and use in source and binary forms, with or without
#   modification, are permitted provided that the following conditions are
#   met:
#
#   * Redistributions of source code must retain the above copyright
#     notice, this list of conditions and the following disclaimer.
#
#   * Redistributions in binary form must reproduce the above copyright
#     notice, this list of conditions and the following disclaimer in the
#     documentation and/or other materials provided with the distribution.
#
#   THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
#   "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
#   LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
#   A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
#   OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
#   SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
#   LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
#   DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
#   THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
#   (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
#   OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
def _lex_line(lexer, text: str, stack: tuple) -> tuple[list, tuple]:
    """The tokens (pos, type, value) of `text` (one line, with its line feed), lexed from the state
    `stack`, and the state after it."""
    tokendefs = lexer._tokens
    statestack = list(stack)
    statetokens = tokendefs[statestack[-1]]
    pos, out = 0, []
    while pos < len(text):
        for rexmatch, action, new_state in statetokens:
            m = rexmatch(text, pos)
            if m:
                if action is not None:
                    if callable(action):  # (a callback, such as bygroups; else a token type)
                        out.extend(action(lexer, m))
                    else:
                        out.append((pos, action, m.group()))
                pos = m.end()
                if new_state is not None:
                    if isinstance(new_state, tuple):
                        for state in new_state:
                            if state == "#pop":
                                if len(statestack) > 1:
                                    statestack.pop()
                            elif state == "#push":
                                statestack.append(statestack[-1])
                            else:
                                statestack.append(state)
                    elif isinstance(new_state, int):
                        if abs(new_state) >= len(statestack):
                            del statestack[1:]
                        else:
                            del statestack[new_state:]
                    elif new_state == "#push":
                        statestack.append(statestack[-1])
                    statetokens = tokendefs[statestack[-1]]
                break
        else:
            from pygments.token import Error, Whitespace
            if text[pos] == "\n":
                statestack = ["root"]
                statetokens = tokendefs["root"]
                out.append((pos, Whitespace, "\n"))
            else:
                out.append((pos, Error, text[pos]))
            pos += 1
    return out, tuple(statestack)


_LEXERS: dict = {}  # language -> its Pygments lexer, or None (no Pygments, or it failed)
_STRING_STATES: dict = {}  # lexer class -> the names of its states inside a string
_warned: list = []  # (the one line said when there are no colours)


def _lexer(language: str):
    """The Pygments lexer of a language, made once; None for "text", and without Pygments."""
    if language not in ("python", "toml"):
        return None
    if language not in _LEXERS:
        try:
            if language == "python":
                from pygments.lexers.python import PythonLexer as make
            else:
                from pygments.lexers.configs import TOMLLexer as make
            lexer = make()
            _lex_line(lexer, "x = 1\n", ("root",))  # (the copied loop fits this Pygments)
            _string_states(lexer)
        except Exception as e:  # noqa: BLE001 - any failure: code in one colour, never no editor
            lexer = None
            if not _warned:
                _warned.append(e)
                _log.warning("code is shown without colours: %s (pip install pygments)", ui.error_text(e))
        _LEXERS[language] = lexer
    return _LEXERS[language]


def _string_states(lexer) -> frozenset:
    """The states of a lexer that are inside a string: those with a rule that ends one (gives a
    string token and leaves the state)."""
    kind = type(lexer)
    if kind not in _STRING_STATES:
        from pygments.token import String
        quiet = (String.Interpol, String.Escape, String.Affix)  # (an f-string's braces lead back to code)
        _STRING_STATES[kind] = frozenset(
            name for name, rules in lexer._tokens.items()
            if any(isinstance(new, int) and new < 0 and not callable(action) and action in String
                   and not any(action in q for q in quiet) for _, action, new in rules))
    return _STRING_STATES[kind]


def _role_table(language: str) -> dict:
    """What each kind of token is shown as (its role); a token not listed takes its parent's."""
    from pygments import token as T
    table = {T.Comment: "comment", T.String: "string", T.String.Interpol: "escape", T.String.Escape: "escape",
             T.Number: "number", T.Literal.Date: "number", T.Keyword.Constant: "constant", T.Error: "error"}
    if language == "python":
        table.update({T.Keyword: "keyword", T.Operator.Word: "keyword", T.String.Affix: "keyword",
                      T.Name.Builtin: "builtin", T.Name.Exception: "builtin", T.Name.Variable.Magic: "builtin",
                      T.Name.Builtin.Pseudo: "self", T.Name.Decorator: "decorator", T.Name.Function: "function",
                      T.Name.Class: "class"})
    else:  # TOML: a table's header, a key
        table.update({T.Keyword: "table", T.Name: "key"})
    return table


def _role(table: dict, ttype) -> str | None:
    """The role a _role_table gives a token type: its own, else its nearest parent's (None: shown
    in the ink)."""
    while ttype is not None and ttype not in table:
        ttype = ttype.parent
    return table.get(ttype)


# ---------------------------------------------------------------- colours
#: Where the colour of each role comes from: a series colour of the theme (its index; the palette
#: `insthub view` uses), "muted" or "bad".  Each is darkened (light theme) or lightened (dark) toward
#: the ink just enough to be read on code's background (_readable).
_ROLE_COLOURS = {"keyword": 6, "table": 6, "function": 0, "key": 0, "string": 5, "builtin": 2, "escape": 2,
                 "number": 1, "constant": 1, "class": 3, "decorator": 3, "self": 4, "comment": "muted",
                 "error": "bad"}


def _luminance(c: QtGui.QColor) -> float:
    def linear(v: int) -> float:
        v = v / 255
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * linear(c.red()) + 0.7152 * linear(c.green()) + 0.0722 * linear(c.blue())


def _contrast(a: QtGui.QColor, b: QtGui.QColor) -> float:
    """The contrast ratio of two colours (WCAG: 4.5 for text to read well)."""
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _readable(value: str, t: ui.Theme, ratio: float = 4.5) -> QtGui.QColor:
    """`value` moved toward the theme's ink just enough to read on code's background (and on a card)."""
    base, ink = QtGui.QColor(value), QtGui.QColor(t.ink)
    backs = (QtGui.QColor(t.inset), QtGui.QColor(t.surface))
    for step in range(21):
        a = step / 20
        mix = QtGui.QColor(round(base.red() * (1 - a) + ink.red() * a), round(base.green() * (1 - a) + ink.green() * a),
                           round(base.blue() * (1 - a) + ink.blue() * a))
        if all(_contrast(mix, back) >= ratio for back in backs):
            return mix
    return ink


def _colour(source, t: ui.Theme) -> QtGui.QColor:
    """The colour a role or a glyph takes from `source` (as in _ROLE_COLOURS: a series colour's index,
    "muted" or "bad"), readable on code's background."""
    value = t.series[source] if isinstance(source, int) else ui.STATUS["bad"] if source == "bad" else t.muted
    return _readable(value, t)


def _formats(t: ui.Theme) -> dict:
    """role -> the QTextCharFormat it is shown in, in theme `t`."""
    out = {}
    for role, source in _ROLE_COLOURS.items():
        fmt = QtGui.QTextCharFormat()
        fmt.setForeground(_colour(source, t))
        if role == "comment":
            fmt.setFontItalic(True)
        if role == "table":
            fmt.setFontWeight(ui._flags(ui._SEMIBOLD))
        fmt.setProperty(_ROLE_PROP, role)
        out[role] = fmt
    return out


class _Highlighter(QtGui.QSyntaxHighlighter):
    """Colours one line at a time.  The lexer's state at the end of a line is the line's block state
    (an int that stands for the stack of states), so Qt colours the following lines again when it
    changes: an opened triple quote colours the rest of the file."""

    def __init__(self, document, lexer, language: str):
        super().__init__(document)
        self.lexer, self._language = lexer, language
        self._stacks: list[tuple] = [("root",)]
        self._ids: dict[tuple, int] = {("root",): 0}
        self._table, self._roles = _role_table(language), {}
        self.formats = _formats(ui.current())
        self._failed = False  # (a line could not be coloured: said once)

    def role(self, ttype) -> str | None:
        """The role of a token type (None: shown in the ink)."""
        try:
            return self._roles[ttype]
        except KeyError:
            role = self._roles[ttype] = _role(self._table, ttype)
            return role

    def _stack(self, state: int) -> tuple:
        """The stack of states a block state stands for (the root's for -1, a block not coloured)."""
        return self._stacks[state] if 0 <= state < len(self._stacks) else ("root",)

    def stack_before(self, block) -> tuple:
        """The lexer's state at the start of a block (where the one before it ended)."""
        before = block.previous()
        return self._stack(before.userState() if before.isValid() else -1)

    def highlightBlock(self, text: str) -> None:
        try:
            tokens, stack = _lex_line(self.lexer, text + "\n", self._stack(self.previousBlockState()))
        except Exception:  # noqa: BLE001 - that line stays in one colour, and the editor goes on
            _log_once(self, "a line could not be coloured")
            self.setCurrentBlockState(0)
            return
        wide = not text.isascii() and _ASTRAL.search(text) is not None
        statement = self._language == "python" and _TYPE_STATEMENT.match(text) is not None
        end_of_line = len(text)
        for pos, ttype, value in tokens:
            if pos >= end_of_line:
                break
            role = self.role(ttype)
            if statement and role == "builtin" and value == "type":  # (Pygments takes it for the builtin)
                role, statement = "keyword", False
            if role is None:
                continue
            start, end = pos, min(pos + len(value), end_of_line)
            if wide:
                start, end = _u16(text, start), _u16(text, end)
            self.setFormat(start, end - start, self.formats[role])
        key = tuple(stack)
        state = self._ids.get(key)
        if state is None:
            state = self._ids[key] = len(self._stacks)
            self._stacks.append(key)
        self.setCurrentBlockState(state)


# ---------------------------------------------------------------- text
def _u16(text: str, i: int) -> int:
    """Where Python's index `i` into `text` is for Qt, which counts UTF-16 units (two for an emoji)."""
    return i if text.isascii() else i + len(_ASTRAL.findall(text, 0, i))


def _py(text: str, q: int) -> int:
    """The Python index of Qt's position `q` in `text` (one in the middle of an emoji: the one after
    it).  Only the emoji are looked at, by the regex: one in a long file costs no loop over it."""
    if text.isascii():
        return q
    before, found = 0, False  # (the emoji before `q`: each is one unit more for Qt)
    for k, m in enumerate(_ASTRAL.finditer(text)):
        found = True
        if m.start() + k + 1 >= q:  # (Qt's units of this one end at or after q)
            break
        before += 1
    return min(len(text), q - before) if found else q


_BREAKS = re.compile("[\u2029\ufdd0\ufdd1]")  # (Qt takes each for the end of a line: see unkeepable)


def unkeepable(text: str) -> str:
    """Why a file's `text` cannot be edited in a CodeEdit and saved as it was ("" if it can): it
    holds a character Qt keeps only as a line break (U+2029, the paragraph separator, pasted from
    a PDF or a word processor; or U+FDD0, U+FDD1), which a save would write as a new line, in a
    line nobody changed (in a string, the file would no longer be Python, or TOML)."""
    m = _BREAKS.search(text)
    if m is None:
        return ""
    line = text.count("\n", 0, m.start()) + 1
    return (f"line {line} holds the character U+{ord(m.group()):04X}, which this editor would save as a line "
            "break; change it in another editor")


def _guess_indent(text: str) -> str:
    """The indent a text uses, as VS Code guesses it: a tab if more lines start with one than with
    spaces; else the step between lines seen most, of 2, 3, 4 and 8 spaces (4 if it cannot tell:
    a line lined up under a bracket is a step of another size)."""
    tabs = spaces = previous = 0
    steps: dict[int, int] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        if line[0] == "\t":
            tabs += 1
            continue
        width = len(line) - len(line.lstrip(" "))
        spaces += width > 0
        if width - previous in (2, 3, 4, 8):
            steps[width - previous] = steps.get(width - previous, 0) + 1
        previous = width
    if tabs > spaces:
        return "\t"
    if not steps:
        return " " * 4
    most = max(steps.values())
    best = [step for step, n in steps.items() if n == most]
    return " " * (4 if 4 in best else min(best))


def _newline_of(text: str) -> str:
    """The line ending a text uses: CRLF if most of its lines end so."""
    crlf = text.count("\r\n")
    return "\r\n" if crlf and crlf * 2 >= text.count("\n") else "\n"


def _lead(text: str) -> str:
    return text[:len(text) - len(text.lstrip())]


def _width(lead: str) -> int:
    """How far an indent goes (a tab to the next stop of 8, as Python counts it)."""
    return len(lead.expandtabs(8))


def _dedent_width(text: str, unit: str) -> int:
    """How many characters Shift+Tab takes from the start of a line: a tab, or the spaces back to the
    stop before."""
    if text.startswith("\t"):
        return 1
    spaces = len(text) - len(text.lstrip(" "))
    size = 4 if unit == "\t" else len(unit)
    return spaces % size or min(spaces, size)


def _rough_context(text: str, comment: str) -> tuple[str, int | None]:
    """Without a lexer: whether the end of one line of text is in a "string", a "comment" or "code",
    and where a comment starts (quotes and a comment mark counted, one line only)."""
    quote, i = None, 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if text.startswith(quote, i):
                i += len(quote)
                quote = None
                continue
        elif comment and ch == comment:
            return "comment", i
        elif ch in "\"'":
            quote = ch * 3 if text.startswith(ch * 3, i) else ch
            i += len(quote)
            continue
        i += 1
    return ("string" if quote else "code"), None


def _severity(problem) -> str:
    return "warning" if problem.severity == "warning" else "error"


_SEVERITY_STATUS = {"error": "bad", "warning": "busy"}  #: the STATUS colour of a problem, by its _severity


def _matched(item, typed: str) -> set:
    """The characters of an item's text that what was typed matched (drawn in bold): those its
    source says (`matched`, as complete.rank() sets it), else a prefix, or the typed characters in
    order."""
    if not typed:
        return set()
    if item.matched:
        return set(item.matched)
    low, want = str(item.text).lower(), typed.lower()
    if low.startswith(want):
        return set(range(len(want)))
    found, at = set(), 0
    for ch in want:
        at = low.find(ch, at)
        if at < 0:
            return set()
        found.add(at)
        at += 1
    return found


# ---------------------------------------------------------------- the completion popup
#: kind -> (the letter on its glyph, where the glyph's colour comes from: as in _ROLE_COLOURS)
_GLYPHS = {"device": ("D", 0), "command": ("C", 6), "property": ("P", 2), "method": ("M", 6),
           "function": ("F", 6), "class": ("T", 3), "module": ("{}", "muted"), "keyword": ("K", 6),
           "builtin": ("B", 2), "name": ("N", "muted"), "param": ("=", 1), "key": ("K", 0), "table": ("[]", 6),
           "value": ("V", 1), "snippet": ("S", "muted")}


def _detail(item) -> str:
    return item.detail.split("\n", 1)[0]


def _inserted(item) -> str:
    """What taking an item puts in: its `insert`, else its text."""
    return str(item.text if item.insert is None else item.insert)


def _theme_of(widget: QtWidgets.QWidget) -> ui.Theme:
    """The theme a widget is drawn in: the `theme` of the nearest of it and the widgets it is in that
    has one (a panel in another program, whose colours follow the desktop: controls._Part), else the
    window's (ui.current())."""
    while widget is not None:
        t = getattr(widget, "theme", None)
        if isinstance(t, ui.Theme):
            return t
        widget = widget.parentWidget()
    return ui.current()


class _Popup(QtWidgets.QWidget):
    """The list of completions under the cursor.  A window that never takes the keyboard (Pyzo's
    ToolTip window type, which also keeps a Wayland session from failing): its host keeps focus and
    moves the selection for it.  Painted from the theme: a glyph for each kind, the label with what
    was typed in bold, the detail on the right, the selected item's doc under the list."""

    ROWS = 12  #: rows shown at once
    DETAIL = 260  #: the width of a row's detail at most (a longer one is cut there, and shown in full below)
    PAD = 4  #: between the frame and the rows
    GLYPH = 16  #: the size of a kind's glyph, at the left of its row
    TEXT = 30  #: where the labels start, right of the glyphs: in line with the text typed

    def __init__(self, owner: QtWidgets.QWidget, picked):
        super().__init__(owner, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._owner, self._picked = owner, picked
        self.items: list = []
        self.typed = ""
        self.row = self.top = 0
        self._doc_lines = 0
        self._watched = None
        self._bars: list = []  # (the scroll bars that close it while it shows)

    def _fonts(self) -> tuple:
        label = QtGui.QFont(self._owner.font())
        bold = QtGui.QFont(label)
        bold.setBold(True)
        return label, bold, ui.scaled(QtWidgets.QApplication.font(), 0.9)

    def row_height(self) -> int:
        return max(QtGui.QFontMetrics(self._owner.font()).height(), self.GLYPH) + 6

    def current(self):
        return self.items[self.row] if 0 <= self.row < len(self.items) else None

    def _elided(self, item, fine) -> bool:
        """Whether the detail of `item` is too long for its row (then the doc area shows all of it)."""
        detail = _detail(item)
        return bool(detail) and fine.horizontalAdvance(detail) > self.DETAIL

    def fill(self, items: list, typed: str) -> None:
        self.items, self.typed = items, typed
        self.row = self.top = 0
        _, bold, small = self._fonts()
        wide, fine = QtGui.QFontMetrics(bold), QtGui.QFontMetrics(small)
        sample = items[:60]
        label = max((wide.horizontalAdvance(str(i.text)) for i in sample), default=80)
        detail = min(self.DETAIL, max((fine.horizontalAdvance(_detail(i)) for i in sample), default=0))
        width = self.TEXT + label + (20 + detail if detail else 0) + 14
        self._doc_lines = 2 if any(i.doc or self._elided(i, fine) for i in items) else 0
        height = min(self.ROWS, len(items)) * self.row_height() + 2 * self.PAD
        if self._doc_lines:
            height += self._doc_lines * fine.lineSpacing() + 12
        self.resize(max(220, min(620, width)), height)
        self.update()

    def place(self, anchor: QtCore.QRect) -> None:
        """Below `anchor` (the typed text, global), its labels in line with the text; above it if
        there is no room below.  Kept on the screen the text is on (a window may span two)."""
        screen = QtGui.QGuiApplication.screenAt(anchor.center()) or (
            self._owner.screen() if hasattr(self._owner, "screen") else None)
        area = screen.availableGeometry() if screen is not None else QtCore.QRect(-99999, -99999, 199998, 199998)
        x, y = anchor.left() - self.TEXT, anchor.bottom() + 3
        if y + self.height() > area.bottom() and anchor.top() - self.height() - 3 >= area.top():
            y = anchor.top() - self.height() - 3
        self.move(max(area.left(), min(x, area.right() - self.width())), y)

    def step(self, n: int) -> None:
        """Move the selection: by one (round the ends), or by a page (stopping at them)."""
        if not self.items:
            return
        if abs(n) == 1:
            self.row = (self.row + n) % len(self.items)
        else:
            self.row = max(0, min(len(self.items) - 1, self.row + n))
        if self.row < self.top:
            self.top = self.row
        elif self.row >= self.top + self.ROWS:
            self.top = self.row - self.ROWS + 1
        self.update()

    # -- closing it when its window moves, or the text under it scrolls (it is a window of its own:
    #    it would stay where it was): the window's moves; the scroll bars of the box, and of each
    #    scrolled area it is in (a page, a form)
    @_logged
    def showEvent(self, event) -> None:
        window = self._owner.window()
        if window is not None and window is not self:
            window.installEventFilter(self)
            self._watched = window
        self._bars = []
        widget = self._owner
        while widget is not None:
            if isinstance(widget, QtWidgets.QAbstractScrollArea):
                for bar in (widget.horizontalScrollBar(), widget.verticalScrollBar()):
                    bar.valueChanged.connect(self._scrolled)
                    self._bars.append(bar)
            widget = widget.parentWidget()
        super().showEvent(event)

    @_logged
    def hideEvent(self, event) -> None:
        watched, self._watched = self._watched, None
        if watched is not None:
            try:
                watched.removeEventFilter(self)
            except RuntimeError:  # (the window is gone already, and its filters with it)
                pass
        bars, self._bars = self._bars, []
        for bar in bars:
            try:
                bar.valueChanged.disconnect(self._scrolled)
            except (RuntimeError, TypeError):  # (gone already)
                pass
        super().hideEvent(event)

    def _scrolled(self, *_) -> None:
        self.hide()

    def eventFilter(self, obj, event) -> bool:
        if event.type() in (QtCore.QEvent.Type.Move, QtCore.QEvent.Type.Resize, QtCore.QEvent.Type.Hide,
                            QtCore.QEvent.Type.WindowDeactivate):
            self.hide()
        return False

    # -- the mouse
    @_logged
    def mousePressEvent(self, event) -> None:
        y = event.position().y() if hasattr(event, "position") else event.y()
        row = self.top + int((y - self.PAD) // self.row_height())
        if self.top <= row < min(len(self.items), self.top + self.ROWS):
            self.row = row
            self._picked()

    @_logged
    def wheelEvent(self, event) -> None:
        rows = -round(event.angleDelta().y() / 40)
        self.top = max(0, min(max(0, len(self.items) - self.ROWS), self.top + rows))
        self.update()

    # -- painting
    def paintEvent(self, event) -> None:
        t = _theme_of(self._owner)  # (in a panel in another program, the panel's)
        p = QtGui.QPainter(self)
        try:
            self._paint(p, t)
        except Exception:  # noqa: BLE001 - a popup drawn wrong, never a program ended (PyQt would)
            _log.exception("code editor: the popup could not be drawn")
        finally:
            p.end()

    def _paint(self, p: QtGui.QPainter, t: ui.Theme) -> None:
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QtGui.QColor(t.surface))
        p.setPen(QtGui.QPen(QtGui.QColor(t.strong), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(QtCore.QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5))
        label_font, bold, small = self._fonts()
        fine = QtGui.QFontMetricsF(small)
        h = self.row_height()
        shown = range(self.top, min(len(self.items), self.top + self.ROWS))
        for index in shown:
            item = self.items[index]
            row = QtCore.QRectF(self.PAD, self.PAD + (index - self.top) * h, self.width() - 2 * self.PAD, h)
            if index == self.row:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QtGui.QColor(t.accent_soft))
                p.drawRoundedRect(row, 4, 4)
            glyph = QtCore.QRectF(row.left() + 4, row.top() + (h - self.GLYPH) / 2, self.GLYPH, self.GLYPH)
            self._glyph(p, glyph, item.kind, small, t)
            detail = _detail(item)
            detail = fine.elidedText(detail, Qt.TextElideMode.ElideRight, self.DETAIL) if detail else ""
            room = fine.horizontalAdvance(detail) + 16 if detail else 0
            x, right = self.TEXT, row.right() - 8
            p.save()
            p.setClipRect(QtCore.QRectF(x, row.top(), max(0.0, right - room - x), h))
            ink = QtGui.QColor(ui.STATUS["bad"] if item.danger else t.ink)
            marks, text = _matched(item, self.typed), str(item.text)
            start = 0
            while start < len(text):  # (runs of plain and of bold characters)
                on = start in marks
                end = start
                while end < len(text) and (end in marks) == on:
                    end += 1
                font = bold if on else label_font
                p.setFont(font)
                p.setPen(ink)
                width = QtGui.QFontMetricsF(font).horizontalAdvance(text[start:end])
                p.drawText(QtCore.QRectF(x, row.top(), width + 2, h), ui._flags(*ui._LEFT), text[start:end])
                x += width
                start = end
            p.restore()
            if detail:
                p.setFont(small)
                p.setPen(QtGui.QColor(t.muted))
                p.drawText(QtCore.QRectF(right - room, row.top(), room, h), ui._flags(*ui._RIGHT), detail)
        if self._doc_lines:
            top = self.PAD + len(shown) * h + 5
            p.setPen(QtGui.QPen(QtGui.QColor(t.border), 1))
            p.drawLine(QtCore.QPointF(1, top), QtCore.QPointF(self.width() - 1, top))
            item = self.current()  # (its doc; without one, its detail, or what kind it is)
            doc = " ".join(str(item.doc or item.detail or item.kind).split()) if item is not None else ""
            if item is not None and self._elided(item, fine) and item.doc:
                doc = f"{_detail(item)}  ·  {doc}"  # (the signature its row had to cut, in full)
            p.setFont(small)
            p.setPen(QtGui.QColor(t.ink2))
            for n, line in enumerate(ui.wrapped_lines(doc, fine, self.width() - 20, self._doc_lines)):
                p.drawText(QtCore.QRectF(10, top + 5 + n * fine.lineSpacing(), self.width() - 20, fine.lineSpacing()),
                           ui._flags(*ui._LEFT), line)

    @staticmethod
    def _glyph(p: QtGui.QPainter, rect: QtCore.QRectF, kind: str, font: QtGui.QFont, t: ui.Theme) -> None:
        letter, source = _GLYPHS.get(kind, ("·", "muted"))
        colour = _colour(source, t)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ui.color(colour.name(), 0.16))
        p.drawRoundedRect(rect, 4, 4)
        glyph = ui.scaled(font, 0.85, ui._SEMIBOLD)
        p.setFont(glyph)
        p.setPen(colour)
        p.drawText(rect, ui._flags(Qt.AlignmentFlag.AlignCenter), letter)


class _Completion:
    """The completions of a CodeEdit or a CodeLine (the host): it asks the source, shows the popup and
    puts the item taken into the text.  The host keeps the keyboard throughout, and hands over the
    keys that move in the list or take an item (key()).  The host has _completion_text() -> (text,
    pos), _completion_replace(start, end, text, back) (one step to undo; the cursor `back` characters
    before the end of `text`) and _completion_anchor(typed) -> the global rectangle of where `typed`,
    the text just before the cursor, starts; nothing is put in while it is read-only."""

    def __init__(self, host, accept_on_enter: bool):
        self.host, self.accept_on_enter = host, accept_on_enter
        self.source = None
        self.start = 0
        self.popup: _Popup | None = None
        self._failed = False  # (the source failed: said once)

    def is_open(self) -> bool:
        return self.popup is not None and self.popup.isVisible()

    def query(self, explicit: bool, text: str, pos: int):
        """(start, items) from the source for `text`, the cursor at `pos`, or None: nothing to show,
        or the source failed."""
        if self.source is None:
            return None
        try:
            got = self.source(text, pos, explicit)
            if not got:
                return None
            start, items = got
            start, items = int(start), list(items)[:_MOST]
        except Exception:  # noqa: BLE001 - no completions, and the typing goes on
            _log_once(self, "completions failed")
            return None
        if not items or not 0 <= start <= pos:
            return None
        return start, items

    def ask(self, explicit: bool) -> bool:
        """Ask the source at the cursor and show what it gives (or close): whether it shows."""
        text, pos = self.host._completion_text()  # (once: in a CodeEdit, a copy of the whole text)
        got = self.query(explicit, text, pos)
        if got is None:
            self.close()
            return False
        self.show(*got, text[got[0]:pos])
        return True

    def show(self, start: int, items: list, typed: str) -> None:
        """Show `items` for what was typed from `start` (`typed`: up to the cursor)."""
        self.start = start
        if self.popup is None:
            self.popup = _Popup(self.host, self.take)
        self.popup.fill(items, typed)
        self.popup.place(self.host._completion_anchor(typed))
        self.popup.show()

    def close(self) -> None:
        if self.is_open():
            self.popup.hide()

    def follow(self) -> None:
        """Put the popup under the text again (its box moved or changed size)."""
        if self.is_open():
            text, pos = self.host._completion_text()
            self.popup.place(self.host._completion_anchor(text[self.start:pos]))

    def take(self, item=None, start: int | None = None) -> None:
        """Put an item (the selected one) in place of what was typed for it; the cursor goes after
        it, or `item.back` characters before its end (into the quotes of '""', the brackets of
        "[]"), and typing the closer there steps over it."""
        if item is None:
            item = self.popup.current() if self.is_open() else None
        if start is not None:
            self.start = start
        self.close()
        if item is None or self.host.isReadOnly():
            return
        pos = self.host._completion_text()[1]
        if not 0 <= self.start <= pos:
            return
        insert = _inserted(item)
        back = max(0, min(item.back, len(insert)))
        self.host._completion_replace(self.start, pos, insert, back)
        if item.again:
            self.ask(False)

    def typed_already(self) -> bool:
        """Whether the item selected is just what is typed (Enter then starts a line: it is not
        taken for nothing)."""
        item = self.popup.current() if self.is_open() else None
        if item is None:
            return False
        text, pos = self.host._completion_text()
        return 0 <= self.start <= pos and _inserted(item) == text[self.start:pos]

    def key(self, event) -> bool:
        """A key while the popup is open: whether it was the popup's (moved in it, took, closed)."""
        if not self.is_open():
            return False
        k, mods = event.key(), event.modifiers()
        if mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
                   | Qt.KeyboardModifier.MetaModifier):
            return False
        moves = {Qt.Key.Key_Up: -1, Qt.Key.Key_Down: 1, Qt.Key.Key_PageUp: -_Popup.ROWS,
                 Qt.Key.Key_PageDown: _Popup.ROWS}
        if k in moves:
            self.popup.step(moves[k])
            return True
        if k == Qt.Key.Key_Tab and not mods & Qt.KeyboardModifier.ShiftModifier:
            self.take()
            return True
        if k in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.accept_on_enter and not self.typed_already():  # (`x = None`, Enter: a new line)
                self.take()
                return True
            self.close()
            return False
        if k == Qt.Key.Key_Escape:
            self.close()
            return True
        if k == Qt.Key.Key_Backtab:
            self.close()
        return False

    def retheme(self) -> None:
        if self.popup is not None:
            self.popup.update()


# ---------------------------------------------------------------- the gutter and the find bar
def _tip(event, tip: str, widget: QtWidgets.QWidget) -> bool:
    """Answer a ToolTip event over `widget`: show `tip` (the messages of the problems there), or,
    with none, no tip."""
    if tip:
        QtWidgets.QToolTip.showText(event.globalPos(), tip, widget)
    else:
        QtWidgets.QToolTip.hideText()
        event.ignore()
    return True


class _Gutter(QtWidgets.QWidget):
    """The line numbers, left of the code (Qt's Code Editor example), and a dot on a line with a
    problem (its message on hover)."""

    LEFT = 12  #: the room left of the numbers, for a problem's dot
    RIGHT = 10  #: the room right of them

    def __init__(self, editor: CodeEdit):
        super().__init__(editor)
        self.editor = editor
        self._failed = False  # (it could not be drawn: said once)

    def sizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(self.editor._gutter_width(), 0)

    def paintEvent(self, event) -> None:
        p = QtGui.QPainter(self)
        try:
            self.editor._paint_gutter(p, event.rect())
        except Exception:  # noqa: BLE001 - see _Popup.paintEvent
            _log_once(self, "the line numbers could not be drawn")
        finally:
            p.end()

    def event(self, event) -> bool:
        if event.type() == QtCore.QEvent.Type.ToolTip:
            block = self.editor._block_at(event.pos().y())
            tip = self.editor._problems_on(block.blockNumber()) if block is not None else ""
            return _tip(event, tip, self)
        return super().event(event)

    @_logged
    def mousePressEvent(self, event) -> None:
        y = event.position().y() if hasattr(event, "position") else event.y()  # (Qt 6; Qt 5)
        block = self.editor._block_at(y)
        if block is not None:
            cursor = QtGui.QTextCursor(block)
            self.editor.setTextCursor(cursor)
            self.editor.setFocus(Qt.FocusReason.MouseFocusReason)


class _FindField(QtWidgets.QLineEdit):
    """The find bar's field: Enter, Esc and Ctrl+F are the bar's here, not the window's."""

    def __init__(self, bar: _FindBar):
        super().__init__(bar)
        self.bar = bar
        self.setPlaceholderText("Find")

    def event(self, event) -> bool:
        if event.type() == QtCore.QEvent.Type.ShortcutOverride and (
                event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Return, Qt.Key.Key_Enter)
                or (event.key() == Qt.Key.Key_F and event.modifiers() & Qt.KeyboardModifier.ControlModifier)):
            event.accept()
            return True
        return super().event(event)

    @_logged
    def keyPressEvent(self, event) -> None:
        k = event.key()
        if k == Qt.Key.Key_Escape:
            self.bar.close_bar()
        elif k in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F3):  # (a QLineEdit would hand it on, to the code)
            self.bar.step(back=bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier))
        elif k == Qt.Key.Key_F and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.selectAll()
        else:
            super().keyPressEvent(event)


class _FindBar(QtWidgets.QFrame):
    """Ctrl+F: a field over the top right of the code.  Every match is marked (the "find" layer),
    the current one selected; Enter goes to the next, Shift+Enter to the one before, Esc closes it.
    Matching ignores case, as VS Code's does by default."""

    MOST = 1000  #: matches marked at most

    def __init__(self, editor: CodeEdit):
        super().__init__(editor)
        self.editor = editor
        self.setProperty("card", True)
        self.setAutoFillBackground(True)
        self.field = _FindField(self)
        self.count = ui.label("", "small")
        self.count.setMinimumWidth(QtGui.QFontMetrics(self.count.font()).horizontalAdvance("999 of 999+") + 4)
        close = QtWidgets.QToolButton(self)
        close.setIcon(ui.icon("close"))
        close.setAutoRaise(True)
        close.setToolTip("Close (Esc)")
        close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close.clicked.connect(lambda *_: self.close_bar())
        row = QtWidgets.QHBoxLayout(self)
        row.setContentsMargins(6, 4, 4, 4)
        row.setSpacing(6)
        row.addWidget(self.field, 1)
        row.addWidget(self.count)
        row.addWidget(close)
        self.matches: list[tuple[int, int]] = []
        self._origin = 0
        self._later = QtCore.QTimer(self)  # (the search after an edit: see edited)
        self._later.setSingleShot(True)
        self._later.setInterval(_FIND_MS)
        self._later.timeout.connect(self.refresh)
        self.field.textChanged.connect(lambda *_: self.search())
        self.hide()

    def open(self) -> None:
        cursor = self.editor.textCursor()
        self._origin = cursor.selectionStart()
        chosen = cursor.selectedText()
        if chosen and "\u2029" not in chosen:  # (a selection within one line is what to find)
            blocked = self.field.blockSignals(True)
            self.field.setText(chosen)
            self.field.blockSignals(blocked)
        self.place()
        self.show()
        self.raise_()
        self.field.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.field.selectAll()
        self.search()

    def again(self, back: bool = False) -> None:
        """F3, Shift+F3: the next match of what was last found (or the one before), the bar shown
        again if it was closed; the keys stay in the code."""
        if self.isHidden():
            self.place()
            self.show()
            self.raise_()
        self._find_all()
        self.step(back)

    def place(self) -> None:
        view = self.editor.viewport().geometry()
        width = min(340, max(200, view.width() - 16))
        self.setGeometry(view.right() - width - 6, view.top() + 4, width, self.sizeHint().height())

    @_logged
    def close_bar(self) -> None:
        self.hide()
        self._later.stop()
        self.matches = []
        self.editor._set_find_marks([])
        self.editor.setFocus(Qt.FocusReason.OtherFocusReason)

    @_logged
    def search(self) -> None:
        """Find every match of the field's text, mark them, and select the first from where the
        search began."""
        self._find_all()
        if self.matches:
            self._select(next((i for i, (a, _) in enumerate(self.matches) if a >= self._origin), 0))
        else:
            self._say(None)

    def edited(self) -> None:
        """The text changed: find the matches again once the typing stops for a moment (a search goes
        over the whole text, too long to run at each key)."""
        self._later.start()

    @_logged
    def refresh(self) -> None:
        """Find the matches again after an edit; the cursor stays where it is."""
        if self.isHidden():
            return
        self._find_all()
        at = self.editor.textCursor().selectionStart()
        self._say(next((i for i, (a, _) in enumerate(self.matches) if a == at), None))

    def _find_all(self) -> None:
        needle, doc = self.field.text(), self.editor.document()
        found: list[tuple[int, int]] = []
        if needle:
            cursor = QtGui.QTextCursor(doc)
            while len(found) < self.MOST:
                cursor = doc.find(needle, cursor)
                if cursor.isNull():
                    break
                found.append((cursor.selectionStart(), cursor.selectionEnd()))
        self.matches = found
        self.editor._set_find_marks(found)

    def step(self, back: bool = False) -> None:
        if not self.matches:
            return
        at = self.editor.textCursor().selectionStart()
        if back:
            index = max((i for i, (a, _) in enumerate(self.matches) if a < at), default=len(self.matches) - 1)
        else:
            index = next((i for i, (a, _) in enumerate(self.matches) if a > at), 0)
        self._select(index)

    def _select(self, index: int) -> None:
        start, end = self.matches[index]
        cursor = self.editor.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(end, QtGui.QTextCursor.MoveMode.KeepAnchor)
        self.editor.setTextCursor(cursor)
        self.editor.ensureCursorVisible()
        self._say(index)

    def _say(self, index: int | None) -> None:
        """"3 of 12" (index: the match selected, from 0), "12 found" (none selected), "No results"."""
        more = "+" if len(self.matches) >= self.MOST else ""
        if not self.field.text():
            self.count.setText("")
        elif not self.matches:
            self.count.setText("No results")
        elif index is None:
            self.count.setText(f"{len(self.matches)}{more} found")
        else:
            self.count.setText(f"{index + 1} of {len(self.matches)}{more}")


# ---------------------------------------------------------------- the editor
class _Completing:
    """Mixin of the hosts of a _Completion (`self._completion`), a CodeEdit and a CodeLine: the popup
    closes when the box loses the focus, is clicked or is hidden."""

    def set_source(self, source) -> None:
        """What completes the text (see the module's docstring); None: nothing does."""
        self._completion.source = source
        self._completion.close()

    @_logged
    def focusOutEvent(self, event) -> None:
        self._completion.close()
        super().focusOutEvent(event)

    @_logged
    def mousePressEvent(self, event) -> None:
        self._completion.close()
        super().mousePressEvent(event)

    @_logged
    def hideEvent(self, event) -> None:
        self._completion.close()
        super().hideEvent(event)


class CodeEdit(_Completing, QtWidgets.QPlainTextEdit):
    """A box of code.  `language`: "python", "toml" or "text" (no colours, no comments).  `source`
    and `checker`: see the module's docstring.  `first_line`: the number of its first line in the
    file (a recipe shown from line 12).  `accept_on_enter`: whether Enter takes a completion, as Tab
    does (else it starts a line); by default it does, but in TOML, where a value typed, as
    points = 100, is often the start of one offered, 1000.  `tab_moves_focus`: Tab goes on to the
    next field when no popup is open (a box of a few lines in a form), instead of indenting (Ctrl+M
    switches it).  `gutter`: the line numbers.  `fit_lines`: (least, most): the box is as tall as
    its lines, from `least` of them to `most` (beyond, it scrolls), and stays so as they change
    (height_for gives the height of a number of lines).

    load_text() and text_for_save() keep the file's line endings (Qt keeps only LF) and its indent,
    which Tab then uses; and every character, but those unkeepable() names: a text load_text is
    given that holds one is shown read-only.  set_read_only(why) makes it read-only for a reason of
    the caller's; read_only_reason says either.  The QPlainTextEdit API keeps working:
    setPlainText, toPlainText, textChanged (only for edits: recolouring does not emit it),
    extraSelections (only the mark layers in a read-only box), setExtraSelections (a layer of its
    own, kept when the editor redraws its marks), placeholderText, setReadOnly (the caller's lock,
    with no reason)."""

    dirtyChanged = Signal(bool)  #: the text was changed since it was loaded or saved (or is again as it was)
    saveRequested = Signal()  #: Ctrl+S

    def __init__(self, language: str = "python", *, read_only: bool = False, source=None, checker=None,
                 first_line: int = 1, accept_on_enter: bool | None = None, tab_moves_focus: bool = False,
                 gutter: bool = True, fit_lines: tuple[int, int] | None = None, parent=None):
        super().__init__(parent)
        self.language = "text"
        self._first = first_line
        self._indent, self._line_end = " " * 4, "\n"
        self._kept: str | None = None  # (the text as last loaded, set or saved: see revert)
        self._locked, self._lock_reason = False, ""  # (the caller's: setReadOnly, set_read_only)
        self._unkeepable = ""  # (what the text load_text was given cannot keep: see unkeepable)
        self._tab_moves_focus = tab_moves_focus
        self._enter_takes = accept_on_enter  # (None: as the language has it, see set_language)
        self._fit = fit_lines
        self._highlighter: _Highlighter | None = None
        self._colours_due = False  # (a highlighter is to be put on, once one is needed: see _lexed)
        self._comment = ""
        self._line_marks: dict[str, list[int]] = {}  # layer -> its lines (set_marks)
        self._find_spans: list[tuple[int, int]] = []
        self._problems: list = []
        self._problem_lines: dict[int, str] = {}  # block -> "error" or "warning"
        self._built: dict[str, list] = {}  # layer -> its ExtraSelections
        self._closers: list[QtGui.QTextCursor] = []  # (each just after a closer the editor put in itself)
        self._closer_block = -1
        self._edits = 0
        self._checker = checker
        self._failed = False  # (the checker failed: said once)
        self._find: _FindBar | None = None
        self._completion = _Completion(self, bool(accept_on_enter))
        self._completion.source = source
        self._gutter = _Gutter(self)
        self._gutter.setVisible(gutter)
        self.setProperty("role", "code")
        ui.fixed_pitch(self)
        self.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
        self.setCornerWidget(QtWidgets.QWidget())  # (where the two scroll bars meet: the box's own background)
        self.blockCountChanged.connect(self._fit_gutter)
        if fit_lines is not None:
            self.blockCountChanged.connect(self._fit_height)
            self.horizontalScrollBar().rangeChanged.connect(self._fit_height)  # (its bar shows, or goes)
        self.updateRequest.connect(self._scrolled)
        self.cursorPositionChanged.connect(self._cursor_moved)
        self.textChanged.connect(self._changed)
        self.document().modificationChanged.connect(self._modified)
        self._check_timer = QtCore.QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.setInterval(_CHECK_MS)
        self._check_timer.timeout.connect(self.check_now)
        self._tab_stops()
        self.setReadOnly(read_only)
        self.set_language(language)
        self._fit_gutter()
        self._fit_height()

    # -- what callers use ----------------------------------------------------------
    def set_language(self, language: str) -> None:
        """"python", "toml" or "text"."""
        if language not in LANGUAGES:
            raise ValueError(f"no such language: {language!r} (one of {', '.join(LANGUAGES)})")
        self.language = language
        self._comment = "#" if language in ("python", "toml") else ""
        if self._enter_takes is None:  # (TOML: Enter starts a line, Tab takes a completion; see the class)
            self._completion.accept_on_enter = language != "toml"
        old, self._highlighter = self._highlighter, None
        if old is not None:
            blocked, modified = self.blockSignals(True), self.document().isModified()
            try:  # (its formats are cleared in an edit: textChanged otherwise, and modified without undo)
                old.setDocument(None)
            finally:
                self.document().setModified(modified)
                self.blockSignals(blocked)
            old.deleteLater()
        self._colours_due = language in ("python", "toml")
        if self.isVisible():
            self._lexed()

    def set_first_line(self, n: int) -> None:
        """The number the gutter shows for the first line (the line of the file it is)."""
        self._first = n
        self._fit_gutter()
        self._gutter.update()

    def set_checker(self, checker) -> None:
        self._checker, self._failed = checker, False
        if checker is None:
            self._check_timer.stop()
            self.set_problems([])
        else:
            self._check_timer.start()

    @property
    def read_only_reason(self) -> str:
        """Why it is read-only, said when something is typed in it ("": nothing said): the caller's
        reason (set_read_only), else what the text load_text was given cannot keep (unkeepable)."""
        return (self._lock_reason if self._locked else "") or self._unkeepable

    def set_read_only(self, why: str) -> None:
        """Make it read-only for a reason of the caller's (`why`, said when something is typed in it:
        "the file is not yours to write"), or not (""): a text load_text was given that it cannot
        keep (unkeepable) keeps it read-only whatever this says."""
        self._lock_reason = why
        self.setReadOnly(bool(why))

    def load_text(self, text: str, keep_place: bool = False) -> None:
        """Show a file's text, to edit: its line ending (CRLF or LF) and indent (a tab, or N spaces)
        are remembered, it is not dirty, and nothing is left to undo; it is read-only while the text
        holds what it cannot keep (unkeepable).  `keep_place`: the same file read again, so the
        cursor stays on its line and the view where it was."""
        cursor = self.textCursor()
        line, col = cursor.blockNumber() + 1, _py(cursor.block().text(), cursor.positionInBlock())
        scrolled = self.verticalScrollBar().value()
        self._line_end = _newline_of(text)
        self._indent = _guess_indent(text)
        self.setPlainText(text)
        self._hold(unkeepable(text))
        self.document().setModified(False)
        self.document().clearUndoRedoStacks()
        if keep_place:
            self.go_to(line, col)
            self.verticalScrollBar().setValue(scrolled)

    def go_to(self, line: int, col: int = 0) -> None:
        """Put the cursor on line `line` of the text (from 1, as a complete.Problem counts; not the
        number the gutter shows, which starts at first_line), before its character `col` (from 0, a
        Python index; past the end of the line: at its end)."""
        doc = self.document()
        block = doc.findBlockByNumber(max(0, min(int(line) - 1, doc.blockCount() - 1)))
        cursor = QtGui.QTextCursor(block)
        cursor.setPosition(block.position() + min(_u16(block.text(), max(0, int(col))), block.length() - 1))
        self.setTextCursor(cursor)

    def height_for(self, lines: int) -> int:
        """The height that shows `lines` lines exactly (and the scroll bar under them while a line is
        wider than the box), as the box is laid out now: its margins are the window's stylesheet's
        once it is shown (fit_lines measures again then)."""
        first = self.document().firstBlock()
        self.blockBoundingRect(first)  # (lays it out; its rectangle itself is no line's height: the
        layout = first.layout()        # last block's has the document's bottom margin in it)
        line = layout.lineAt(0).height() if layout.lineCount() else \
            QtGui.QFontMetricsF(self.font()).lineSpacing()
        margins, bar = self.contentsMargins(), self.horizontalScrollBar()
        # (and a pixel more: Qt scrolls a box whose last line reaches its very bottom)
        height = lines * line + 2 * self.document().documentMargin() + 1 + margins.top() + margins.bottom()
        if bar.maximum() > bar.minimum():  # (a line wider than the box: its scroll bar takes room below)
            height += bar.sizeHint().height()
        return math.ceil(height)

    def text_for_save(self) -> str:
        """The text as the file should have it: with the line ending it was loaded with (and every
        character as it is, a no-break space too)."""
        text = self._plain()
        return text.replace("\n", "\r\n") if self._line_end == "\r\n" else text

    def is_dirty(self) -> bool:
        return self.document().isModified()

    def mark_saved(self) -> None:
        self._kept = self.text_for_save()
        self.document().setModified(False)

    def revert(self) -> None:
        """Throw the edits away: the text as it was last loaded, set or saved (mark_saved) again,
        not dirty, with the cursor on the same line."""
        if self.is_dirty() and self._kept is not None:
            self.load_text(self._kept, keep_place=True)
        self.document().setModified(False)

    def set_marks(self, layer: str, lines) -> None:
        """Tint whole lines (block numbers, from 0) as one layer: "diff", in the accent colour, the
        lines saving writes.  Layers are drawn in a fixed order, in new colours after retheme()."""
        lines = sorted({int(n) for n in lines})
        if lines:
            self._line_marks[layer] = lines
        else:
            self._line_marks.pop(layer, None)
        self._build_lines(layer)
        self._refresh_marks()

    def set_problems(self, problems) -> None:
        """Underline problems (complete.Problem: line from 1, col, end_col (None: to the end of the
        line), message, severity), with a dot in the gutter and the message on hover."""
        self._problems = list(problems or [])
        self._problem_lines = {}
        for problem in self._problems:
            line = int(problem.line) - 1
            if self._problem_lines.get(line) != "error":  # (an error's dot over a warning's)
                self._problem_lines[line] = _severity(problem)
        self._build_problems()
        self._refresh_marks()
        self._gutter.update()

    @_logged
    def check_now(self) -> None:
        """Run the checker now (it runs by itself 300 ms after the last change)."""
        self._check_timer.stop()
        if self._checker is None:
            return
        try:
            problems = list(self._checker(self._plain()) or [])
        except Exception:  # noqa: BLE001 - no marks, and the editing goes on
            _log_once(self, "the checker failed")
            problems = []
        self.set_problems(problems)

    def retheme(self) -> None:
        """Take the colours of the current theme (after ui.use): the code, the line numbers, the
        marks, the popup."""
        if self._highlighter is not None:
            self._highlighter.formats = _formats(ui.current())
            self._recolour()
        for layer in self._line_marks:
            self._build_lines(layer)
        self._set_find_marks(self._find_spans)
        self._build_problems()
        self._refresh_marks()
        self._gutter.update()
        self._completion.retheme()

    def show_find(self) -> None:
        """Open the find bar (Ctrl+F)."""
        if self._find is None:
            self._find = _FindBar(self)
        self._find.open()

    def setPlainText(self, text: str) -> None:
        self._completion.close()
        self._closers.clear()
        self._kept = text
        super().setPlainText(text)
        self._hold("")  # (not a text load_text was given: what that one could not keep is gone with it)

    def setReadOnly(self, on: bool) -> None:
        """The caller's lock (QPlainTextEdit's own); read-only also while the text holds what the box
        cannot keep (see read_only_reason)."""
        self._locked = bool(on)
        on = self._locked or bool(self._unkeepable)
        modified = self.document().isModified()
        super().setReadOnly(on)
        if self.isUndoRedoEnabled() == on:  # (nothing to undo in a box to read; and no copy kept of what is cut)
            self.setUndoRedoEnabled(not on)
            self.document().setModified(modified)  # (turning undo off marks the text modified: not an edit)
        if on:
            self._completion.close()
        self._refresh_marks()
        self._gutter.update()

    # -- the text ------------------------------------------------------------------
    def _plain(self) -> str:
        """The text exactly (toPlainText() makes a no-break space a space)."""
        return self.document().toRawText().replace("\u2029", "\n")

    def _hold(self, why: str) -> None:
        """Note what the text cannot keep (unkeepable; "": nothing): it is read-only while it holds that."""
        if why != self._unkeepable:
            self._unkeepable = why
            self.setReadOnly(self._locked)

    def _lexed(self) -> _Highlighter | None:
        """The highlighter, put on the first time one is needed: when the box is shown, or asked what
        its cursor is in (a string, a comment) or which of its brackets are code.  So Pygments is
        imported once a box of code shows, not while a window that has one is built."""
        if self._colours_due:
            self._colours_due = False
            lexer = _lexer(self.language)
            if lexer is not None:
                self._highlighter = _Highlighter(self.document(), lexer, self.language)
                self._recolour()
        return self._highlighter

    def _recolour(self) -> None:
        """Colour every line again (a new theme, a language), without textChanged: Qt emits it then,
        and a form would take it for an edit; and without the text marked modified, as Qt marks it
        when undo is off (a read-only box)."""
        if self._highlighter is None:
            return
        blocked, modified = self.blockSignals(True), self.document().isModified()
        try:
            self._highlighter.rehighlight()
        finally:
            self.document().setModified(modified)
            self.blockSignals(blocked)
        self.viewport().update()
        self._gutter.update()

    @_logged
    def _changed(self) -> None:
        self._edits += 1
        if self._checker is not None:
            self._check_timer.start()
        if self._find is not None and self._find.isVisible():
            self._find.edited()

    def _modified(self, on) -> None:
        self.dirtyChanged.emit(bool(on))

    def _tab_stops(self) -> None:
        self.setTabStopDistance(QtGui.QFontMetricsF(self.font()).horizontalAdvance(" ") * 4)

    def _role_ranges(self, block) -> list[tuple[int, int, str]]:
        """(start, end, role) of the coloured parts of a block, as Python indices."""
        self._lexed()
        text, out = block.text(), []
        for r in block.layout().formats():
            role = r.format.stringProperty(_ROLE_PROP)
            if role:
                out.append((_py(text, r.start), _py(text, r.start + r.length), role))
        return out

    def _context(self, block, col: int) -> str:
        """What the text before `col` (a Python index) leaves the cursor in: "string", "comment" or
        "code"."""
        text = block.text()[:col]
        h = self._lexed()
        if h is None:
            return _rough_context(text, self._comment)[0]
        try:
            tokens, stack = _lex_line(h.lexer, text, h.stack_before(block))
        except Exception:  # noqa: BLE001 - taken for code
            return "code"
        if stack[-1] in _string_states(h.lexer):
            return "string"
        return "comment" if tokens and h.role(tokens[-1][1]) == "comment" else "code"

    def _code_part(self, block, before: str) -> str:
        """`before` (the start of a block's text) without a comment at its end."""
        if not self._comment:
            return before
        if self._lexed() is None:
            at = _rough_context(before, self._comment)[1]
        else:
            at = next((a for a, _, role in self._role_ranges(block) if role == "comment"), None)
        return before[:at] if at is not None else before

    # -- keys ----------------------------------------------------------------------
    def event(self, event) -> bool:
        if event.type() == QtCore.QEvent.Type.ShortcutOverride:
            try:
                wanted = self._wants(event)
            except Exception:  # noqa: BLE001 - see keyPressEvent
                _log.exception("code editor: a key failed")
                wanted = False
            if wanted:  # (the key comes as a key press, and the window's shortcut does not fire)
                event.accept()
                return True
        return super().event(event)

    def _wants(self, event) -> bool:
        """Whether a key the window has a shortcut for is the editor's now."""
        k, mods = event.key(), event.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        editable = not self.isReadOnly()
        if self._completion.is_open() and k in (Qt.Key.Key_Escape, Qt.Key.Key_Tab, Qt.Key.Key_Backtab,
                                                 Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Up,
                                                 Qt.Key.Key_Down, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
            return True
        if k == Qt.Key.Key_Escape:  # (in a box to edit, Esc never goes back: VS Code's habit, the popup gone)
            return editable or (self._find is not None and self._find.isVisible())
        if ctrl and k == Qt.Key.Key_F and not mods & Qt.KeyboardModifier.AltModifier:
            return True
        if ctrl and k in (Qt.Key.Key_S, Qt.Key.Key_Slash, Qt.Key.Key_Space):
            return editable
        return k in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab) and not ctrl and editable

    def keyPressEvent(self, event) -> None:
        edits, at = self._edits, self.textCursor().position()
        try:
            done = self._key(event)
        except Exception:  # noqa: BLE001 - PyQt would end the program, and with it what was typed
            _log.exception("code editor: a key failed")
            return
        if done is None:
            super().keyPressEvent(event)
        if done == "taken":
            return
        try:
            self._after_key(event, edits, at)
        except Exception:  # noqa: BLE001 - as above
            _log.exception("code editor: a key failed")

    def _key(self, event):
        """Handle a key: None (Qt's own), "edit" (done here; completions may follow) or "taken" (done,
        and nothing follows)."""
        k, mods, typed = event.key(), event.modifiers(), event.text()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        if self._completion.key(event):
            return "taken"
        if ctrl and k == Qt.Key.Key_F and not alt:
            self.show_find()
            return "taken"
        if k == Qt.Key.Key_F3 and not ctrl and not alt:
            self._completion.close()
            if self._find is None or not self._find.field.text():
                self.show_find()
            else:
                self._find.again(back=shift)
            return "taken"
        if ctrl and k == Qt.Key.Key_S:
            if not self.isReadOnly():
                self.saveRequested.emit()
            return "taken"
        if k == Qt.Key.Key_Escape and self._find is not None and self._find.isVisible():
            self._find.close_bar()
            return "taken"
        if k == Qt.Key.Key_Home and not ctrl:
            self._completion.close()
            self._home(shift)
            return "taken"
        if ctrl and not shift and not alt and k == Qt.Key.Key_L:
            self._completion.close()
            self._select_line()
            return "taken"
        if self.isReadOnly():
            if typed and typed.isprintable() and not ctrl and self.read_only_reason:  # (typed in vain: say why)
                QtWidgets.QToolTip.showText(self.viewport().mapToGlobal(self.cursorRect().bottomLeft()),
                                            f"Read-only: {self.read_only_reason}", self)
            return None  # (Qt moves the cursor and copies; it changes nothing in a read-only box)
        if k == Qt.Key.Key_Escape:
            return "taken"  # (nothing open to close: Esc does nothing, as in VS Code)
        if ctrl and k == Qt.Key.Key_Space:
            self._completion.ask(True)
            return "taken"
        if ctrl and k == Qt.Key.Key_Slash:
            self._completion.close()
            self._toggle_comment()
            return "taken"
        if ctrl and not shift and not alt and k == Qt.Key.Key_M:  # (VS Code's: Tab moves the focus, or indents)
            self._tab_moves_focus = not self._tab_moves_focus
            QtWidgets.QToolTip.showText(self.viewport().mapToGlobal(self.cursorRect().bottomLeft()),
                                        "Tab moves the focus (Ctrl+M: Tab indents again)" if self._tab_moves_focus
                                        else "Tab indents (Ctrl+M: Tab moves the focus)", self)
            return "taken"
        if k in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab) and ctrl:  # (out of the box, whatever Tab does)
            self._completion.close()
            QtWidgets.QWidget.focusNextPrevChild(self, not (k == Qt.Key.Key_Backtab or shift))
            return "taken"
        if k in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            back = k == Qt.Key.Key_Backtab or shift
            if self._tab_moves_focus:
                QtWidgets.QWidget.focusNextPrevChild(self, not back)
            elif back:
                self._indent_lines(more=False)
            elif self.textCursor().hasSelection():
                self._indent_lines(more=True)
            else:
                self._insert_indent()
            return "taken"
        line_keys = {(Qt.Key.Key_BracketRight, True, False, False): lambda: self._indent_lines(more=True),
                     (Qt.Key.Key_BracketLeft, True, False, False): lambda: self._indent_lines(more=False),
                     (Qt.Key.Key_Up, False, False, True): lambda: self._move_lines(down=False),
                     (Qt.Key.Key_Down, False, False, True): lambda: self._move_lines(down=True),
                     (Qt.Key.Key_Up, False, True, True): lambda: self._copy_lines(down=False),
                     (Qt.Key.Key_Down, False, True, True): lambda: self._copy_lines(down=True),
                     (Qt.Key.Key_K, True, True, False): self._delete_lines}
        action = line_keys.get((k, ctrl, shift, alt))
        if action is not None:
            self._completion.close()
            action()
            return "taken"
        if k in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if ctrl:  # (a new line below this one, or above it with Shift, wherever the cursor is in it)
                self._open_line(above=shift)
                return "taken"
            self._newline()
            return "edit"
        if k == Qt.Key.Key_Backspace and not ctrl and not alt and self._backspace():
            return "edit"
        if len(typed) == 1 and typed.isprintable() and self._type_char(typed):
            return "edit"
        return None

    def _after_key(self, event, edits: int, at: int) -> None:
        """After a key: ask the source again when the text changed (typing), or close the popup when
        the cursor went elsewhere."""
        if self.isReadOnly() or self._completion.source is None:
            return
        if self._edits != edits:
            typed = event.text()
            if self._completion.is_open() or (typed and typed.isprintable()):
                self._completion.ask(False)
        elif self._completion.is_open() and self.textCursor().position() != at:
            self._completion.close()

    @_logged
    def inputMethodEvent(self, event) -> None:
        edits = self._edits
        super().inputMethodEvent(event)
        if event.commitString() and self._edits != edits and not self.isReadOnly():
            self._completion.ask(False)

    def _home(self, select: bool) -> None:
        """To the first character of the line; there already, to the start of the line."""
        cursor = self.textCursor()
        block = cursor.block()
        first = len(_lead(block.text()))
        target = 0 if cursor.positionInBlock() == first else first
        mode = QtGui.QTextCursor.MoveMode.KeepAnchor if select else QtGui.QTextCursor.MoveMode.MoveAnchor
        cursor.setPosition(block.position() + target, mode)
        self.setTextCursor(cursor)

    def _blocks(self) -> list:
        """The blocks the selection covers (the cursor's, without one); a selection that ends at the
        start of a line leaves that line out."""
        cursor, doc = self.textCursor(), self.document()
        first, last = doc.findBlock(cursor.selectionStart()), doc.findBlock(cursor.selectionEnd())
        if cursor.hasSelection() and last.blockNumber() > first.blockNumber() \
                and last.position() == cursor.selectionEnd():
            last = last.previous()
        blocks = [first]
        while blocks[-1].blockNumber() < last.blockNumber():
            blocks.append(blocks[-1].next())
        return blocks

    def _insert_indent(self) -> None:
        cursor = self.textCursor()
        if self._indent == "\t":
            cursor.insertText("\t")
        else:
            col = _py(cursor.block().text(), cursor.positionInBlock())
            cursor.insertText(" " * (len(self._indent) - col % len(self._indent)))
        self.setTextCursor(cursor)

    def _indent_lines(self, more: bool) -> None:
        """Indent (or dedent) each line of the selection by one step, as one step to undo."""
        cursor = self.textCursor()
        cursor.beginEditBlock()
        try:
            for block in self._blocks():
                text, edit = block.text(), QtGui.QTextCursor(block)
                if more:
                    if text.strip():
                        edit.insertText(self._indent)
                else:
                    n = _dedent_width(text, self._indent)
                    if n:
                        edit.setPosition(block.position() + n, QtGui.QTextCursor.MoveMode.KeepAnchor)
                        edit.removeSelectedText()
        finally:
            cursor.endEditBlock()

    def _toggle_comment(self) -> None:
        """Comment the lines (at the smallest indent of them), or uncomment them if all are."""
        mark = self._comment
        blocks = [b for b in self._blocks() if b.text().strip()]
        if not mark or not blocks:
            return
        off = all(b.text().lstrip().startswith(mark) for b in blocks)
        col = min(len(_lead(b.text())) for b in blocks)
        cursor = self.textCursor()
        cursor.beginEditBlock()
        try:
            for block in blocks:
                text, edit = block.text(), QtGui.QTextCursor(block)
                if off:
                    at = len(_lead(text))
                    n = len(mark) + (text[at + len(mark):at + len(mark) + 1] == " ")
                    edit.setPosition(block.position() + at)
                    edit.setPosition(block.position() + at + n, QtGui.QTextCursor.MoveMode.KeepAnchor)
                    edit.removeSelectedText()
                else:
                    edit.setPosition(block.position() + col)
                    edit.insertText(mark + " ")
        finally:
            cursor.endEditBlock()

    # -- VS Code's keys for whole lines: each one step to undo
    def _span(self) -> tuple:
        """(the first and last blocks the selection covers, the position where the first starts,
        where the last one's text ends, that text)."""
        blocks = self._blocks()
        first, last = blocks[0], blocks[-1]
        start, end = first.position(), last.position() + last.length() - 1
        cursor = QtGui.QTextCursor(self.document())
        cursor.setPosition(start)
        cursor.setPosition(end, QtGui.QTextCursor.MoveMode.KeepAnchor)
        return first, last, start, end, cursor.selectedText().replace("\u2029", "\n")

    def _reselect(self, anchor: int, pos: int) -> None:
        cursor = self.textCursor()
        cursor.setPosition(max(0, anchor))
        cursor.setPosition(max(0, pos), QtGui.QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)

    def _move_lines(self, down: bool) -> None:
        """Alt+Up, Alt+Down: the line (each selected line) up or down by one, past the line there."""
        first, last, start, end, text = self._span()
        other = last.next() if down else first.previous()
        if not other.isValid():
            return
        cursor = self.textCursor()
        anchor, pos = cursor.anchor(), cursor.position()
        past, size, at = other.text(), other.length(), other.position()
        edit = QtGui.QTextCursor(self.document())
        edit.beginEditBlock()
        if down:
            edit.setPosition(start)
            edit.setPosition(at + size - 1, QtGui.QTextCursor.MoveMode.KeepAnchor)
            edit.insertText(past + "\n" + text)
        else:
            edit.setPosition(at)
            edit.setPosition(end, QtGui.QTextCursor.MoveMode.KeepAnchor)
            edit.insertText(text + "\n" + past)
        edit.endEditBlock()
        shift = size if down else -size
        self._reselect(anchor + shift, pos + shift)

    def _copy_lines(self, down: bool) -> None:
        """Shift+Alt+Up, Shift+Alt+Down: a copy of the line (each selected line) above or below it,
        the cursor in the copy below (Down) or in the line above (Up)."""
        _, _, start, end, text = self._span()
        cursor = self.textCursor()
        anchor, pos = cursor.anchor(), cursor.position()
        edit = QtGui.QTextCursor(self.document())
        edit.setPosition(end)
        edit.insertText("\n" + text)
        shift = end - start + 1 if down else 0
        self._reselect(anchor + shift, pos + shift)

    def _delete_lines(self) -> None:
        """Ctrl+Shift+K: the line (each selected line) gone, the cursor in the line that comes up."""
        _, last, start, end, _ = self._span()
        cursor = self.textCursor()
        col = _py(cursor.block().text(), cursor.positionInBlock())
        edit = QtGui.QTextCursor(self.document())
        if last.next().isValid():
            edit.setPosition(start)
            edit.setPosition(end + 1, QtGui.QTextCursor.MoveMode.KeepAnchor)
        else:  # (the last line: with the line end before it)
            edit.setPosition(max(0, start - 1))
            edit.setPosition(end, QtGui.QTextCursor.MoveMode.KeepAnchor)
        edit.removeSelectedText()
        self.go_to(edit.blockNumber() + 1, col)

    def _open_line(self, above: bool) -> None:
        """Ctrl+Enter: a new line below this one, as Enter at its end makes; Ctrl+Shift+Enter: one
        above it, at its indent."""
        cursor = self.textCursor()
        block = cursor.block()
        if not above:
            cursor.clearSelection()
            cursor.setPosition(block.position() + block.length() - 1)
            self.setTextCursor(cursor)
            self._newline()
            return
        lead, at = _lead(block.text()), block.position()
        edit = QtGui.QTextCursor(block)
        edit.insertText(lead + "\n")
        cursor = QtGui.QTextCursor(self.document())
        cursor.setPosition(at + len(lead))
        self.setTextCursor(cursor)

    def _select_line(self) -> None:
        """Ctrl+L: the line selected, with its line end; again, the next line too."""
        cursor, doc = self.textCursor(), self.document()
        start = doc.findBlock(cursor.selectionStart()).position()
        last = doc.findBlock(cursor.selectionEnd())
        after = last.next()
        self._reselect(start, after.position() if after.isValid() else last.position() + last.length() - 1)

    def _newline(self) -> None:
        """Enter: a new line at the indentation of this one, one step more after ':' (Python) or an
        open bracket; "(|)" opens on three lines; a line of only spaces is left empty."""
        cursor = self.textCursor()
        cursor.beginEditBlock()
        try:
            if cursor.hasSelection():
                cursor.removeSelectedText()
            block = cursor.block()
            text = block.text()
            col = _py(text, cursor.positionInBlock())
            before, after = text[:col], text[col:]
            unit = self._indent
            if not before.strip():
                if after.strip():  # (in the indentation: the line moves down as it is)
                    QtGui.QTextCursor(block).insertText("\n")
                else:  # (a line of only spaces: they go, and the new line has them)
                    edit = QtGui.QTextCursor(block)
                    edit.movePosition(QtGui.QTextCursor.MoveOperation.EndOfBlock,
                                      QtGui.QTextCursor.MoveMode.KeepAnchor)
                    edit.removeSelectedText()
                    edit.insertText("\n" + before)
                    self.setTextCursor(edit)
                return
            rest = after.lstrip(" \t")
            if len(rest) < len(after):  # (the text moved to the new line starts where the indent says)
                edit = QtGui.QTextCursor(cursor)
                edit.setPosition(cursor.position() + len(after) - len(rest), QtGui.QTextCursor.MoveMode.KeepAnchor)
                edit.removeSelectedText()
            code = self._code_part(block, before).rstrip()
            lead = _lead(before)
            opener = code[-1:]
            if opener in ("(", "[", "{") and rest[:1] == _PAIRS[opener]:
                cursor.insertText("\n" + lead + unit)
                keep = cursor.position()
                cursor.insertText("\n" + lead)
                cursor.setPosition(keep)
            else:
                if opener in ("(", "[", "{") or (self.language == "python" and opener == ":"):
                    lead += unit
                elif self.language == "python" and not rest and _DEDENT_AFTER.match(before):
                    lead = lead[:-len(unit)] if lead.endswith(unit) else lead[:-1] if lead.endswith("\t") \
                        else lead[:max(0, len(lead) - len(unit))]
                cursor.insertText("\n" + lead)
            self.setTextCursor(cursor)
        finally:
            cursor.endEditBlock()

    def _backspace(self) -> bool:
        """Backspace between a pair the editor closed removes both; in the indentation it goes back
        to the stop before.  Whether it did either."""
        cursor = self.textCursor()
        if cursor.hasSelection():
            return False
        text = cursor.block().text()
        col = _py(text, cursor.positionInBlock())
        if not col:
            return False
        pos = cursor.position()
        if col < len(text) and _PAIRS.get(text[col - 1]) == text[col] and self._closed_here(pos):
            cursor.beginEditBlock()
            cursor.deletePreviousChar()
            cursor.deleteChar()
            cursor.endEditBlock()
            return True
        before = text[:col]
        if self._indent != "\t" and not before.strip() and before.endswith(" "):
            n = min(col % len(self._indent) or len(self._indent), len(before) - len(before.rstrip(" ")))
            cursor.setPosition(pos - n, QtGui.QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            return True
        return False

    def _type_char(self, ch: str) -> bool:
        """Brackets and quotes: step over a closer the editor put in; close an opener (or put a
        selection between the pair).  Whether it did."""
        cursor, doc = self.textCursor(), self.document()
        pos = cursor.position()
        if ch == ":" and self.language == "python" and not cursor.hasSelection():
            return self._clause_colon(cursor)
        if ch in _CLOSERS and not cursor.hasSelection() and self._closed_here(pos) \
                and doc.characterAt(pos) == ch:
            cursor.movePosition(QtGui.QTextCursor.MoveOperation.NextCharacter)
            self.setTextCursor(cursor)
            return True
        if ch not in _PAIRS or (ch in "\"'" and self.language == "text"):
            return False
        close = _PAIRS[ch]
        if cursor.hasSelection():
            start, end = cursor.selectionStart(), cursor.selectionEnd()
            cursor.beginEditBlock()
            edit = QtGui.QTextCursor(doc)
            edit.setPosition(end)
            edit.insertText(close)
            edit.setPosition(start)
            edit.insertText(ch)
            cursor.endEditBlock()
            cursor.setPosition(start + 1)
            cursor.setPosition(end + 1, QtGui.QTextCursor.MoveMode.KeepAnchor)
            self.setTextCursor(cursor)
            return True
        block = cursor.block()
        text = block.text()
        col = _py(text, cursor.positionInBlock())
        before, after = text[:col], text[col:]
        if after[:1] and after[:1] not in _CLOSE_BEFORE:
            return False
        if ch in "\"'":
            if self._context(block, col) != "code":
                return False
            if before.endswith(ch * 2) and not before.endswith(ch * 3):  # (a triple quote)
                return self._put_pair(cursor, ch, ch * 3)
            if before[-1:] == ch:
                return False
            word = _NAME_END.search(before)
            if word and not (self.language == "python" and word.group().lower() in _STRING_PREFIXES):
                return False  # (an apostrophe in a word)
        return self._put_pair(cursor, ch, close)

    def _clause_colon(self, cursor) -> bool:
        """The ':' of `else`, `elif ...`, `except ...` or `finally` typed at the end of its line: the
        line goes back to the indent of the statement it goes on (if, for, while, try...), as in
        VS Code; whether it did (else ':' goes in as any character)."""
        block = cursor.block()
        text = block.text()
        col = _py(text, cursor.positionInBlock())
        m = _CLAUSE.fullmatch(text[:col])
        if m is None or text[col:].strip() or self._context(block, col) != "code":
            return False
        lead = m.group(1)
        target = self._clause_lead(block, _width(lead), _CLAUSES[m.group(2) or m.group(3)])
        if target is None:
            return False
        cursor.beginEditBlock()
        cursor.insertText(":")
        edit = QtGui.QTextCursor(block)
        edit.setPosition(block.position() + len(lead), QtGui.QTextCursor.MoveMode.KeepAnchor)
        edit.insertText(target)
        cursor.endEditBlock()
        self.setTextCursor(cursor)
        return True

    def _clause_lead(self, block, width: int, openers: tuple):
        """The indent of the statement above that a clause indented `width` goes on (one of
        `openers`, less indented than it), or None: none (a def or class comes first), or it is
        there already."""
        limit, block = width, block.previous()
        for _ in range(_LOOK):
            if not block.isValid() or limit == 0:
                return None
            code = self._code_part(block, block.text()).rstrip()
            if code.strip():
                lead = _lead(code)
                if _width(lead) < limit:
                    m = _OPENER.match(code, len(lead))
                    word = m.group(1) if m else ""
                    if word in openers and code.endswith(":"):
                        return lead
                    if word in ("def", "class"):
                        return None
                    limit = _width(lead)
            block = block.previous()
        return None

    def _put_pair(self, cursor, opener: str, closer: str) -> bool:
        cursor.insertText(opener + closer)
        end = cursor.position()
        cursor.setPosition(end - len(closer))
        self.setTextCursor(cursor)
        self._mark_closers(end, len(closer))
        return True

    def _mark_closers(self, end: int, n: int) -> None:
        """The `n` characters before `end` (Qt's position) are closers the editor put in itself:
        typing one there steps over it."""
        for k in range(n):
            mark = QtGui.QTextCursor(self.document())
            mark.setPosition(end - k)
            self._closers.append(mark)
        del self._closers[:-20]

    def _closed_here(self, pos: int) -> bool:
        """Whether the character at `pos` is a closer the editor put in itself."""
        return any(mark.position() == pos + 1 for mark in self._closers)

    # -- completions (the host side of _Completion) ---------------------------------
    def _completion_text(self) -> tuple[str, int]:
        text = self._plain()
        return text, _py(text, self.textCursor().position())

    def _completion_replace(self, start: int, end: int, new: str, back: int = 0) -> None:
        text = self._plain()
        cursor = QtGui.QTextCursor(self.document())
        cursor.setPosition(_u16(text, start))
        cursor.setPosition(_u16(text, end), QtGui.QTextCursor.MoveMode.KeepAnchor)
        cursor.beginEditBlock()
        cursor.insertText(new)
        cursor.endEditBlock()
        after = cursor.position()
        tail = new[len(new) - back:]
        back = _u16(tail, len(tail))  # (Qt's units)
        cursor.setPosition(after - back)
        self.setTextCursor(cursor)
        self._mark_closers(after, back)  # (the closers after the cursor are the editor's)

    def _completion_anchor(self, typed: str) -> QtCore.QRect:
        cursor = self.textCursor()  # (a copy: moving it moves nothing in the box)
        cursor.setPosition(max(0, cursor.position() - _u16(typed, len(typed))))
        rect = self.cursorRect(cursor)
        return QtCore.QRect(self.viewport().mapToGlobal(rect.topLeft()), rect.size())

    # -- the mouse -------------------------------------------------------------------
    def viewportEvent(self, event) -> bool:
        if event.type() == QtCore.QEvent.Type.ToolTip:
            return _tip(event, self._problem_at(event.pos()), self.viewport())
        return super().viewportEvent(event)

    @_logged
    def _problem_at(self, point) -> str:
        cursor = self.cursorForPosition(point)
        block = cursor.block()
        col = _py(block.text(), cursor.positionInBlock())
        found = []
        for problem in self._problems:
            if int(problem.line) - 1 != block.blockNumber():
                continue
            end = problem.end_col if problem.end_col is not None else len(block.text())
            if problem.col <= col <= max(end, problem.col + 1):
                found.append(str(problem.message))
        return "\n".join(found)

    @_logged
    def _problems_on(self, line: int) -> str:
        return "\n".join(str(p.message) for p in self._problems if int(p.line) - 1 == line)

    # -- the gutter ----------------------------------------------------------------
    def _number(self, block: int) -> str:
        """The line number the gutter shows for a block (from 0)."""
        return str(self._first + block)

    def _gutter_width(self) -> int:
        if self._gutter.isHidden():  # (no line numbers: `gutter` False)
            return 0
        digits = len(str(max(1, self._first + max(1, self.blockCount()) - 1)))
        numbers = QtGui.QFontMetrics(self.font()).horizontalAdvance("9") * max(2, digits)
        return _Gutter.LEFT + numbers + _Gutter.RIGHT

    @_logged
    def _fit_gutter(self, *_) -> None:
        self.setViewportMargins(self._gutter_width(), 0, 0, 0)
        self._place_gutter()

    @_logged
    def _fit_height(self, *_) -> None:
        """As tall as its lines, from the least to the most of fit_lines (without it: as it is)."""
        if self._fit is not None:
            least, most = self._fit
            self.setFixedHeight(self.height_for(max(least, min(most, self.blockCount()))))

    def _place_gutter(self) -> None:
        view = self.viewport().geometry()
        width = self._gutter_width()
        self._gutter.setGeometry(view.left() - width, view.top(), width, view.height())

    @_logged
    def _scrolled(self, rect, dy: int) -> None:
        if dy:
            self._gutter.scroll(0, dy)
            self._completion.close()
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())

    @_logged
    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place_gutter()
        if self._find is not None and self._find.isVisible():
            self._find.place()
        self._completion.follow()

    @_logged
    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._completion.follow()

    @_logged
    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QtCore.QEvent.Type.FontChange:
            self._tab_stops()
            self._fit_gutter()
        if event.type() in (QtCore.QEvent.Type.FontChange, QtCore.QEvent.Type.StyleChange):
            self._fit_height()

    @_logged
    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._colours_due:
            self._lexed()  # (its colours, before it is first drawn)
            self._refresh_marks()  # (and the bracket by its cursor, which waited for them)
        self._fit_height()  # (its margins are the window's stylesheet's once it is shown)

    @_logged
    def _block_at(self, y: int):
        """The block at height `y` of the gutter (the viewport's), or None."""
        block = self.firstVisibleBlock()
        top = self.blockBoundingGeometry(block).translated(self.contentOffset()).top()
        while block.isValid():
            bottom = top + self.blockBoundingRect(block).height()
            if top <= y < bottom:
                return block
            if top > y:
                return None
            block, top = block.next(), bottom
        return None

    def _paint_gutter(self, p: QtGui.QPainter, area: QtCore.QRect) -> None:
        t = ui.current()
        p.fillRect(area, QtGui.QColor(t.inset))
        p.setFont(self.font())
        metrics = QtGui.QFontMetrics(self.font())
        block = self.firstVisibleBlock()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        current = -1 if self.isReadOnly() else self.textCursor().blockNumber()
        right = self._gutter.width() - _Gutter.RIGHT
        while block.isValid() and top <= area.bottom():
            bottom = top + round(self.blockBoundingRect(block).height())
            if block.isVisible() and bottom >= area.top():
                n = block.blockNumber()
                p.setPen(QtGui.QColor(t.ink if n == current else t.muted))
                p.drawText(QtCore.QRect(0, top, right, metrics.height()), ui._flags(*ui._RIGHT),
                           self._number(n))
                kind = self._problem_lines.get(n)
                if kind is not None:
                    p.save()
                    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(QtGui.QColor(ui.STATUS[_SEVERITY_STATUS[kind]]))
                    p.drawEllipse(QtCore.QPointF(6, top + metrics.height() / 2), 3, 3)
                    p.restore()
            block, top = block.next(), bottom

    # -- marks: the extra selections, layer by layer ---------------------------------
    @_logged
    def _cursor_moved(self) -> None:
        block = self.textCursor().blockNumber()
        if block != self._closer_block:  # (the closers it put in are plain text once the cursor leaves)
            self._closers.clear()
            self._closer_block = block
        self._refresh_marks()
        self._gutter.update()

    @staticmethod
    def _selection(cursor: QtGui.QTextCursor, fmt: QtGui.QTextCharFormat):
        sel = QtWidgets.QTextEdit.ExtraSelection()
        sel.cursor = cursor
        sel.format = fmt
        return sel

    def _line_format(self, colour: QtGui.QColor) -> QtGui.QTextCharFormat:
        fmt = QtGui.QTextCharFormat()
        fmt.setBackground(colour)
        fmt.setProperty(QtGui.QTextFormat.Property.FullWidthSelection, True)
        return fmt

    def _build_lines(self, layer: str) -> None:
        fmt = self._line_format(ui.color(ui.current().accent, 0.18))
        doc, built = self.document(), []
        for n in self._line_marks.get(layer, []):
            block = doc.findBlockByNumber(n)
            if block.isValid():
                built.append(self._selection(QtGui.QTextCursor(block), fmt))
        self._built[layer] = built

    def _set_find_marks(self, spans: list) -> None:
        self._find_spans = list(spans)
        fmt = QtGui.QTextCharFormat()
        fmt.setBackground(ui.color(ui.current().series[3], 0.4 if ui.current().dark else 0.32))
        built = []
        for start, end in self._find_spans:
            cursor = QtGui.QTextCursor(self.document())
            cursor.setPosition(start)
            cursor.setPosition(end, QtGui.QTextCursor.MoveMode.KeepAnchor)
            built.append(self._selection(cursor, fmt))
        self._built["(find)"] = built
        self._refresh_marks()

    def _build_problems(self) -> None:
        doc, built = self.document(), []
        for problem in self._problems:
            block = doc.findBlockByNumber(int(problem.line) - 1)
            if not block.isValid():
                continue
            text = block.text()
            start = max(0, min(int(problem.col), len(text)))
            end = len(text) if problem.end_col is None else max(start, min(int(problem.end_col), len(text)))
            if end <= start:  # (a point: the character there, or the one before it at the end of the line)
                if start < len(text):
                    end = start + 1
                elif start:
                    start -= 1
                else:
                    continue
            colour = ui.STATUS[_SEVERITY_STATUS[_severity(problem)]]
            fmt = QtGui.QTextCharFormat()
            fmt.setUnderlineStyle(QtGui.QTextCharFormat.UnderlineStyle.WaveUnderline)
            fmt.setUnderlineColor(QtGui.QColor(colour))
            fmt.setBackground(ui.color(colour, 0.12))  # (Qt's wave is small: a tint shows where, too)
            cursor = QtGui.QTextCursor(block)
            cursor.setPosition(block.position() + _u16(text, start))
            cursor.setPosition(block.position() + _u16(text, end), QtGui.QTextCursor.MoveMode.KeepAnchor)
            built.append(self._selection(cursor, fmt))
        self._built["(problems)"] = built

    def setExtraSelections(self, selections) -> None:
        """Selections given from outside are one more layer, after the line layers, and stay when
        the editor redraws its own (set_marks() is the way whose colours follow a theme)."""
        self._built["(given)"] = list(selections)
        self._refresh_marks()

    def _refresh_marks(self) -> None:
        """Merge the layers, in their order: the current line, the line layers (diff first), those
        given to setExtraSelections, the matches found, the matching bracket, the problems."""
        t, out = ui.current(), []
        editable = not self.isReadOnly()
        if editable:
            line = QtGui.QTextCursor(self.textCursor())
            line.clearSelection()
            out.append(self._selection(line, self._line_format(ui.color(t.ink, 0.07 if t.dark else 0.045))))
        for layer in sorted(self._line_marks, key=lambda name: (name != "diff", name)):
            out += self._built.get(layer, [])
        out += self._built.get("(given)", [])
        out += self._built.get("(find)", [])
        if editable:
            out += self._bracket_marks(t)
        out += self._built.get("(problems)", [])
        super().setExtraSelections(out)

    def _bracket_marks(self, t: ui.Theme) -> list:
        cursor = self.textCursor()
        if cursor.hasSelection() or (self._colours_due and not self.isVisible()):
            return []  # (nobody sees it before the box is shown, and then it is marked: see showEvent)
        block = cursor.block()
        text = block.text()
        col = _py(text, cursor.positionInBlock())
        if _BRACKET.search(text, max(0, col - 1), col + 1) is None:  # (no bracket by the cursor)
            return []
        code = self._brackets(block)
        for at in (col - 1, col):
            if at in code:
                other = self._match_bracket(block, at, code)
                if other is None:
                    return []
                fmt = QtGui.QTextCharFormat()
                fmt.setBackground(ui.color(t.accent, 0.3 if t.dark else 0.22))
                marks = []
                for where, i in ((block, at), other):
                    mark = QtGui.QTextCursor(where)
                    mark.setPosition(where.position() + _u16(where.text(), i))
                    mark.setPosition(where.position() + _u16(where.text(), i + 1), QtGui.QTextCursor.MoveMode.KeepAnchor)
                    marks.append(self._selection(mark, fmt))
                return marks
        return []

    def _brackets(self, block) -> list[int]:
        """Where the brackets of a block are that are code (not in a string or a comment), as Python
        indices.  The colours of a line are read only when it has a bracket."""
        found = [m.start() for m in _BRACKET.finditer(block.text())]
        if not found:
            return found
        skip = [(a, b) for a, b, role in self._role_ranges(block) if role in ("string", "comment", "escape")]
        return [i for i in found if not any(a <= i < b for a, b in skip)] if skip else found

    def _match_bracket(self, block, at: int, brackets: list[int]):
        """The bracket that matches the one at `at` of `block` (`brackets`: its _brackets): (its
        block, its index), or None.  Brackets in strings and comments do not count; it looks _LOOK
        lines far at most."""
        mine = block.text()[at]
        forward = mine in "([{"
        other = _PAIRS[mine] if forward else {v: k for k, v in _PAIRS.items()}[mine]
        depth = 0
        found = [i for i in brackets if (i >= at if forward else i <= at)]  # (in its own line: from it on)
        for _ in range(_LOOK):
            if not block.isValid():
                return None
            if found is None:
                found = self._brackets(block)
            text = block.text()
            for i in (found if forward else reversed(found)):
                if text[i] == mine:
                    depth += 1
                elif text[i] == other:
                    depth -= 1
                    if depth == 0:
                        return block, i
            found, block = None, (block.next() if forward else block.previous())
        return None


# ---------------------------------------------------------------- a one-line field
class CodeLine(_Completing, QtWidgets.QLineEdit):
    """A one-line field with completions (a command's arguments).  Typing asks the source; Tab takes
    the item selected, or opens the completions (takes the only one), or, with none, goes on to the
    next field as usual.  Enter closes them and goes on as in any field (returnPressed); Esc closes
    them.  No colours, and nothing from the window's stylesheet needed: it works in a panel of
    another program, and the completions are drawn in the panel's `theme` (controls._Part's)."""

    def __init__(self, source=None, parent=None):
        super().__init__(parent)
        self._completion = _Completion(self, accept_on_enter=False)
        self._completion.source = source
        self._replacing = False
        self.theme: ui.Theme | None = None  #: what the completions are drawn in (None: see set_theme)
        self.textEdited.connect(self._edited)

    def set_theme(self, t: ui.Theme | None) -> None:
        """Draw the completions in theme `t` (None: in the `theme` of a widget it is in, as a panel's
        in another program, else the window's).  Not needed in a widget that has a `theme`."""
        self.theme = t
        self.retheme()

    def retheme(self) -> None:
        self._completion.retheme()

    @_logged
    def _edited(self, *_) -> None:
        if not self._replacing and self._completion.source is not None and not self.isReadOnly():
            self._completion.ask(False)

    def event(self, event) -> bool:
        try:
            kind = event.type()
            if kind == QtCore.QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Tab \
                    and not event.modifiers() & (Qt.KeyboardModifier.ControlModifier
                                                 | Qt.KeyboardModifier.AltModifier
                                                 | Qt.KeyboardModifier.ShiftModifier):
                if self._completion.is_open():  # (before Qt takes Tab to move the focus)
                    self._completion.take()
                    return True
                if self._tab_completes():
                    return True
            elif kind == QtCore.QEvent.Type.ShortcutOverride and self._completion.is_open() and event.key() in (
                    Qt.Key.Key_Escape, Qt.Key.Key_Tab, Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp,
                    Qt.Key.Key_PageDown):
                event.accept()
                return True
        except Exception:  # noqa: BLE001 - see CodeEdit.keyPressEvent
            _log.exception("code editor: a key failed")
        return super().event(event)

    def _tab_completes(self) -> bool:
        """Tab with no popup: take the only completion, or open them; False if there is none (or
        only what is typed already), and Tab moves on."""
        if self.isReadOnly():
            return False
        text, pos = self._completion_text()
        got = self._completion.query(True, text, pos)
        if got is None:
            return False
        start, items = got
        typed = text[start:pos]
        useful = [i for i in items if _inserted(i) != typed]
        if not useful:
            return False
        if len(items) == 1:
            self._completion.take(items[0], start)
        else:
            self._completion.show(start, items, typed)
        return True

    def keyPressEvent(self, event) -> None:
        try:
            if self._completion.key(event):
                return
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.key() == Qt.Key.Key_Space:
                if not self.isReadOnly():
                    self._completion.ask(True)
                return
        except Exception:  # noqa: BLE001 - see CodeEdit.keyPressEvent
            _log.exception("code editor: a key failed")
            return
        at = self.cursorPosition()
        super().keyPressEvent(event)
        if self._completion.is_open() and self.cursorPosition() != at and not event.text():
            self._completion.close()  # (the cursor moved away: Left, Right, Home, End)

    # -- the host side of _Completion
    def _completion_text(self) -> tuple[str, int]:
        text = self.text()
        return text, _py(text, self.cursorPosition())

    def _completion_replace(self, start: int, end: int, new: str, back: int = 0) -> None:
        text = self.text()
        a, b = _u16(text, start), _u16(text, end)
        self._replacing = True
        try:
            self.setSelection(a, b - a)
            self.insert(new)
            if back:
                tail = new[len(new) - back:]
                self.setCursorPosition(self.cursorPosition() - _u16(tail, len(tail)))  # (Qt's units)
        finally:
            self._replacing = False

    def _completion_anchor(self, typed: str) -> QtCore.QRect:
        cursor = self.cursorRect()
        x = cursor.left() + cursor.width() // 2 - self.fontMetrics().horizontalAdvance(typed)
        return QtCore.QRect(self.mapToGlobal(QtCore.QPoint(x, 0)), QtCore.QSize(1, self.height()))


def retheme_all(root: QtWidgets.QWidget) -> None:
    """Recolour every code box in `root`, and in the windows it owns (its dialogs, made with it as
    their parent: findChildren finds what is in them too), after ui.use()."""
    for kind in (CodeEdit, CodeLine):
        for box in ([root] if isinstance(root, kind) else []) + list(root.findChildren(kind)):
            box.retheme()
