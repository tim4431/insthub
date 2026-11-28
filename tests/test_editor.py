"""The code boxes (editor.py), run without a display: colours line by line, the editing keys, the
popup of completions (from small fake sources), problems, themes, and what a file keeps."""
import logging
import re
import sys
from pathlib import Path

import pytest

pytest.importorskip("insthub.qt", exc_type=ImportError)  # needs a Qt binding

from qt_helpers import QTest, active, key, offered, spin, type_text

from insthub import editor, qt
from insthub import widgets as ui
from insthub.complete import Item, Problem  # (what the editor is given: it reads them by name)

QtCore, QtGui, QtWidgets = qt.QtCore, qt.QtGui, qt.QtWidgets
Qt = QtCore.Qt
ROOT = Path(__file__).resolve().parent.parent
NONE = Qt.KeyboardModifier.NoModifier
CTRL = Qt.KeyboardModifier.ControlModifier
SHIFT = Qt.KeyboardModifier.ShiftModifier


MEMBERS = [Item("frequency", "property", "MHz"), Item("format_name", "method"), Item("power", "property", "dBm"),
           Item("reset", "command", "()", danger=True)]


def members(text, pos, explicit):
    """A source: a device's members after `synth.`, as typed (and all of them on Ctrl+Space)."""
    m = re.search(r"synth\.(\w*)$", text[:pos])
    if m is None:
        return (pos, MEMBERS) if explicit else None
    found = [i for i in MEMBERS if i.text.startswith(m.group(1))]
    return pos - len(m.group(1)), found


FAILURES: list = []  # what the editor logged as failed in a test (it logs instead of raising into Qt)


@pytest.fixture(autouse=True)
def app(qt_app):
    """The application in the light theme, Qt's offscreen notes kept out of the output (qt_app,
    conftest.py), and after each test no window left open and no failure the editor logged."""
    handler = _Failures()
    logging.getLogger("insthub").addHandler(handler)
    FAILURES.clear()
    yield qt_app
    logging.getLogger("insthub").removeHandler(handler)
    for widget in QtWidgets.QApplication.topLevelWidgets():
        widget.close()
    assert not FAILURES, FAILURES


class _Failures(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)

    def emit(self, record):
        if "code editor" in record.getMessage():
            FAILURES.append(record.getMessage())


def made(marked, language="python", **options):
    """A CodeEdit with the text `marked`, its cursor where "|" is."""
    at, text = marked.index("|"), marked.replace("|", "", 1)
    box = editor.CodeEdit(language, **options)
    box.load_text(text)
    cursor = box.textCursor()
    cursor.setPosition(editor._u16(text, at))  # (Qt counts an emoji twice)
    box.setTextCursor(cursor)
    return box


def shown(box):
    """Its text, with "|" where the cursor is."""
    text = box.toPlainText()
    at = editor._py(text, box.textCursor().position())
    return text[:at] + "|" + text[at:]


def select(box, start, end):
    cursor = box.textCursor()
    cursor.setPosition(start)
    cursor.setPosition(end, QtGui.QTextCursor.MoveMode.KeepAnchor)
    box.setTextCursor(cursor)


def in_window(*widgets):
    """The widgets in a window that is shown and active (focus and shortcuts need one), the focus in
    the first."""
    window = QtWidgets.QMainWindow()
    page = QtWidgets.QWidget()
    layout = QtWidgets.QVBoxLayout(page)
    for widget in widgets:
        layout.addWidget(widget)
    window.setCentralWidget(page)
    window.resize(640, 420)
    active(window, widgets[0])
    return window


def role_at(box, line, col):
    """The role (keyword, string, ...) the highlighter gave a character, or None.  A box that was
    not shown is coloured first, as it is once it shows."""
    box._lexed()
    block = box.document().findBlockByNumber(line)
    for r in block.layout().formats():
        if r.start <= col < r.start + r.length:
            return r.format.stringProperty(editor._ROLE_PROP) or None
    return None


def popup_of(box):
    return box._completion.popup


def popup_open(box) -> bool:
    return box._completion.is_open()


# ---------------------------------------------------------------- lexing line by line
def _roles(language):
    table, cache = editor._role_table(language), {}

    def role(ttype):
        if ttype not in cache:
            kind = ttype
            while kind is not None and kind not in table:
                kind = kind.parent
            cache[ttype] = table.get(kind) if kind is not None else None
        return cache[ttype]
    return role


def _per_char(tokens, n, role):
    out = [None] * n
    for pos, ttype, value in tokens:
        for i in range(pos, min(n, pos + len(value))):
            out[i] = (role(ttype), ttype)
    return out


def _by_line(lexer, text):
    tokens, stack, base = [], ("root",), 0
    for line in text.split("\n"):
        got, stack = editor._lex_line(lexer, line + "\n", stack)
        tokens += [(base + pos, ttype, value) for pos, ttype, value in got]
        base += len(line) + 1
    return tokens


def _files():
    """insthub's own .py and .toml files: its package, tests and examples, and pyproject.toml (not
    what else is in the checkout: a virtualenv, a scratch file not in UTF-8)."""
    yield ROOT / "pyproject.toml"
    for folder in ("insthub", "tests", "examples"):
        for path in sorted((ROOT / folder).rglob("*")):
            parts = path.relative_to(ROOT).parts
            if path.suffix in (".py", ".toml") and path.is_file() and not any(p.startswith(".") or p == "__pycache__"
                                                                               for p in parts):
                yield path


def test_lexing_line_by_line_colours_as_the_whole_document_does():
    """Each line is lexed from the state the line before ended in.  It gives every character of
    every .py and .toml file here the role that lexing the whole file gives it, but for docstrings:
    the whole file's lexer takes one as a single token (String.Doc), line by line its lines are a
    string's, where placeholders such as {name} and escapes take the "escape" role."""
    pytest.importorskip("pygments")
    from pygments.token import String
    files = list(_files())
    assert len(files) > 30
    checked = 0
    for path in files:
        language = "python" if path.suffix == ".py" else "toml"
        lexer, role = editor._lexer(language), _roles(language)
        text = path.read_text(encoding="utf-8")
        whole = _per_char(lexer.get_tokens_unprocessed(text), len(text), role)
        lines = _per_char(_by_line(lexer, text), len(text), role)
        for i, (a, b) in enumerate(zip(whole, lines)):
            if a is None or b is None or a[0] == b[0]:
                continue
            docstring = a[1] in String.Doc and b[0] in ("string", "escape")
            line = text.count("\n", 0, i) + 1
            assert docstring, f"{path.relative_to(ROOT)}:{line}: {a} as a whole, {b} line by line"
        assert not [b for b in lines if b and b[0] == "error"], path  # (no false error colour)
        checked += len(text)
    assert checked > 100_000


TOML = '''# a server
[server]
name = "bench"
allowed = [
  "10.0.0.0/8",   # the lab network
  "192.168.1.0/24",
]

[devices.synth]
driver = "insthub.sim:SimSynth"
"quoted key".bare = 0xDEAD
site."b c".d = 'literal'
when = 1979-05-27T07:32:00Z
day = 1979-05-27
lazy = true
presets = [
  { name = "fast", rate = 1e6 },
  { name = "slow", rate = 1_000.5 },
]
channels = [1, 2,
            3, 4]
note = """two
lines"""
raw = \'\'\'one
two\'\'\'
'''


def test_a_toml_file_with_arrays_over_lines_and_inline_tables_has_no_error():
    pytest.importorskip("pygments")
    box = editor.CodeEdit("toml", read_only=True)
    box.load_text(TOML)
    lines = TOML.split("\n")
    for n, line in enumerate(lines):
        for col in range(len(line)):
            assert role_at(box, n, col) != "error", (n + 1, line)
    at = {text: (n, line.index(text)) for n, line in enumerate(lines) for text in
          ("[devices.synth]", "driver", "0xDEAD", "bare", "1979-05-27T07:32:00Z", "true", "rate", '"slow"', "3, 4",
           "# the lab", "lines", "two'''", '"quoted key"')
          if text in line and (text, n) != ("lines", 0)}
    assert role_at(box, *at["[devices.synth]"]) == "table"
    for name in ("driver", "bare", "rate"):
        assert role_at(box, *at[name]) == "key", name
    for value in ("0xDEAD", "1979-05-27T07:32:00Z", "3, 4"):
        assert role_at(box, *at[value]) == "number", value
    assert role_at(box, *at["true"]) == "constant"
    for text in ('"slow"', "lines", "two'''", '"quoted key"'):
        assert role_at(box, *at[text]) == "string", text
    assert role_at(box, *at["# the lab"]) == "comment"


def test_python_keywords_soft_keywords_and_names():
    pytest.importorskip("pygments")
    code = ('match point:\n    case [x, 0]:\n        pass\nre.match(a)\ntype Pair = tuple[int, int]\n'
            'kind = type(x)\n@recipe\ndef tune(self):\n    return f"{self.x!r} and {y}"\nclass A: pass\n')
    box = made(code + "|")
    lines = code.split("\n")

    def at(n, text, nth=0):
        return role_at(box, n, [m.start() for m in re.finditer(re.escape(text), lines[n])][nth])

    assert at(0, "match") == at(1, "case") == at(2, "pass") == "keyword"
    assert at(3, "match") is None  # (a method, not the soft keyword)
    assert at(4, "type") == "keyword" and at(5, "type") == "builtin"
    assert at(6, "@recipe") == "decorator" and at(7, "tune") == "function" and at(7, "self") == "self"
    assert at(8, 'f"') == "keyword" and at(8, '"') == "string" and at(8, "{") == "escape"
    assert at(8, "self") == "self"  # (code inside the f-string's braces)
    assert at(9, "A") == "class"


def test_an_unclosed_triple_quote_colours_the_lines_after_it():
    pytest.importorskip("pygments")
    code = "".join(f"x{n} = {n}\n" for n in range(60))
    box = made("|" + code)
    assert role_at(box, 50, 0) is None and role_at(box, 50, 6) == "number"
    box.textCursor().insertText('"""')
    assert role_at(box, 50, 0) == "string"
    box.undo()
    assert role_at(box, 50, 0) is None and role_at(box, 50, 6) == "number"


# ---------------------------------------------------------------- editing keys
@pytest.mark.parametrize("before, after", [
    ("def f():|", "def f():\n    |"),
    ("if x:  # note|", "if x:  # note\n    |"),
    ("    x = foo(|)", "    x = foo(\n        |\n    )"),
    ("    x = [|", "    x = [\n        |"),
    ("def f():\n    return x|", "def f():\n    return x\n|"),
    ("    y = 1|", "    y = 1\n    |"),
    ("    x = f(a, |  b)", "    x = f(a, \n    |b)"),
    ("  |  x", "\n  |  x"),
    ("x\n    |", "x\n\n    |"),
    ("x = 'a:b'|", "x = 'a:b'\n|"),
])
def test_enter_keeps_the_indentation_and_adds_one_after_a_colon_or_a_bracket(before, after):
    box = made(before)
    key(box, Qt.Key.Key_Return, text="\r")
    assert shown(box) == after
    box.undo()  # (one step)
    assert shown(box).replace("|", "") == before.replace("|", "")


def test_enter_in_toml_opens_an_array_on_three_lines():
    box = made("allowed = [|]", "toml")
    key(box, Qt.Key.Key_Return, text="\r")
    assert shown(box) == "allowed = [\n    |\n]"
    box = made("[server]|", "toml")  # (a ':' or a header adds nothing in TOML)
    key(box, Qt.Key.Key_Return, text="\r")
    assert shown(box) == "[server]\n|"


def test_tab_and_shift_tab_indent_the_selected_lines_as_one_step():
    box = made("|a\n    b\n\nc\nd")
    select(box, 0, len("a\n    b\n\nc\n"))  # (to the start of "d": that line is not taken)
    key(box, Qt.Key.Key_Tab, text="\t")
    assert box.toPlainText() == "    a\n        b\n\n    c\nd"
    box.undo()
    assert box.toPlainText() == "a\n    b\n\nc\nd"
    box.redo()
    box.selectAll()
    key(box, Qt.Key.Key_Backtab, SHIFT)
    assert box.toPlainText() == "a\n    b\n\nc\nd"
    key(box, Qt.Key.Key_Backtab, SHIFT)
    assert box.toPlainText() == "a\nb\n\nc\nd"


def test_tab_without_a_selection_goes_to_the_next_stop():
    box = made("ab|")
    key(box, Qt.Key.Key_Tab, text="\t")
    assert shown(box) == "ab  |"
    box = made("      |x")  # (a step of 6 is no indent: 4 then)
    key(box, Qt.Key.Key_Backtab, SHIFT)
    assert shown(box) == "    |x"
    box = made("if a:\n  if b:\n    |x")  # (a file indented by 2)
    key(box, Qt.Key.Key_Tab, text="\t")
    assert shown(box) == "if a:\n  if b:\n      |x"


def test_tab_moves_the_focus_in_a_box_that_says_so():
    box = made("x = 1|", "toml", tab_moves_focus=True)
    other = QtWidgets.QLineEdit()
    window = in_window(box, other)
    assert QtWidgets.QApplication.focusWidget() is box
    QTest.keyClick(box, Qt.Key.Key_Tab)
    assert box.toPlainText() == "x = 1" and QtWidgets.QApplication.focusWidget() is other
    window.close()


def test_backspace_in_the_indentation_goes_back_to_the_stop_before():
    box = made("if a:\n    if b:\n        |x")
    key(box, Qt.Key.Key_Backspace)
    assert shown(box) == "if a:\n    if b:\n    |x"
    box = made("     |x")
    key(box, Qt.Key.Key_Backspace)
    assert shown(box) == "    |x"
    box = made("    a|")
    key(box, Qt.Key.Key_Backspace)
    assert shown(box) == "    |"


def test_brackets_close_themselves_and_the_closer_is_typed_over():
    box = made("x = |")
    type_text(box, "(")
    assert shown(box) == "x = (|)"
    type_text(box, "[1")
    assert shown(box) == "x = ([1|])"
    type_text(box, "])")
    assert shown(box) == "x = ([1])|"
    box = made("x = |")
    type_text(box, "(")
    key(box, Qt.Key.Key_Backspace)  # (between the pair: both go)
    assert shown(box) == "x = |"


def test_a_closer_the_editor_did_not_put_in_is_typed():
    box = made("x = f(|)")
    type_text(box, ")")
    assert shown(box) == "x = f()|)"
    box = made("x = (|)")
    key(box, Qt.Key.Key_Backspace)
    assert shown(box) == "x = |)"
    box = made("|abc")
    type_text(box, "(")  # (before a word: not closed)
    assert shown(box) == "(|abc"


def test_quotes_close_outside_strings_words_and_comments():
    box = made("x = |")
    type_text(box, '"a"')
    assert shown(box) == 'x = "a"|'
    box = made("x = |")
    type_text(box, '"""')
    assert shown(box) == 'x = """|"""'
    box = made("x = f|")
    type_text(box, '"')
    assert shown(box) == 'x = f"|"'
    for before, typed, after in (("don|", "'", "don'|"), ('x = "abc |', "'", 'x = "abc \'|'),
                                 ("x = 1  # say |", '"', 'x = 1  # say "|'), ('s = """\nabc |', '"', 's = """\nabc "|')):
        box = made(before)
        type_text(box, typed)
        assert shown(box) == after, before


def test_a_selection_typed_over_with_a_bracket_or_quote_is_put_between_them():
    box = made("x = |abc")
    select(box, 4, 7)
    type_text(box, "(")
    assert box.toPlainText() == "x = (abc)" and box.textCursor().selectedText() == "abc"


def test_ctrl_slash_comments_the_lines_at_their_smallest_indent():
    box = made("|    a = 1\n\n        b = 2\n")
    select(box, 0, len("    a = 1\n\n        b = 2"))
    key(box, Qt.Key.Key_Slash, CTRL, "/")
    assert box.toPlainText() == "    # a = 1\n\n    #     b = 2\n"
    key(box, Qt.Key.Key_Slash, CTRL, "/")
    assert box.toPlainText() == "    a = 1\n\n        b = 2\n"
    key(box, Qt.Key.Key_Slash, CTRL, "/")
    box.undo()  # (one step)
    assert box.toPlainText() == "    a = 1\n\n        b = 2\n"
    box = made("x = 1|", "toml")
    key(box, Qt.Key.Key_Slash, CTRL, "/")
    assert box.toPlainText() == "# x = 1"
    box = made("x = 1|", "text")  # (text has no comments)
    key(box, Qt.Key.Key_Slash, CTRL, "/")
    assert box.toPlainText() == "x = 1"


def test_home_goes_to_the_first_character_then_to_the_start():
    box = made("    x = 1|")
    key(box, Qt.Key.Key_Home)
    assert shown(box) == "    |x = 1"
    key(box, Qt.Key.Key_Home)
    assert shown(box) == "|    x = 1"
    key(box, Qt.Key.Key_Home)
    assert shown(box) == "    |x = 1"
    key(box, Qt.Key.Key_End)
    key(box, Qt.Key.Key_Home, SHIFT)
    assert box.textCursor().selectedText() == "x = 1"


def test_a_read_only_box_changes_by_no_key(app):
    asked = []
    box = made("def f(x):\n    |return (x)\n", read_only=True, source=lambda *a: asked.append(a) or (0, MEMBERS))
    window = in_window(box)
    QtWidgets.QApplication.clipboard().setText("pasted")
    before = box.toPlainText()
    for k, mods, text in ((Qt.Key.Key_Return, NONE, "\r"), (Qt.Key.Key_Tab, NONE, "\t"),
                          (Qt.Key.Key_Backtab, SHIFT, ""), (Qt.Key.Key_Backspace, NONE, "\x08"),
                          (Qt.Key.Key_Delete, NONE, "\x7f"), (Qt.Key.Key_Slash, CTRL, "/"),
                          (Qt.Key.Key_X, NONE, "x"), (Qt.Key.Key_ParenLeft, NONE, "("),
                          (Qt.Key.Key_QuoteDbl, NONE, '"'), (Qt.Key.Key_V, CTRL, "\x16"),
                          (Qt.Key.Key_Space, CTRL, " "), (Qt.Key.Key_X, CTRL, "\x18"), (Qt.Key.Key_Z, CTRL, "\x1a")):
        key(box, k, mods, text)
        assert box.toPlainText() == before, (k, mods)
    select(box, 0, 5)
    QTest.keyClick(box, Qt.Key.Key_Delete)
    assert box.toPlainText() == before and not box.is_dirty() and not asked and not popup_open(box)
    assert box.extraSelections() == []  # (no current line or bracket in a box to read)
    box.set_marks("diff", [1])
    assert [m.cursor.block().text() for m in box.extraSelections()] == ["    return (x)"]
    window.close()


def test_selections_set_from_outside_stay_when_the_cursor_moves():
    box = made("a = 1\nb = 2\n|", "toml", read_only=True)
    mark = QtWidgets.QTextEdit.ExtraSelection()
    mark.cursor = QtGui.QTextCursor(box.document().findBlockByNumber(1))
    fmt = QtGui.QTextCharFormat()
    fmt.setBackground(QtGui.QColor("#ff0000"))
    mark.format = fmt
    box.setExtraSelections([mark])  # (as forms.py marks the lines saving writes)
    box.moveCursor(QtGui.QTextCursor.MoveOperation.Start)
    box.set_marks("diff", [0])
    assert [m.cursor.block().text() for m in box.extraSelections()] == ["a = 1", "b = 2"]
    box.setExtraSelections([])
    assert [m.cursor.block().text() for m in box.extraSelections()] == ["a = 1"]


# ---------------------------------------------------------------- completions
def test_typing_opens_the_popup_and_tab_takes_the_item_as_one_step():
    box = made("x = |", source=members)
    window = in_window(box)
    type_text(box, "synth.")
    assert offered(box) == [i.text for i in MEMBERS]
    type_text(box, "f")
    assert offered(box) == ["frequency", "format_name"]
    assert popup_of(box).current().text == "frequency"
    assert QtWidgets.QApplication.focusWidget() is box  # (the popup never takes the keyboard)
    key(box, Qt.Key.Key_Down)
    assert popup_of(box).current().text == "format_name"
    key(box, Qt.Key.Key_Down)  # (round the end)
    assert popup_of(box).current().text == "frequency"
    key(box, Qt.Key.Key_Tab, text="\t")
    assert shown(box) == "x = synth.frequency|" and not popup_open(box)
    box.undo()
    assert shown(box) == "x = synth.f|"
    type_text(box, "rx")  # (typing goes on asking: nothing matches, it closes)
    assert not popup_open(box)
    window.close()


def test_enter_takes_the_item_or_starts_a_line_as_the_box_says():
    box = made("x = |", source=members)
    window = in_window(box)
    type_text(box, "synth.po")
    key(box, Qt.Key.Key_Return, text="\r")
    assert shown(box) == "x = synth.power|"
    window.close()
    box = made("x = |", source=members, accept_on_enter=False)
    window = in_window(box)
    type_text(box, "synth.po")
    assert popup_open(box)
    key(box, Qt.Key.Key_Return, text="\r")
    assert shown(box) == "x = synth.po\n|" and not popup_open(box)
    window.close()


def test_in_toml_enter_starts_a_line_unless_the_box_says_it_takes_the_item():
    def values(text, pos, explicit):  # (a value offered from what is typed: the default 1000 for 100)
        m = re.search(r"\d+$", text[:pos])
        return (m.start(), [Item("1000", "value")]) if m else None

    for options, after in (({}, "points = 100\n|"), ({"accept_on_enter": True}, "points = 1000|")):
        box = made("points = |", "toml", source=values, **options)
        window = in_window(box)
        type_text(box, "100")
        assert popup_open(box)
        key(box, Qt.Key.Key_Return, text="\r")
        assert shown(box) == after, options
        window.close()


def test_esc_closes_the_popup_and_not_the_window_s_page():
    box = made("x = |", source=members)
    window = in_window(box)
    fired = []
    for keys in ("Esc", QtGui.QKeySequence.StandardKey.Find):
        action = (getattr(QtGui, "QAction", None) or QtWidgets.QAction)(window)
        action.setShortcut(QtGui.QKeySequence(keys))
        action.triggered.connect(lambda *_, keys=keys: fired.append(keys))
        window.addAction(action)
    QTest.keyClicks(box, "synth.f")
    assert popup_open(box)
    QTest.keyClick(box, Qt.Key.Key_Escape)
    assert not popup_open(box) and fired == [] and box.toPlainText() == "x = synth.f"
    QTest.keyClick(box, Qt.Key.Key_F, CTRL)  # (the box's find, not the window's)
    assert box._find.isVisible() and fired == []
    QTest.keyClick(box._find.field, Qt.Key.Key_Escape)
    assert not box._find.isVisible() and fired == []
    QTest.keyClick(box, Qt.Key.Key_Escape)  # (nothing of the box's open: still never the window's Esc,
    assert fired == [] and box.toPlainText() == "x = synth.f"  # which would leave the page: VS Code's habit)
    box.setReadOnly(True)
    QTest.keyClick(box, Qt.Key.Key_Escape)  # (a box only to read: the window's)
    assert fired == ["Esc"]
    window.close()


def test_ctrl_space_asks_explicitly_and_again_asks_once_more():
    asked = []

    def source(text, pos, explicit):
        asked.append((text[:pos], explicit))
        if text[:pos].endswith("= "):
            return pos, [Item("true", "value"), Item("false", "value")]
        if explicit:
            return pos, [Item("lazy", "key", insert="lazy = ", again=True)]
        return None

    box = made("|", "toml", source=source)
    window = in_window(box)
    key(box, Qt.Key.Key_Space, CTRL, " ")
    assert asked == [("", True)] and popup_open(box)
    key(box, Qt.Key.Key_Tab, text="\t")
    assert shown(box) == "lazy = |" and asked[-1] == ("lazy = ", False)
    assert offered(box) == ["true", "false"]
    key(box, Qt.Key.Key_Tab, text="\t")
    assert shown(box) == "lazy = true|" and not popup_open(box)
    window.close()


def test_the_popup_closes_when_the_focus_or_the_cursor_goes_elsewhere():
    box = made("x = |", source=members)
    other = QtWidgets.QLineEdit()
    window = in_window(box, other)
    type_text(box, "synth.")
    assert popup_open(box)
    key(box, Qt.Key.Key_Left)
    assert not popup_open(box)
    key(box, Qt.Key.Key_End)
    type_text(box, "p")
    assert popup_open(box)
    other.setFocus()
    spin(0.2, lambda: not popup_open(box))
    assert not popup_open(box)
    window.close()


def test_a_source_that_fails_leaves_the_typing_alone(caplog):
    def broken(text, pos, explicit):
        raise RuntimeError("broken source")

    box = made("x = |", source=broken)
    with caplog.at_level(logging.ERROR, "insthub"):
        type_text(box, "ab")
    assert shown(box) == "x = ab|" and not popup_open(box)
    assert sum("completions failed" in r.getMessage() for r in caplog.records) == 1  # (once, not per key)
    FAILURES.clear()  # (that one was meant)


def test_a_one_line_field_completes_on_tab_and_moves_on_without():
    def source(text, pos, explicit):
        word = re.search(r"\w*$", text[:pos]).group()
        found = [i for i in (Item("channel=", "param"), Item("chunk=", "param"), Item("gain=", "param"))
                 if i.text.startswith(word)] if word or explicit else []
        return pos - len(word), found

    line = editor.CodeLine(source)
    other = QtWidgets.QLineEdit()
    window = in_window(line, other)
    returned = []
    line.returnPressed.connect(lambda: returned.append(line.text()))
    type_text(line, "VPP g")  # (one candidate)
    assert popup_open(line)
    line._completion.close()
    QTest.keyClick(line, Qt.Key.Key_Tab)
    assert line.text() == "VPP gain=" and QtWidgets.QApplication.focusWidget() is line
    type_text(line, "2 ch")
    assert offered(line) == ["channel=", "chunk="]
    QTest.keyClick(line, Qt.Key.Key_Down)
    QTest.keyClick(line, Qt.Key.Key_Tab)
    assert line.text() == "VPP gain=2 chunk=" and not popup_open(line)
    type_text(line, "3 ")
    QTest.keyClick(line, Qt.Key.Key_Tab)  # (after a space every argument is offered: the popup)
    assert popup_open(line)
    QTest.keyClick(line, Qt.Key.Key_Escape)
    assert not popup_open(line) and line.text() == "VPP gain=2 chunk=3 "
    type_text(line, "ch")
    assert popup_open(line)
    QTest.keyClick(line, Qt.Key.Key_Return)  # (closes them, and runs as before)
    assert returned == ["VPP gain=2 chunk=3 ch"] and not popup_open(line)
    line.setText("VPP gain=2 x")
    QTest.keyClick(line, Qt.Key.Key_Tab)  # (nothing to complete: the next field)
    assert QtWidgets.QApplication.focusWidget() is other and line.text() == "VPP gain=2 x"
    window.close()


# ---------------------------------------------------------------- files, marks, problems, themes
def test_a_crlf_file_keeps_its_line_ends_and_a_tab_indented_one_its_tabs():
    box = made("|")
    box.load_text("a = 1\r\nb = 2\r\n")
    assert box.toPlainText() == "a = 1\nb = 2\n" and box.text_for_save() == "a = 1\r\nb = 2\r\n"
    assert not box.is_dirty()
    box.moveCursor(QtGui.QTextCursor.MoveOperation.End)
    type_text(box, "c = 3\n")
    assert box.text_for_save() == "a = 1\r\nb = 2\r\nc = 3\r\n" and box.is_dirty()
    box.load_text("def f():\n\tif x:\n\t\treturn 1\n\n")
    cursor = box.textCursor()
    cursor.setPosition(len("def f():\n\tif x:"))
    box.setTextCursor(cursor)
    key(box, Qt.Key.Key_Return, text="\r")
    type_text(box, "y = 2")
    key(box, Qt.Key.Key_Tab, text="\t")
    assert box.toPlainText().split("\n")[2] == "\t\ty = 2\t"
    key(box, Qt.Key.Key_Backspace)
    compile(box.text_for_save(), "tabs.py", "exec")  # (no TabError)
    box.load_text("x = 'a\u00a0b'\u2028\n")  # (a no-break space and a line separator stay as they are)
    assert box.text_for_save() == "x = 'a\u00a0b'\u2028\n"


@pytest.mark.parametrize("text, indent", [("def f():\n  if x:\n    pass\n", "  "), ("a\n\tb\n", "\t"),
                                          ("x = 1\n", "    "), ("def f():\n    x = (1,\n            2)\n", "    ")])
def test_the_indent_is_the_file_s_own(text, indent):
    assert editor._guess_indent(text) == indent


def test_the_gutter_counts_from_the_first_line_and_grows_with_its_digits():
    box = made("a\nb\n|c", first_line=7)
    narrow = box._gutter_width()
    assert [box._number(n) for n in range(3)] == ["7", "8", "9"]
    box.set_first_line(98)
    assert [box._number(n) for n in range(3)] == ["98", "99", "100"] and box._gutter_width() > narrow
    window = in_window(box)
    assert box._gutter.geometry().right() < box.viewport().geometry().left()
    assert box._gutter.height() == box.viewport().height()  # (not over the scroll bar)
    image = box._gutter.grab().toImage()
    assert image.width() == box._gutter_width()
    window.close()
    assert editor.CodeEdit(gutter=False)._gutter_width() == 0


def test_the_current_line_and_the_matching_bracket_are_marked():
    code = 'f(\n    ")",  # )\n\n    x)'  # (lines away, past one in a string and one in a comment)
    near, far, none = made('f(")", [b])|'), made(code + "|"), made("x = (|1,\n" + "y = f(2)\n" * 50)
    assert len(near.extraSelections()) == 1 and near._highlighter is None  # (the bracket waits for the
    window = in_window(near, far, none)                                    # colours: they come on show)
    marks = near.extraSelections()
    assert marks[0].format.property(QtGui.QTextFormat.Property.FullWidthSelection)
    brackets = sorted(m.cursor.selectionStart() for m in marks[1:])
    assert brackets == [1, 10]  # (the ")" in the string does not count)
    assert sorted(m.cursor.selectionStart() for m in far.extraSelections()[1:]) == [1, len(code) - 1]
    assert len(none.extraSelections()) == 1  # (none to match: no mark but the current line's)
    window.close()


def test_the_checker_runs_after_the_typing_stops():
    seen = []

    def checker(text):
        seen.append(text)
        return [Problem(2, 4, 7, "no such name"), Problem(3, 0, None, "unused", "warning")]

    box = made("x = 1\nab  bad\nyy\n|", checker=checker)
    assert seen == []  # (not before 300 ms)
    assert spin(2, lambda: seen)
    waves = [m for m in box.extraSelections()
             if m.format.underlineStyle() == QtGui.QTextCharFormat.UnderlineStyle.WaveUnderline]
    assert [(m.cursor.block().blockNumber(), m.cursor.selectedText()) for m in waves] == [(1, "bad"), (2, "yy")]
    assert waves[0].format.underlineColor() == QtGui.QColor(ui.STATUS["bad"])
    assert waves[1].format.underlineColor() == QtGui.QColor(ui.STATUS["busy"])
    assert box._problem_lines == {1: "error", 2: "warning"} and box._problems_on(1) == "no such name"
    window = in_window(box)
    rect = box.cursorRect(box.document().findBlockByNumber(1) and _cursor_at(box, len("x = 1\nab  b")))
    for target, point in ((box.viewport(), rect.center()), (box._gutter, QtCore.QPoint(5, rect.center().y()))):
        help_event = QtGui.QHelpEvent(QtCore.QEvent.Type.ToolTip, point, target.mapToGlobal(point))
        QtWidgets.QApplication.sendEvent(target, help_event)
        assert QtWidgets.QToolTip.text() == "no such name"
        QtWidgets.QToolTip.hideText()
    box.set_problems([])
    assert not box._problem_lines
    window.close()


def test_a_checker_that_gives_nonsense_is_logged_not_raised_into_qt():
    box = made("x = 1|", checker=lambda text: [object()])
    assert spin(2, lambda: FAILURES)
    assert "check_now failed" in FAILURES[0] and box.toPlainText() == "x = 1"
    FAILURES.clear()  # (that one was meant)


def _cursor_at(box, pos):
    cursor = QtGui.QTextCursor(box.document())
    cursor.setPosition(pos)
    return cursor


def test_a_click_on_a_line_number_puts_the_cursor_on_that_line():
    box = made("|a\nb\nc\nd\n")
    window = in_window(box)
    y = box.cursorRect(_cursor_at(box, len("a\nb\n"))).center().y()
    QTest.mouseClick(box._gutter, Qt.MouseButton.LeftButton, NONE, QtCore.QPoint(8, y))
    assert box.textCursor().blockNumber() == 2
    window.close()


def test_a_new_theme_recolours_the_code_and_the_marks_without_saying_it_changed():
    box = made("def f():\n    return 1\n|")
    box.set_marks("diff", [1])
    changed = []
    box.textChanged.connect(lambda: changed.append(1))

    def colours():
        box._lexed()  # (as when it is shown)
        keyword = next(r.format.foreground().color().name() for r in box.document().firstBlock().layout().formats()
                       if r.format.stringProperty(editor._ROLE_PROP) == "keyword")
        diff = next(m.format.background().color() for m in box.extraSelections()
                    if m.cursor.block().blockNumber() == 1 and m.format.background().color().alpha() > 30)
        return keyword, diff.name(), diff.alpha()

    light = colours()
    ui.use(ui.DARK)
    window = QtWidgets.QWidget()
    dialog = QtWidgets.QDialog(window)
    box.setParent(dialog)
    line = editor.CodeLine(parent=window)
    editor.retheme_all(window)
    dark = colours()
    assert light[0] != dark[0] and light[1] != dark[1]
    assert dark[1] == QtGui.QColor(ui.DARK.accent).name() and dark[2] == round(0.18 * 255)
    box.set_language("toml")
    box.set_language("python")
    spin(0.1)  # (Qt colours a document again a moment after a highlighter is put on it)
    assert changed == [] and not box.is_dirty()
    assert role_at(box, 0, 0) == "keyword"
    del line


def test_syntax_colours_read_well_in_both_themes():
    for t in (ui.LIGHT, ui.DARK):
        for role, source in editor._ROLE_COLOURS.items():
            colour = editor._colour(source, t)
            assert editor._contrast(colour, QtGui.QColor(t.inset)) >= 4.5, (t.name, role)


def test_the_font_is_fixed_pitch_under_the_window_s_stylesheet():
    box = made("x = 1|")
    window = in_window(box)
    window.setStyleSheet(ui.stylesheet(ui.LIGHT, 10.0))
    spin(0.05)
    assert QtGui.QFontInfo(box.font()).fixedPitch() and box.property("role") == "code"
    window.close()


def test_dirty_save_and_ctrl_s():
    box = made("x = 1|")
    dirty, saves = [], []
    box.dirtyChanged.connect(dirty.append)
    box.saveRequested.connect(lambda: saves.append(1))
    type_text(box, "2")
    assert box.is_dirty() and dirty == [True]
    key(box, Qt.Key.Key_S, CTRL, "\x13")
    assert saves == [1]
    box.mark_saved()
    assert not box.is_dirty() and dirty == [True, False]
    reader = made("x|", read_only=True)
    reader.saveRequested.connect(lambda: saves.append(2))
    key(reader, Qt.Key.Key_S, CTRL, "\x13")
    assert saves == [1]


def test_the_find_bar_marks_every_match_and_steps_through_them():
    box = made("|alpha beta\nAlpha gamma\nalphabet\n", read_only=True)
    window = in_window(box)
    key(box, Qt.Key.Key_F, CTRL, "\x06")
    bar = box._find
    assert bar.isVisible() and QtWidgets.QApplication.focusWidget() is bar.field
    QTest.keyClicks(bar.field, "alpha")
    found = [m for m in box.extraSelections() if m.format.background().color().alpha()]
    assert len(found) == 3 and bar.count.text() == "1 of 3"
    assert box.textCursor().selectionStart() == 0
    QTest.keyClick(bar.field, Qt.Key.Key_Return)
    assert box.textCursor().selectionStart() == len("alpha beta\n") and bar.count.text() == "2 of 3"
    QTest.keyClick(bar.field, Qt.Key.Key_Return, SHIFT)
    assert box.textCursor().selectionStart() == 0
    QTest.keyClick(bar.field, Qt.Key.Key_Return, SHIFT)  # (round the start)
    assert bar.count.text() == "3 of 3"
    QTest.keyClicks(bar.field, "zz")
    assert bar.count.text() == "No results"
    QTest.keyClick(bar.field, Qt.Key.Key_Escape)
    assert not bar.isVisible() and box.extraSelections() == [] and box.toPlainText().startswith("alpha beta")
    window.close()


def test_the_matches_follow_an_edit_while_the_find_bar_is_open():
    box = made("alpha\nbeta\n|")
    window = in_window(box)
    box.show_find()
    QTest.keyClicks(box._find.field, "a")
    assert box._find.count.text() == "1 of 3"
    box.setFocus()
    box.moveCursor(QtGui.QTextCursor.MoveOperation.End)
    searched = []
    box._find._find_all = lambda find=box._find._find_all: searched.append(1) or find()
    type_text(box, "gamma")
    assert searched == []  # (not at each key: once the typing stops for a moment)
    assert spin(2, lambda: searched)
    assert searched == [1] and len(box._find.matches) == 5 and box._find.count.text() == "5 found"
    window.close()


def test_without_pygments_it_still_edits_and_completes(monkeypatch, caplog):
    monkeypatch.setattr(editor, "_LEXERS", {})
    monkeypatch.setattr(editor, "_warned", [])
    for name in [m for m in sys.modules if m == "pygments" or m.startswith("pygments.")] + ["pygments"]:
        monkeypatch.setitem(sys.modules, name, None)
    with caplog.at_level(logging.WARNING, "insthub"):
        box = made("def f():|", source=members)
        window = in_window(box, editor.CodeEdit("toml"))  # (shown: each would be coloured now)
    assert box._highlighter is None
    assert [r.getMessage() for r in caplog.records if "without colours" in r.getMessage()] != []
    assert len(caplog.records) == 1  # (one line, once)
    key(box, Qt.Key.Key_Return, text="\r")
    type_text(box, 'x = ("a b')
    assert shown(box) == 'def f():\n    x = ("a b|")'
    type_text(box, "'")  # (in a string, by the rough count of quotes: not closed)
    assert shown(box) == 'def f():\n    x = ("a b\'|")'
    box.moveCursor(QtGui.QTextCursor.MoveOperation.End)
    type_text(box, "\nsynth.f")
    assert popup_open(box)
    key(box, Qt.Key.Key_Tab, text="\t")
    assert box.toPlainText().endswith("synth.frequency")
    key(box, Qt.Key.Key_Slash, CTRL, "/")
    assert box.toPlainText().endswith("# synth.frequency")
    window.close()


def test_a_wide_character_does_not_shift_colours_or_completions():
    pytest.importorskip("pygments")
    box = made('s = "\U0001f600"; x = 1|', source=members)
    text = box.document().firstBlock().text()
    one = text.index("1")
    assert role_at(box, 0, editor._u16(text, one)) == "number"
    type_text(box, "; synth.p")
    key(box, Qt.Key.Key_Tab, text="\t")
    assert box.toPlainText() == 's = "\U0001f600"; x = 1; synth.power'


def test_the_qt_index_of_an_emoji_s_text_is_read_without_a_loop_over_it():
    def slow(text, q):  # (what _py did, one character at a time)
        units = 0
        for i, ch in enumerate(text):
            if units >= q:
                return i
            units += 2 if ord(ch) > 0xFFFF else 1
        return len(text)

    for text in ("a\U0001f600b", "\U0001f600\U0001f600", "é\n\U0001d11e x", "\U0001f600", "x" * 50 + "\U0001f600"):
        for q in range(len(text) * 2 + 2):
            assert editor._py(text, q) == slow(text, q), (text, q)
    assert editor._py("é\n", 5) == 5  # (no emoji: Qt's index is Python's)


def test_a_text_holding_what_qt_keeps_only_as_a_line_break_is_not_to_edit():
    for ch in ("\u2029", "\ufdd0", "\ufdd1"):  # (Qt takes each for the end of a line: a save would write \n)
        text = f'x = 1\nNOTE = "pasted{ch}from a PDF"\n'
        why = editor.unkeepable(text)
        assert why.startswith(f"line 2 holds the character U+{ord(ch):04X}") and "line break" in why
        box = editor.CodeEdit("python")
        box.load_text(text)
        assert box.text_for_save() != text  # (what it is kept from)
    for ch in ("\u2028", "\x0c", "\x85", "\xa0", "\x00", "\ufeff"):  # (these a box keeps as they are)
        text = f"x = 1\n# a{ch}b\n"
        box = editor.CodeEdit("python")
        box.load_text(text)
        assert editor.unkeepable(text) == "" and box.text_for_save() == text, repr(ch)


def test_a_text_it_cannot_keep_is_read_only_whatever_the_caller_says():
    box = editor.CodeEdit("python")
    box.load_text('x = 1\nNOTE = "a b"\n')
    assert box.isReadOnly() and box.read_only_reason.startswith("line 2 holds the character U+2029")
    box.set_read_only("")  # (the caller has nothing against it: still read-only)
    assert box.isReadOnly() and box.read_only_reason.startswith("line 2 holds")
    box.set_read_only("the file is not yours to write")  # (the caller's reason first)
    assert box.read_only_reason == "the file is not yours to write"
    box.load_text("x = 1\n")
    assert box.isReadOnly() and box.read_only_reason == "the file is not yours to write"
    box.set_read_only("")
    assert not box.isReadOnly() and box.read_only_reason == "" and box.isUndoRedoEnabled()
    box.load_text("a b")
    assert box.isReadOnly()
    box.setPlainText("x = 2")  # (no longer the text load_text was given)
    assert not box.isReadOnly() and box.read_only_reason == ""
    box.setReadOnly(True)  # (QPlainTextEdit's way, with a reason set beside it, still works)
    box.read_only_reason = "shown to read"
    assert box.isReadOnly() and box.read_only_reason == "shown to read"
    box.setReadOnly(False)
    assert not box.isReadOnly() and not box.is_dirty()


def test_go_to_puts_the_cursor_on_a_line_of_the_text_and_a_reload_keeps_it_there():
    box = made("|a = 1\nb = '\U0001f600x'\nc\n", first_line=40)
    box.go_to(2, 6)  # (line 2 of the text, from 1, whatever the gutter shows; before character 6, the x)
    assert shown(box) == "a = 1\nb = '\U0001f600|x'\nc\n"
    box.go_to(1, 99)  # (past the end of the line: at its end)
    assert shown(box) == "a = 1|\nb = '\U0001f600x'\nc\n"
    box.go_to(99)
    assert box.textCursor().blockNumber() == box.blockCount() - 1
    box.go_to(2, 6)
    box.load_text("a = 1\nb = '\U0001f600x' + y\nc\n", keep_place=True)
    assert shown(box) == "a = 1\nb = '\U0001f600|x' + y\nc\n"
    type_text(box, "y")
    box.revert()  # (the column the cursor had, in the text as it was)
    assert shown(box) == "a = 1\nb = '\U0001f600x|' + y\nc\n"


def test_colours_come_once_a_box_is_shown_not_when_it_is_made():
    pytest.importorskip("pygments")
    box = editor.CodeEdit("python", read_only=True)
    box.setPlainText("def f():\n    return 1\n")
    assert box._highlighter is None  # (Pygments is not needed for a box nobody has seen)
    window = in_window(box)
    formats = box.document().firstBlock().layout().formats()
    assert {"keyword", "function"} <= {r.format.stringProperty(editor._ROLE_PROP) for r in formats}
    window.close()


def test_a_snippet_puts_the_cursor_in_its_quotes_and_its_closer_is_typed_over():
    def snippets(text, pos, explicit):
        if text[:pos].endswith("= "):
            return pos, [Item('""', "snippet", back=1), Item("[]", "snippet", back=1)]
        return None

    box = made("name = |", "toml", source=snippets, accept_on_enter=False)
    window = in_window(box)
    key(box, Qt.Key.Key_Space, CTRL, " ")
    key(box, Qt.Key.Key_Tab, text="\t")
    assert shown(box) == 'name = "|"'
    type_text(box, 'lab"')  # (the closer it put in: typed over)
    assert shown(box) == 'name = "lab"|'
    box.load_text("names = ")
    box.moveCursor(QtGui.QTextCursor.MoveOperation.End)
    key(box, Qt.Key.Key_Space, CTRL, " ")
    key(box, Qt.Key.Key_Down)
    key(box, Qt.Key.Key_Tab, text="\t")
    type_text(box, '"a"]')
    assert shown(box) == 'names = ["a"]|'
    window.close()
    line = editor.CodeLine(snippets)  # (a one-line field: the same)
    window = in_window(line)
    line.setText("name = ")
    key(line, Qt.Key.Key_Tab, text="\t")
    key(line, Qt.Key.Key_Tab, text="\t")
    assert line.text() == 'name = ""' and line.cursorPosition() == len('name = "')
    window.close()


def test_enter_after_a_word_typed_whole_starts_a_line():
    words = [Item("None", "keyword"), Item("NotImplementedError", "builtin")]

    def source(text, pos, explicit):
        m = re.search(r"\b(N\w*)$", text[:pos])
        return (m.start(1), [i for i in words if i.text.startswith(m.group(1)) or m.group(1) == "None"]) \
            if m else None

    box = made("|", source=source)
    window = in_window(box)
    type_text(box, "x = None")
    assert popup_open(box) and popup_of(box).items[0].text == "None"  # (and a near one)
    key(box, Qt.Key.Key_Return, text="\r")
    assert shown(box) == "x = None\n|" and not popup_open(box)        # (not taken for nothing)
    type_text(box, "y = No")
    key(box, Qt.Key.Key_Return, text="\r")
    assert shown(box) == "x = None\ny = None|"                          # (a word typed in part: taken)
    window.close()


@pytest.mark.parametrize("typed, want", [
    ("if x:\ny = 1\nelse:\nz = 2", "if x:\n    y = 1\nelse:\n    z = 2"),
    ("try:\nf()\nexcept E:\npass\nfinally:\ng()", "try:\n    f()\nexcept E:\n    pass\nfinally:\n    g()"),
    ("def f():\nif a:\nb()\nelif c:\nd()", "def f():\n    if a:\n        b()\n    elif c:\n        d()"),
    ("for i in r:\nif a:\nb()\nelse:", "for i in r:\n    if a:\n        b()\n    else:"),  # (the nearest one)
    ("try:\nwith o:\nf()\nexcept(E):", "try:\n    with o:\n        f()\nexcept(E):"),  # (past a with)
    ("def f():\nx = 1\nelse:", "def f():\n    x = 1\n    else:"),            # (none to go on: as typed)
    ("if x:\ny = 1\nelsewhere:", "if x:\n    y = 1\n    elsewhere:"),          # (not a clause)
    ("if x:\ny = 1\nz = {else:", "if x:\n    y = 1\n    z = {else:}"),         # (nor in a bracket)
])
def test_a_clause_s_colon_puts_it_back_at_its_statement_s_indent(typed, want):
    box = made("|")
    window = in_window(box)
    type_text(box, typed)
    assert box.toPlainText() == want
    window.close()


def test_vs_code_s_keys_for_whole_lines():
    box = made("a = 1\nif x:\n    b|b = 2\nc = 3")
    window = in_window(box)
    alt, shift_alt, ctrl_shift = Qt.KeyboardModifier.AltModifier, SHIFT | Qt.KeyboardModifier.AltModifier, CTRL | SHIFT
    key(box, Qt.Key.Key_Down, alt)                                            # Alt+Down: moved, the cursor in it
    assert shown(box) == "a = 1\nif x:\nc = 3\n    b|b = 2"
    key(box, Qt.Key.Key_Up, alt)
    key(box, Qt.Key.Key_Up, alt)
    assert shown(box) == "a = 1\n    b|b = 2\nif x:\nc = 3"
    box.undo()                                                                # (each move one step to undo)
    assert box.toPlainText() == "a = 1\nif x:\n    bb = 2\nc = 3"
    box.undo()
    assert box.toPlainText() == "a = 1\nif x:\nc = 3\n    bb = 2"
    box.undo()
    assert box.toPlainText() == "a = 1\nif x:\n    bb = 2\nc = 3"
    cursor = box.textCursor()
    cursor.setPosition(box.toPlainText().index("bb") + 1)
    box.setTextCursor(cursor)
    key(box, Qt.Key.Key_Down, shift_alt)                                      # Shift+Alt+Down: a copy below
    assert shown(box) == "a = 1\nif x:\n    bb = 2\n    b|b = 2\nc = 3"
    key(box, Qt.Key.Key_Up, shift_alt)                                        # Shift+Alt+Up: one above, the
    assert shown(box) == "a = 1\nif x:\n    bb = 2\n    b|b = 2\n    bb = 2\nc = 3"  # cursor in the upper
    key(box, Qt.Key.Key_K, ctrl_shift)                                        # Ctrl+Shift+K: gone
    assert shown(box) == "a = 1\nif x:\n    bb = 2\n    b|b = 2\nc = 3"       # (the cursor in the line come up)
    key(box, Qt.Key.Key_K, ctrl_shift)
    assert box.toPlainText() == "a = 1\nif x:\n    bb = 2\nc = 3" and box.textCursor().blockNumber() == 3
    key(box, Qt.Key.Key_BracketRight, CTRL)                                   # Ctrl+]: indented, wherever it is
    assert box.toPlainText().endswith("\n    c = 3")
    key(box, Qt.Key.Key_BracketLeft, CTRL)
    assert box.toPlainText().endswith("\nc = 3")
    select(box, 0, 1)
    key(box, Qt.Key.Key_Return, CTRL, "\r")                                   # Ctrl+Enter: a line below
    assert shown(box) == "a = 1\n|\nif x:\n    bb = 2\nc = 3"
    box.undo()
    cursor = box.textCursor()
    cursor.setPosition(box.toPlainText().index("bb") + 1)
    box.setTextCursor(cursor)
    key(box, Qt.Key.Key_Return, CTRL | SHIFT, "\r")                           # Ctrl+Shift+Enter: one above
    assert shown(box) == "a = 1\nif x:\n    |\n    bb = 2\nc = 3"
    box.undo()
    cursor.setPosition(0)
    box.setTextCursor(cursor)
    key(box, Qt.Key.Key_L, CTRL)                                              # Ctrl+L: the line, then the next
    assert box.textCursor().selectedText() == "a = 1\u2029"
    key(box, Qt.Key.Key_L, CTRL)
    assert box.textCursor().selectedText() == "a = 1\u2029if x:\u2029"
    window.close()


def test_ctrl_m_and_ctrl_tab_move_the_focus_out_of_a_box_that_indents():
    box, other = made("x = 1|"), QtWidgets.QLineEdit()
    window = in_window(box, other)
    key(box, Qt.Key.Key_Tab, CTRL, "\t")                                      # Ctrl+Tab: out, always
    assert QtWidgets.QApplication.focusWidget() is other and box.toPlainText() == "x = 1"
    box.setFocus()
    spin(0.05, lambda: QtWidgets.QApplication.focusWidget() is box)
    key(box, Qt.Key.Key_M, CTRL)                                              # Ctrl+M: Tab moves the focus
    key(box, Qt.Key.Key_Tab, text="\t")
    assert QtWidgets.QApplication.focusWidget() is other and box.toPlainText() == "x = 1"
    box.setFocus()
    spin(0.05, lambda: QtWidgets.QApplication.focusWidget() is box)
    key(box, Qt.Key.Key_M, CTRL)                                              # again: Tab indents
    key(box, Qt.Key.Key_Tab, text="\t")
    assert QtWidgets.QApplication.focusWidget() is box and box.toPlainText() == "x = 1   "
    window.close()


def test_f3_finds_the_next_match_again_once_the_find_bar_is_closed():
    box = made("|x = 1\ny = x\nz = x")
    window = in_window(box)
    box.show_find()
    QTest.keyClicks(box._find.field, "x")
    QTest.keyClick(box._find.field, Qt.Key.Key_Escape)
    assert not box._find.isVisible() and box.textCursor().selectionStart() == 0
    key(box, Qt.Key.Key_F3)
    assert box._find.isVisible() and box.textCursor().selectionStart() == len("x = 1\ny = ")
    assert QtWidgets.QApplication.focusWidget() is box                        # (the keys stay in the code)
    key(box, Qt.Key.Key_F3, SHIFT)
    assert box.textCursor().selectionStart() == 0
    window.close()


def test_the_popup_closes_when_the_text_under_it_scrolls_and_follows_its_box():
    box = made("|", source=members)
    box.setMinimumSize(400, 300)
    area = QtWidgets.QScrollArea()  # (a page that scrolls, as the recipes' and a form's)
    page = QtWidgets.QWidget()
    inside = QtWidgets.QVBoxLayout(page)
    inside.addWidget(box)
    inside.addSpacing(900)
    area.setWidget(page)
    window = in_window(area)
    box.setFocus()
    spin(0.05, lambda: QtWidgets.QApplication.focusWidget() is box)
    type_text(box, "synth.")
    assert popup_open(box)
    moves = []
    box._completion.popup.place = lambda anchor: moves.append(anchor.left())
    box.move(box.x() + 30, box.y())                                           # its box moves: it follows
    assert popup_open(box) and len(moves) == 1
    del box._completion.popup.place
    area.verticalScrollBar().setValue(120)                                    # the page scrolls: it closes
    assert not popup_open(box)
    type_text(box, "f")
    assert popup_open(box)
    box.horizontalScrollBar().setMaximum(100)
    box.horizontalScrollBar().setValue(50)                                    # the box scrolls sideways: too
    assert not popup_open(box)
    window.close()


def test_the_popup_stays_on_the_screen_the_text_is_on(monkeypatch):
    class Screen:  # (a second screen, right of the first: the text is on it)
        def availableGeometry(self):
            return QtCore.QRect(1000, 0, 1000, 800)

    box = made("|", source=members)
    window = in_window(box)
    type_text(box, "synth.")
    monkeypatch.setattr(QtGui.QGuiApplication, "screenAt", lambda point: Screen() if point.x() >= 1000 else None)
    popup = popup_of(box)
    popup.place(QtCore.QRect(1424, 105, 1, 18))
    assert popup.pos() == QtCore.QPoint(1394, 125)                            # (under the text, not pushed left)
    window.close()


def test_a_read_only_line_completes_nothing_and_a_panel_s_draws_in_its_own_colours():
    def source(text, pos, explicit):
        return 0, [Item("frequency=", "param")]

    line = editor.CodeLine(source)
    window = in_window(line)
    line.setText("fr")
    line.setReadOnly(True)
    key(line, Qt.Key.Key_Space, CTRL, " ")
    assert not line._completion.is_open()
    line._completion.take(Item("frequency=", "param"), 0)
    assert line.text() == "fr"
    line.setReadOnly(False)
    line.set_theme(ui.DARK)                                                   # (a panel on a dark desktop)
    key(line, Qt.Key.Key_Space, CTRL, " ")
    assert line._completion.is_open() and ui.current() is ui.LIGHT
    image = line._completion.popup.grab().toImage()
    assert image.pixelColor(3, 2).name() == QtGui.QColor(ui.DARK.surface).name()
    window.close()


def test_the_popup_is_drawn_in_the_theme_of_a_panel_it_is_in():
    panel = QtWidgets.QWidget()
    panel.theme = ui.DARK  # (as controls._Part has, in a panel in another program on a dark desktop)
    box = made("x = |", source=members)
    line = editor.CodeLine(lambda text, pos, explicit: (0, [Item("frequency=", "param")]))
    inside = QtWidgets.QVBoxLayout(panel)
    inside.addWidget(box)
    inside.addWidget(line)
    for widget in (box, line):
        active(panel, widget)  # (the panel a window of its own)
        key(widget, Qt.Key.Key_Space, CTRL, " ")
        assert popup_open(widget) and ui.current() is ui.LIGHT
        image = popup_of(widget).grab().toImage()
        assert image.pixelColor(3, 2).name() == QtGui.QColor(ui.DARK.surface).name(), widget
        widget._completion.close()
    panel.close()


def test_a_box_that_fits_its_lines_is_as_tall_as_them_from_the_least_to_the_most():
    box = editor.CodeEdit("toml", gutter=False, fit_lines=(3, 8))
    window = in_window(box)
    window.setStyleSheet(ui.stylesheet(ui.LIGHT, 10.0))  # (its margins: the window's stylesheet's)
    spin(0.05)
    least = box.height()
    assert least == box.height_for(3)  # (one line: the least)
    box.setPlainText("\n".join(f"k{n} = {n}" for n in range(5)))
    assert box.height() == box.height_for(5)
    box.setPlainText("\n".join(f"k{n} = {n}" for n in range(20)))
    assert box.height() == box.height_for(8)  # (the most: beyond, it scrolls)
    assert abs(box.height_for(5) - box.height_for(4) - QtGui.QFontMetricsF(box.font()).lineSpacing()) <= 1
    box.setPlainText("wide = '" + "x" * 400 + "'")
    spin(0.05)
    assert box.height() == box.height_for(3) > least  # (and its scroll bar, under the line too wide)
    window.close()


def test_a_detail_too_long_for_its_row_is_shown_whole_under_the_list():
    long = "(start_mhz: float, stop_mhz: float, steps: int, dwell: float = 0.0, settle: float = 0.1) -> int"

    def source(text, pos, explicit):
        return pos, [Item("sweep", "command", long, "Step the frequency.")]

    box = made("|", source=source)
    window = in_window(box)
    key(box, Qt.Key.Key_Space, CTRL, " ")
    popup = popup_of(box)
    assert popup._doc_lines == 2 and popup._elided(popup.items[0], QtGui.QFontMetricsF(popup._fonts()[2]))
    popup.grab()  # (drawn without a failure: the app fixture checks the log)
    window.close()
