"""What the tests of the window and its widgets share: Qt's events run for a while, keys sent to a
widget, a window made active, and what a code box shows.  It imports Qt, so a test module imports
it only after pytest.importorskip("insthub.qt", exc_type=ImportError), or in a test that has.  The
fixtures they share (the window, Qt settings in a temporary folder) are in conftest.py."""
import importlib
import time

from insthub import qt

QtCore, QtGui, QtWidgets = qt.QtCore, qt.QtGui, qt.QtWidgets
Qt = QtCore.Qt
QTest = importlib.import_module(qt.BINDING + ".QtTest").QTest


def spin(seconds, until=lambda: False):
    """Qt's events run for `seconds`, or until `until()` is true; whether it is."""
    app = qt.application()
    end = time.monotonic() + seconds
    while time.monotonic() < end and not until():
        app.processEvents()
        time.sleep(0.01)
    return until()


def key(widget, k, mods=Qt.KeyboardModifier.NoModifier, text=""):
    """A key pressed (and let go) in a widget, as typing does."""
    for kind in (QtCore.QEvent.Type.KeyPress, QtCore.QEvent.Type.KeyRelease):
        QtWidgets.QApplication.sendEvent(widget, QtGui.QKeyEvent(kind, k, mods, text))


def type_text(widget, text):
    """`text` typed in a widget, a key for each character ("\\n": Enter)."""
    for ch in text:
        if ch == "\n":
            key(widget, Qt.Key.Key_Return, text="\r")
        else:
            key(widget, ord(ch.upper()) if ch.isalpha() else ord(ch), text=ch)


def active(top, focus=None):
    """A window shown and active, and the focus in `focus` if one is given (keys and shortcuts need
    both)."""
    top.show()
    top.activateWindow()
    QTest.qWaitForWindowActive(top)
    if focus is not None:
        focus.setFocus()
        assert spin(1, lambda: QtWidgets.QApplication.focusWidget() is focus)


def at_end(box, text=""):
    """The cursor of a code box at its end, and `text` added there as an edit."""
    cursor = box.textCursor()
    cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
    if text:
        cursor.insertText(text)
    box.setTextCursor(cursor)


def popup(box) -> list:
    """The items the completions popup of a code box shows ([] when it is closed)."""
    return list(box._completion.popup.items) if box._completion.is_open() else []


def offered(box) -> list[str]:
    """The texts of the items the completions popup of a code box shows ([] when it is closed)."""
    return [item.text for item in popup(box)]
