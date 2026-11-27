"""The code boxes where the window's forms take code or TOML, run without a display: the "more keys"
of a server's device and the file it writes (forms.ServerDialog), and the arguments line of the
Commands tab (controls.Commands).  The boxes themselves are tested in tests/test_editor.py, what
they offer in tests/test_complete.py."""
import importlib
import time
import tomllib

import pytest

pytest.importorskip("insthub.qt", exc_type=ImportError)  # needs a Qt binding

import insthub
from insthub import config, controls, editor, forms, manager, qt, service, sim
from insthub import widgets as ui

QtCore, QtGui, QtWidgets = qt.QtCore, qt.QtGui, qt.QtWidgets
Qt = QtCore.Qt
QTest = importlib.import_module(qt.BINDING + ".QtTest").QTest
CTRL = Qt.KeyboardModifier.ControlModifier


def spin(seconds, until=lambda: False):
    app = qt.application()
    end = time.monotonic() + seconds
    while time.monotonic() < end and not until():
        app.processEvents()
        time.sleep(0.01)
    return until()


@pytest.fixture(autouse=True)
def quiet_and_light(monkeypatch, tmp_path):
    """The light theme, Qt settings in a temporary folder, no services of this computer, and Qt's
    offscreen notes ("does not support raise()") kept out of the output."""
    qt.application()
    monkeypatch.setattr(service, "units", list)
    settings = QtCore.QSettings
    settings.setPath(settings.Format.NativeFormat, settings.Scope.UserScope, str(tmp_path / "settings"))

    def note(mode, context, message):
        if "This plugin does not support" not in message:
            print(message)

    before = QtCore.qInstallMessageHandler(note)
    ui.use(ui.LIGHT)
    yield
    QtCore.qInstallMessageHandler(before)
    ui.use(ui.LIGHT)
    settings.setPath(settings.Format.NativeFormat, settings.Scope.UserScope,
                     QtCore.QStandardPaths.writableLocation(QtCore.QStandardPaths.StandardLocation.ConfigLocation))


@pytest.fixture
def window():
    w = manager.Manager(refresh_ms=150)
    yield w
    for box in [*w.unsaved(), *w.findChildren(editor.CodeEdit)]:  # (left by a test that failed midway, in a
        box.revert()                                               # form too: no question to wait for)
    w.close()
    spin(0.1)


def active(top, focus):
    """A window shown and active, the focus in `focus` (keys and shortcuts need both)."""
    top.show()
    top.activateWindow()
    QTest.qWaitForWindowActive(top)
    focus.setFocus()
    assert spin(1, lambda: QtWidgets.QApplication.focusWidget() is focus)


def shown_tab(widget):
    """The tab that holds `widget` chosen, in each tab widget around it."""
    child, parent = widget, widget.parentWidget()
    while parent is not None:
        if isinstance(parent, QtWidgets.QTabWidget) and parent.indexOf(child) >= 0:
            parent.setCurrentWidget(child)
        child, parent = parent, parent.parentWidget()


def popup(box) -> list:
    """The items the completions of a box show ([] when they are closed)."""
    return list(box._completion.popup.items) if box._completion.is_open() else []


def texts(box) -> list[str]:
    return [item.text for item in popup(box)]


def cursor_at_end(box):
    cursor = box.textCursor()
    cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
    box.setTextCursor(cursor)


def _type(edit, text):
    edit.setText(text)
    edit.textEdited.emit(text)


def table(dialog, name="scope") -> dict:
    return tomllib.loads(dialog.preview.toPlainText())["devices"][name]


# ---------------------------------------------------------------- a device's more keys (ServerDialog.extra)
def test_more_keys_complete_insthub_s_keys_with_their_hint_then_true_or_false(window):
    dialog = forms.ServerDialog(window)                                       # New server: a SimScope
    extra = dialog.extra
    assert isinstance(extra, editor.CodeEdit) and extra.language == "toml"
    assert extra.viewportMargins().left() == 0 and not extra.isReadOnly()      # (no line numbers: a few keys)
    active(dialog, extra)
    QTest.keyClicks(extra, "rec")
    assert texts(extra) == ["reconnect_interval"]
    assert popup(extra)[0].detail == config._RESERVED["reconnect_interval"].kind.what == "a number of seconds"
    QTest.keyClick(extra, Qt.Key.Key_Tab)                                     # Tab takes it, as the file writes it
    assert extra.toPlainText() == "reconnect_interval = " and not popup(extra)
    QTest.keyClicks(extra, "2")
    QTest.keyClick(extra, Qt.Key.Key_Return)
    QTest.keyClicks(extra, "simu")
    assert texts(extra) == ["simulated"] and popup(extra)[0].detail == "true or false"
    QTest.keyClick(extra, Qt.Key.Key_Tab)
    assert extra.toPlainText().endswith("simulated = ") and set(texts(extra)) == {"true", "false"}  # (at once)
    QTest.keyClicks(extra, "t")
    QTest.keyClick(extra, Qt.Key.Key_Tab)
    assert extra.toPlainText() == "reconnect_interval = 2\nsimulated = true"
    assert table(dialog) == {"driver": "insthub.sim:SimScope", "reconnect_interval": 2, "simulated": True}
    dialog.close()


def test_more_keys_offer_an_argument_of_the_driver_until_its_field_holds_a_value(window):
    assert forms.constructor_args("insthub.sim:SimSynth") == []               # (takes none: nothing to offer)
    assert [a for a, _, _ in forms.constructor_args("insthub.sim:SimScope")] == ["points", "latency"]
    dialog = forms.ServerDialog(window)
    extra = dialog.extra
    assert set(dialog._arg_edits) == {"points", "latency"}                    # each in a field, empty
    active(dialog, extra)
    key = QtWidgets.QApplication.sendEvent
    key(extra, QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, Qt.Key.Key_Space, CTRL, " "))
    offered = set(texts(extra))                                               # all it offers on an empty line
    assert {"poll", "meta", "dangerous", "simulated", "points", "latency"} <= offered
    assert not offered & {"driver", "path", "lazy", "description"}             # (those have fields above)
    assert offered <= set(config._RESERVED) | {"points", "latency"}
    QTest.keyClick(extra, Qt.Key.Key_Escape)
    QTest.keyClicks(extra, "poi")
    assert texts(extra) == ["points"] and popup(extra)[0].detail == "default 1000"
    QTest.keyClick(extra, Qt.Key.Key_Tab)
    assert extra.toPlainText() == "points = " and texts(extra) == ["1000"]    # then its default
    QTest.keyClicks(extra, "64")
    QTest.keyClick(extra, Qt.Key.Key_Return)
    assert table(dialog)["points"] == 64 and dialog._arg_edits["points"].isReadOnly()  # given there: as before
    assert extra.toPlainText() == "points = 64\n"
    _type(dialog._arg_edits["latency"], "0.5")                               # given in its field: not offered
    QTest.keyClicks(extra, "lat")
    assert "latency" not in texts(extra)
    extra.setPlainText("points = 64\n")
    cursor_at_end(extra)
    QTest.keyClicks(extra, "kwargs.")
    assert not popup(extra)                                                   # (none of its arguments)
    _type(dialog._arg_edits["latency"], "")                                  # emptied: offered again
    QTest.keyClicks(extra, "lat")
    assert texts(extra) == ["kwargs.latency"]
    QTest.keyClick(extra, Qt.Key.Key_Tab)
    assert extra.toPlainText() == "points = 64\nkwargs.latency = " and texts(extra) == ["0.0"]
    dialog.driver.setCurrentText("insthub.sim:SimSynth")                      # another driver: its arguments
    assert dialog._arg_edits == {}
    extra.setPlainText("")
    key(extra, QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, Qt.Key.Key_Space, CTRL, " "))
    assert texts(extra) and set(texts(extra)) <= set(config._RESERVED)
    dialog.close()


def test_enter_starts_a_line_and_tab_with_nothing_to_complete_goes_on(window):
    dialog = forms.ServerDialog(window)
    extra = dialog.extra
    active(dialog, extra)
    QTest.keyClicks(extra, "points = 100")
    assert texts(extra) == ["1000"]                                           # the default, which 100 begins
    QTest.keyClick(extra, Qt.Key.Key_Return)                                  # ... is not what Enter takes
    assert extra.toPlainText() == "points = 100\n" and not popup(extra)
    assert table(dialog)["points"] == 100
    QTest.keyClick(extra, Qt.Key.Key_Tab)                                     # no popup: the next field
    assert QtWidgets.QApplication.focusWidget() is not extra
    assert extra.toPlainText() == "points = 100\n"                            # and never a tab in the text
    dialog.close()


def test_esc_closes_the_completions_and_not_the_dialog(window):
    dialog = forms.ServerDialog(window)
    extra = dialog.extra
    active(dialog, extra)
    QTest.keyClicks(extra, "dang")
    assert texts(extra) == ["dangerous"]
    QTest.keyClick(extra, Qt.Key.Key_Escape)
    assert not popup(extra) and dialog.isVisible() and extra.toPlainText() == "dang"
    extra.setPlainText("simulated = ")
    cursor_at_end(extra)
    QTest.keyClicks(extra, "true")                                            # (typed in full: they close)
    assert not popup(extra)
    QTest.keyClick(extra, Qt.Key.Key_Escape)                                  # an Esc meant for them: no Cancel
    spin(0.1)
    assert dialog.isVisible() and extra.toPlainText() == "simulated = true"
    dialog.dev_name.setFocus()
    QTest.keyClick(dialog.dev_name, Qt.Key.Key_Escape)                        # in another field: Cancel, as before
    assert spin(1, lambda: not dialog.isVisible()) and dialog.result() == QtWidgets.QDialog.DialogCode.Rejected


def test_more_keys_offer_the_names_its_server_describes(window, tmp_path):
    path = tmp_path / "t.toml"
    path.write_text('[server]\nname = "t"\n\n[devices.scope]\ndriver = "insthub.sim:SimScope"\n')
    with insthub.Server("t", [sim.SimScope()]):
        assert spin(5, lambda: (s := window.servers.get("local:t")) is not None and s.device("scope") is not None)
        dialog = forms.ServerDialog(window, path, server=window.servers["local:t"])
        extra = dialog.extra
        active(dialog, extra)
        extra.setPlainText('dangerous = [""]')
        cursor = extra.textCursor()
        cursor.setPosition(len('dangerous = ["'))
        extra.setTextCursor(cursor)
        QTest.keyClicks(extra, "set_t")
        assert texts(extra) == ["set_timebase"]
        QTest.keyClick(extra, Qt.Key.Key_Tab)
        assert extra.toPlainText() == 'dangerous = ["set_timebase"]'
        assert table(dialog)["dangerous"] == ["set_timebase"]
        dialog.close()


def test_more_keys_mark_what_is_wrong_and_grow_with_their_lines(window):
    dialog = forms.ServerDialog(window)
    extra = dialog.extra
    active(dialog, extra)
    extra.setPlainText("reconnect_interval = 2\nsimulated = 3")
    extra.check_now()
    [problem] = extra._problems
    assert problem.line == 2 and "true or false" in problem.message           # config's own word on it
    extra.setPlainText("simulated = ")
    extra.check_now()
    [problem] = extra._problems                                               # not TOML: where tomllib says
    assert problem.line == 1 and "more keys" in dialog.problem.text() and not dialog.create.isEnabled()
    heights, scrolls = {}, {}
    for lines in (1, 2, 3, 4, 8, 9, 12):
        extra.setPlainText("\n".join(f"k{i} = {i}" for i in range(lines)))
        spin(0.05)
        heights[lines], scrolls[lines] = extra.height(), extra.verticalScrollBar().maximum()
    line = extra.document().firstBlock().layout().lineAt(0).height()
    assert heights[1] == heights[3] and heights[8] == heights[9] == heights[12]   # from 3 lines to 8
    assert abs(heights[4] - heights[3] - line) <= 1 and abs(heights[8] - heights[3] - 5 * line) <= 1
    assert all(scrolls[n] == 0 for n in (1, 2, 3, 4, 8)) and scrolls[9] == 1      # each in sight, then it scrolls
    extra.setPlainText("long = " + "1" * 400 + "\nb = 2\nc = 3")              # a scroll bar below: all 3 still seen
    spin(0.05)
    assert extra.horizontalScrollBar().isVisible() and extra.verticalScrollBar().maximum() == 0
    dialog.close()


# ---------------------------------------------------------------- the file it writes (ServerDialog.preview)
def test_the_preview_is_toml_in_colour_and_its_changes_follow_the_theme(window, tmp_path):
    path = tmp_path / "lab.toml"
    path.write_text('# the lab\n[devices.box]\ndriver = "insthub.sim:SimScope"\npoints = 100\n')
    dialog = forms.ServerDialog(window, path)
    preview = dialog.preview
    assert preview.isReadOnly() and preview.viewportMargins().left() > 0      # line numbers
    roles = {r.format.stringProperty(editor._ROLE_PROP) for r in preview.document().findBlockByNumber(1)
             .layout().formats()}
    assert "table" in roles                                                   # [devices.box] in colour
    window.settings.setValue("theme", "light")
    window.apply_theme()
    editor.retheme_all(window)
    assert not dialog.create.isEnabled() and not dialog.current().dirty     # recolouring is not an edit
    _type(dialog._arg_edits["points"], "64")

    def tint():
        marks = preview.extraSelections()                                    # (only the lines saving writes)
        return [m.cursor.block().text() for m in marks], {m.format.background().color().name(
            QtGui.QColor.NameFormat.HexArgb) for m in marks}

    lines, light = tint()
    assert lines == ["points = 64"] and light == {ui.color(ui.LIGHT.accent, 0.18).name(QtGui.QColor.NameFormat.HexArgb)}
    window.settings.setValue("theme", "dark")
    window.apply_theme()
    editor.retheme_all(window)                                                # (as apply_theme does it)
    lines, dark = tint()
    assert lines == ["points = 64"] and dark == {ui.color(ui.DARK.accent, 0.18).name(QtGui.QColor.NameFormat.HexArgb)}
    assert dark != light
    assert dialog.create.isEnabled() and table(dialog, "box")["points"] == 64
    dialog.close()


def test_a_new_server_s_preview_marks_nothing(window):
    dialog = forms.ServerDialog(window)
    assert dialog.preview.extraSelections() == [] and "[devices.scope]" in dialog.preview.toPlainText()
    dialog.close()


# ---------------------------------------------------------------- a command's arguments (Commands.args)
class Bench(insthub.Device):
    """A device whose command says what its parameters take."""

    @insthub.command(params={"mode": {"choices": ["CW", "pulsed"]}, "channel": {"min": 1, "max": 4}})
    def setup(self, channel: int = 1, mode: str = "CW", on: bool = False) -> str:
        return f"{channel} {mode} {on}"

    @insthub.command
    def level(self, volts: float) -> float:
        return volts


@pytest.fixture
def bench():
    with insthub.Server("b", [Bench("bench")], tcp=0) as server:
        yield insthub.connect(server.addresses[-1])


def test_the_arguments_line_completes_a_parameter_then_its_choice(bench):
    commands = controls.Commands(bench.bench)
    holder = QtWidgets.QWidget()
    QtWidgets.QVBoxLayout(holder).addWidget(commands)
    commands.choose("setup")
    args = commands.args
    assert isinstance(args, QtWidgets.QLineEdit) and isinstance(args, editor.CodeLine)
    assert args.theme is commands.theme is not None  # (a panel's: its completions in the desktop's colours too)
    assert controls.Commands().args.theme is None    # (the window's: ui.current())
    active(holder, args)
    QTest.keyClicks(args, "mo")
    assert texts(args) == ["mode="]
    QTest.keyClick(args, Qt.Key.Key_Tab)                                      # the name, then its choices
    assert args.text() == "mode=" and texts(args) == ["CW", "pulsed"]
    QTest.keyClick(args, Qt.Key.Key_Down)
    QTest.keyClick(args, Qt.Key.Key_Tab)
    assert args.text() == "mode=pulsed" and not popup(args)
    QTest.keyClicks(args, " o")
    QTest.keyClick(args, Qt.Key.Key_Tab)                                      # one candidate: Tab takes it
    assert args.text() == "mode=pulsed on=" and set(texts(args)) == {"true", "false"}
    QTest.keyClicks(args, "t")
    QTest.keyClick(args, Qt.Key.Key_Tab)
    assert args.text() == "mode=pulsed on=true"
    commands.load(bench.bench.bus.describe(refresh=False))                    # (as the window's every scan)
    QTest.keyClicks(args, " ch")
    assert texts(args) == ["channel="]
    commands.load(bench.bench.bus.describe(refresh=False))                    # the same: what is shown stays
    assert texts(args) == ["channel="] and popup(args)[0].detail.startswith("int, default 1")
    QTest.keyClick(args, Qt.Key.Key_Tab)
    QTest.keyClicks(args, "3")
    assert args.text() == "mode=pulsed on=true channel=3" and not popup(args)
    QTest.keyClicks(args, " x")
    assert not popup(args)                                                    # (no parameter starts so)
    QTest.keyClick(args, Qt.Key.Key_Backspace)
    QTest.keyClick(args, Qt.Key.Key_Backspace)
    QTest.keyClick(args, Qt.Key.Key_Return)                                   # Enter runs it, as before
    assert spin(3, lambda: commands.result.toPlainText() == "3 pulsed True")
    args.setText("mode=pulsed on=true ")
    QTest.keyClick(args, Qt.Key.Key_Tab)                                      # all but those given: the one left
    assert args.text() == "mode=pulsed on=true channel=" and not popup(args)
    commands.choose("level")                                                  # another command: its parameters
    args.setText("")
    QTest.keyClick(args, Qt.Key.Key_Tab)
    assert args.text() == "volts=" and not popup(args)
    args.setText("volts=2")
    QTest.keyClick(args, Qt.Key.Key_Tab)                                      # nothing to complete: Tab goes on
    assert QtWidgets.QApplication.focusWidget() is commands.run_button and args.text() == "volts=2"
    commands.load(None, where="another")                                      # another device, not described:
    assert commands.current() is None and args.text() == ""                   # no command, nothing offered
    args.setFocus()
    QTest.keyClicks(args, "vo")
    assert not popup(args)
    holder.close()


def test_a_result_is_shown_in_a_fixed_pitch_font(bench):
    commands = controls.Commands(bench.bench)
    fixed = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
    commands.show()
    assert commands.result.font().family() == fixed.family()
    assert QtGui.QFontInfo(commands.result.font()).fixedPitch()
    commands.close()


def test_esc_on_the_completions_of_a_command_does_not_leave_its_page(window):
    with insthub.Server("t", [Bench("bench")]):
        assert spin(5, lambda: (s := window.servers.get("local:t")) is not None and s.device("bench") is not None)
        window.open_device("local:t", "bench")
        commands = window.device_page.commands
        assert spin(3, lambda: "setup" in commands.shown)
        commands.choose("setup")
        shown_tab(commands)
        active(window, commands.args)
        QTest.keyClicks(commands.args, "mo")
        assert texts(commands.args) == ["mode="]
        spin(0.4)                                                             # (the window renders meanwhile)
        assert texts(commands.args) == ["mode="]
        QTest.keyClick(commands.args, Qt.Key.Key_Escape)
        assert not popup(commands.args) and window.pages.currentWidget() is window.device_page
        assert window._detail[0] == "device"
        QTest.keyClick(commands.args, Qt.Key.Key_Escape)                      # nothing open: Esc goes back
        assert spin(1, lambda: window.pages.currentWidget() is not window.device_page)
