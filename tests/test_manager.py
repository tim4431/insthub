"""The manager window (`insthub gui`) and its launcher, run without a display."""
import contextlib
import dataclasses
import json
import logging
import math
import os
import plistlib
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import types
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("insthub.qt", exc_type=ImportError)  # needs a Qt binding

from qt_helpers import QTest, active, at_end, key, offered, spin, type_text

import insthub  # noqa: E402
from insthub import (  # noqa: E402
    cli,
    config,
    cookbook,
    editor,
    extensions,
    file_window,
    forms,
    inventory,
    launcher,
    manager,
    pages,
    qt,
    recipes,
    registry,
    service,
    sim,
    systray,
)
from insthub import widgets as ui  # noqa: E402

# Each test: Qt settings (theme, tray choices) in a temporary folder, and not the services installed on this
# computer (a test that needs some gives its own).  The `window` fixture is conftest.py's.
pytestmark = pytest.mark.usefixtures("qt_settings", "no_real_services")


@pytest.fixture
def tray_window(monkeypatch, tmp_path):
    """The window with its tray icon, so that closing it only hides it, ended (_shutdown) after the
    test; what starts it at login in a folder of the test's own (on Windows, a registry of its own).
    What the tray would tell is kept in `window.told` instead, a (title, text) each."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for home in ("HOME", "USERPROFILE"):                                     # (macOS's LaunchAgents)
        monkeypatch.setenv(home, str(tmp_path / "home"))
    if sys.platform == "win32":
        _windows(monkeypatch)
    qt.application()
    window = manager.Manager(refresh_ms=150, tray=True)
    window.told = []
    monkeypatch.setattr(window.tray, "showMessage", lambda title, text, *a: window.told.append((title, text)))
    yield window
    window._shutdown()
    spin(0.1)


def word(w, *key) -> str:
    """The status word of a server (its card) or a device (its tile)."""
    s = w.servers.get(key[1])
    if s is None:
        return ""
    if key[0] == "server":
        return pages.server_view(s).word
    return pages.device_view(s, key[2]).word if key[2] in s.device_names() else ""


def test_tiles_and_the_pages_of_a_device_and_a_server(window):
    with insthub.Server("t", [sim.SimScope(), sim.Loopback()], tcp=0) as server:
        assert spin(5, lambda: word(window, "device", "local:t", "scope") == "connected")
        assert word(window, "server", "local:t") == "running"
        assert spin(3, lambda: ("local:t", "scope") in window.devices_page.tiles)
        tile = window.devices_page.tiles["local:t", "scope"]
        assert spin(3, lambda: tile.view.word == "connected")
        assert tile.view.subtitle == "SimScope · t" and tile.view.icon == "scope"
        assert tile.view.figures == (("Timebase", "0.001"), ("Signal hz", "1000"), ("Live", "on"))  # its state
        assert window.devices_page.sections["local:t"].pill.text() == "running"
        assert window.sidebar.nav["devices"].count() == "2" and window.sidebar.nav["servers"].count() == "1"

        tile.clicked.emit()                                                  # what a click does
        page = window.device_page
        assert window.pages.currentWidget() is page and window._detail == ("device", "local:t", "scope")
        assert page.header.title.text() == "scope" and page.header.pill.text() == "connected"
        assert "SimScope" in page.header.subtitle.text() and "Connected since" in page.instrument.text()
        assert spin(3, lambda: "Unix socket" in page.via.text())            # (in-process for a moment at start)
        assert spin(3, lambda: page.streams.rowCount() == 2)                 # ch1, ch2 ("state" has its own tab)
        assert page.streams.item(0, 0).text() == "ch1"
        assert page.tasks.item(0, 0).text() == "_acquire" and page.task_switch("_acquire").isChecked()
        assert page.state.rowCount() == 3                                    # timebase, signal_hz, live
        assert page.tabs.tabText(4) == "Commands (6)" and page.tabs.currentIndex() == 1  # it has no properties
        assert not page.connect_now.isEnabled() and page.release.isEnabled()
        window.go_back()
        assert window.pages.currentWidget() is window.devices_page and window._detail is None

        window.open_server("local:t")
        spage = window.server_page
        assert spin(3, lambda: "ipc://" in spage.reach.text() and "tcp://" in spage.reach.text())
        assert "started by hand" in spage.service.text()
        assert spage.stop.isHidden()                                         # never offers to stop itself
        assert spage.latency.text().endswith("ms")
        assert set(spage.tiles) == {"scope", "loopback"} and not spage.no_clients.isHidden()
        spage.tiles["loopback"].clicked.emit()                               # a device of it, and back to it
        assert window._detail == ("device", "local:t", "loopback") and page.header.back.text() == "t"
        window.go_back()
        assert window._detail == ("server", "local:t")
        server.stop()
        assert spin(5, lambda: "local:t" not in window.servers)              # gone, and its page with it
        assert window.pages.currentWidget() is window.servers_page


def test_release_reopen_and_periodic_tasks(window):
    with insthub.Server("t", [sim.SimScope(), sim.Loopback()]) as server:
        assert spin(5, lambda: word(window, "device", "local:t", "loopback") == "connected")
        window.open_device("local:t", "loopback")
        window.device_page.release.click()
        assert spin(5, lambda: word(window, "device", "local:t", "loopback") == "released")
        assert server.devices["loopback"].connected is False
        assert "Released" in window.device_page.instrument.text() and window.device_page.connect_now.isEnabled()
        window.device_page.connect_now.click()
        assert spin(5, lambda: word(window, "device", "local:t", "loopback") == "connected")

        window.open_device("local:t", "scope")
        assert spin(3, lambda: window.device_page.tasks.rowCount() == 1)
        window.device_page.task_switch("_acquire").click()
        assert spin(5, lambda: not server.devices["scope"].tasks["_acquire"].enabled)
        assert spin(3, lambda: not window.device_page.task_switch("_acquire").isChecked())
        window.device_page.task_switch("_acquire").click()
        assert spin(5, lambda: server.devices["scope"].tasks["_acquire"].enabled)


class Lamp(insthub.Device):
    """A lamp with a brightness."""

    def open(self):
        self._on, self._level = False, 0.5

    @insthub.prop
    def on(self) -> bool:
        """Whether it is lit."""
        return self._on

    @on.setter
    def on(self, value):
        self._on = bool(value)

    @insthub.prop
    def level(self) -> float:
        """Brightness, 0 to 1."""
        return self._level

    @level.setter
    def level(self, value):
        if not 0 <= value <= 1:
            raise ValueError(f"level {value} outside 0-1")
        self._level = float(value)

    @insthub.prop
    def model(self) -> str:
        return "L-1"


def test_properties_are_read_and_set_in_place(window):
    with insthub.Server("t", [Lamp("lamp")]) as server:
        assert spin(5, lambda: word(window, "device", "local:t", "lamp") == "connected")
        window.open_device("local:t", "lamp")
        props = window.device_page.props
        assert window.device_page.tabs.currentIndex() == 0 and set(props.rows) == {"level", "model", "on"}
        level, model, on = props.rows["level"], props.rows["model"], props.rows["on"]
        assert spin(3, lambda: level.edit.text() == "0.5" and model.edit.text() == "L-1" and on.loaded)
        assert model.edit.isReadOnly() and model.set_button.isHidden()
        assert not on.switch.isHidden() and on.edit.isHidden() and not on.switch.isChecked()   # a bool: a switch

        level.edit.setText("0.8")
        level.apply()
        assert spin(3, lambda: server.devices["lamp"]._level == 0.8)
        assert spin(3, lambda: window.toast.text() == "lamp.level = 0.8")
        level.edit.setText("7")
        level.edit.returnPressed.emit()
        assert spin(3, lambda: "outside 0-1" in level.message.text())         # said where it was typed
        assert spin(3, lambda: level.edit.text() == "0.8") and "outside" in level.message.text()
        on.switch.click()
        assert spin(3, lambda: server.devices["lamp"]._on is True)


class Rig(insthub.Device):
    """A rig whose settings say what they take."""

    simulated = True
    extension, extension_version = "rig-ext", "0.4"

    def open(self):
        self.values, self.fired = {"mode": "CW", "level": 2.5, "gain": "auto"}, 0

    def _get(name):
        return lambda self: self.values[name]

    def _set(name):
        return lambda self, value: self.values.__setitem__(name, value)

    mode = insthub.prop(_get("mode"), _set("mode"), choices=["CW", "pulsed"])
    level = insthub.prop(_get("level"), _set("level"), unit="V", min=0, max=10, step=0.5, dangerous=True)
    gain = insthub.prop(_get("gain"), _set("gain"), unit="dB", min=0, max=40)  # it says "auto" for now

    @insthub.command(dangerous=True, params={"ms": {"unit": "ms", "min": 0}})
    def fire(self, ms=10):
        self.fired += 1
        return ms


def test_controls_follow_what_a_device_says_and_dangerous_asks_first(window, monkeypatch):
    with insthub.Server("t", [Rig("rig")]) as server:
        rig = server.devices["rig"]
        assert spin(5, lambda: word(window, "device", "local:t", "rig") == "connected")
        assert spin(3, lambda: ("local:t", "rig") in window.devices_page.tiles)
        tile = window.devices_page.tiles["local:t", "rig"]
        assert tile.view.badge == "SIM" and "not a measurement" in tile.view.tip
        window.open_device("local:t", "rig")
        page = window.device_page
        assert not page.header.badge.isHidden() and page.extension.text() == "rig-ext 0.4"
        assert spin(3, lambda: "extension rig-ext is not installed on this computer: insthub ext add FOLDER"
                    in page.extension.text())                                # its extension: not here
        rows = page.props.rows
        assert spin(3, lambda: all(row.loaded for row in rows.values()))
        mode, level, gain = rows["mode"], rows["level"], rows["gain"]
        assert mode.editor is mode.choice and mode.choice.currentText() == "CW"
        assert level.editor is level.number and level.number.text() == "2.5 V" and level.number.maximum() == 10
        assert gain.editor is gain.edit and gain.edit.text() == "auto"     # what a spin box cannot show
        mode.choice.activated.emit(1)                                        # a choice is sent at once
        assert spin(3, lambda: rig.values["mode"] == "pulsed")

        answers = []
        monkeypatch.setattr(window, "confirm", lambda *a: answers.append(a[0]) or a[0].startswith("Set"))
        level.number.setValue(4)
        level.apply()
        assert answers == ["Set rig.level?"] and spin(3, lambda: level.value == 4.0)   # set, and read again
        monkeypatch.setattr(window, "confirm", lambda *a: answers.append(a[0]) and False)
        level.number.setValue(6)
        level.number.submitted.emit()                                        # Enter
        assert answers[-1] == "Set rig.level?" and level.number.value() == 4  # declined: shows what it has
        spin(0.2)
        assert rig.values["level"] == 4.0

        commands = page.commands
        commands.choose("fire")
        assert "ms: at least 0 ms" in commands.chosen.text() and "asked before it runs" in commands.chosen.text()
        assert commands.table.item(0, 2).text().startswith("Dangerous")
        commands.run()                                                       # declined
        assert answers[-1] == "Run rig.fire?" and commands.result.toPlainText() == ""
        monkeypatch.setattr(window, "confirm", lambda *a: True)
        commands.args.setText("ms=5")
        commands.run()
        assert spin(3, lambda: commands.result.toPlainText() == "5") and rig.fired == 1


class Shutter:
    """A driver whose output is an accessor pair: get_output() and set_output(on)."""

    def __init__(self):
        self.on = False

    def get_output(self):
        return self.on

    def set_output(self, on):
        self.on = on


def test_writing_a_property_whose_setter_is_dangerous_asks_first(window, monkeypatch):
    shutter = insthub.wrap(Shutter, "shutter", accessors=True, dangerous=["set_output"])  # the command is marked
    with insthub.Server("t", [shutter]):
        assert spin(5, lambda: word(window, "device", "local:t", "shutter") == "connected")
        window.open_device("local:t", "shutter")
        rows = window.device_page.props.rows
        assert spin(3, lambda: "output" in rows and rows["output"].loaded)
        asked = []
        monkeypatch.setattr(window, "confirm", lambda *a: asked.append(a[0]) and False)
        window.device_page.props.write("output", True)  # what a property's editor does
        spin(0.2)
        assert asked == ["Set shutter.output?"] and shutter.target.on is False


def test_number_box_shows_numbers_as_typed():
    qt.application()
    box = ui.NumberBox()
    box.set_meta({"unit": "MHz", "min": 10, "max": 24000})
    box.setValue(1000.25)
    assert box.text() == "1000.25 MHz" and box.fits(24000) and not box.fits(9)
    assert not ui.NumberBox().fits(1e-12) and ui.NumberBox().fits(-0.001)  # too small for its decimals: no


def test_commands_are_run_from_their_tab(window):
    with insthub.Server("t", [sim.Loopback()]):
        assert spin(5, lambda: word(window, "device", "local:t", "loopback") == "connected")
        window.open_device("local:t", "loopback")
        commands = window.device_page.commands
        assert not commands.run_button.isEnabled()
        assert commands.styleSheet() == window.device_page.props.styleSheet() == ""  # the window's look, not their own
        commands.choose("echo")
        assert commands.run_button.isEnabled() and "echo" in commands.chosen.text()
        commands.args.setText('value=[1, "two"]')
        commands.run()
        assert spin(3, lambda: not commands.result.toPlainText().startswith("Running"))
        assert json.loads(commands.result.toPlainText()) == [1, "two"]
        assert commands.took.text().startswith("loopback.echo:")
        commands.choose("fail")
        commands.args.setText("RuntimeError 'no luck'")
        commands.args.returnPressed.emit()
        assert spin(3, lambda: commands.result.toPlainText() == "RuntimeError: no luck")
        commands.args.setText("'unclosed")
        commands.run()
        assert commands.result.toPlainText().startswith("Cannot read the arguments")
        commands.choose("sleep")
        commands.args.setText("0.3")
        commands.run()
        s, page = window.servers["local:t"], window.device_page
        probe, s.probe = s.probe, None                                       # one probe fails while it runs ...
        page.show_device(s, "loopback")
        s.probe = probe
        page.show_device(s, "loopback")
        assert commands.current() == "sleep" and commands.args.text() == "0.3"  # ... it is the same device
        assert spin(3, lambda: commands.took.text().startswith("loopback.sleep:"))  # and its result is shown


LAB_RECIPES = '''\
"""The recipes of the window's tests."""
import time

import insthub


def tune(mhz: float = 1000, dbm: float = 0):
    """Tune the synth.

    It says where it is."""
    synth = insthub.device("synth")
    synth.frequency = mhz
    synth.power = dbm
    print(f"tuned to {mhz} MHz", flush=True)
    return {"mhz": synth.frequency, "dbm": synth.power}


def broken(message="no lock"):
    """Fails, as a recipe can."""
    insthub.device("synth").rf(False)
    raise RuntimeError(message)


def typo():
    """A misspelled property."""
    insthub.device("synth").frequncy = 5


def nap(seconds: float = 60):
    """Sleeps until it is stopped."""
    loopback = insthub.device("loopback")
    print("napping", flush=True)
    try:
        time.sleep(seconds)
    finally:  # a cleanup that takes a while, as ramping an output down does
        print("waking", flush=True)
        time.sleep(0.5)
        print("woken", flush=True)
    return loopback.echo("awake")
'''


def write_recipes(name: str, text: str):
    path = recipes.folder() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_the_recipes_that_use_a_device_are_checked_then_run_in_a_process_of_their_own(window):
    write_recipes("lab.py", LAB_RECIPES)
    write_recipes("camera.py", 'import insthub\n\n\ndef snap():\n    return insthub.device("camera").grab()\n')
    with insthub.Server("t", [sim.SimSynth(), sim.Loopback()]) as server:
        assert spin(5, lambda: word(window, "device", "local:t", "synth") == "connected")
        window.open_device("local:t", "synth")
        page, tab = window.device_page, window.device_page.recipes
        assert spin(5, lambda: [r.name for r in tab._recipes] == ["tune", "broken", "typo"])  # not nap, not snap
        assert page.tabs.tabText(5) == "Recipes (3)" and not tab.is_open() and not tab.run_button.isEnabled()
        tune = tab.tiles["tune"].view                                        # a tile each: what it is and does
        assert (tune.title, tune.subtitle, tune.message, tune.chips) == ("tune", "synth", "Tune the synth.",
                                                                          ("mhz=1000", "dbm=0"))
        assert (tune.icon, tune.status, tune.word, tune.caption) == ("recipe", "idle", "ready", "")
        assert tune.tip.startswith("lab.tune · your recipes · lab.py, line 7\nTune the synth.\nIt says where")
        tab.choose("tune")                                                   # (as a click on its tile does)
        assert tab.is_open() and tab.head.title.text() == "tune" and tab.head.pill.text() == "ready"
        assert tab.run_button.isEnabled() and not tab.stop_button.isEnabled() and tab.open_button.isEnabled()
        assert tab.head.subtitle.text() == "Tune the synth." and tab.title.text() == "It says where it is."
        assert tab.head.back.text() == "Recipes that use synth"
        assert "<b>synth</b>: frequency = ..., power = ..." in tab.about.text()
        assert tab.code.toPlainText().startswith("def tune(mhz: float = 1000")
        assert "lab.py, line 7" in tab.code_caption.text()
        mhz = tab.params.control("mhz")                                      # a control for each parameter
        assert isinstance(mhz, ui.NumberBox) and mhz.value() == 1000 and tab.params.values() == {}
        mhz.setValue(2500)
        assert tab.params.values() == {"mhz": 2500.0}                        # (only what differs from its default)
        tab.run()
        assert spin(20, lambda: "done in" in tab.status.text()), tab.output.toPlainText()
        printed, _, result = tab.output.toPlainText().partition("\n\nResult:")
        assert printed == "tuned to 2500.0 MHz" and json.loads(result) == {"mhz": 2500.0, "dbm": 0.0}  # (a float)
        assert server.devices["synth"]._freq == 2500.0 and "simulated: synth" in tab.status.text()
        assert tab.head.pill.text() == "done" and tab.tiles["tune"].view.word == "done"  # its tile says so too
        took, _, when = tab.tiles["tune"].view.caption.partition(" · ")      # how long it took, and when
        assert took.startswith("in ") and took.endswith(" s") and when == "just now"
        window.recipe_ends[cookbook._key(tab.current())] = ("good", "done", 1.5, time.time() - 125)
        assert cookbook.recipe_state(window, tab.current()) == ("good", "done", "in 1.50 s · 2 min ago")

        tab.choose("broken")                                                 # it fails: why, and where
        assert tab.output.toPlainText() == "" and tab.status.text() == ""   # (what tune printed was tune's)
        tab.run()
        assert spin(20, lambda: "failed after" in tab.status.text()), tab.output.toPlainText()
        said = tab.output.toPlainText()
        assert 'lab.py", line 21, in broken' in said
        assert said.endswith("\n\nrecipe broken failed: RuntimeError: no lock")
        assert tab.status.property("role") == "error" and tab.run_button.isEnabled()
        assert (tab.tiles["broken"].view.status, tab.tiles["broken"].view.word) == ("bad", "failed")
        tab.close_recipe()                                                   # back to the tiles; again, as it was
        assert not tab.is_open() and tab.tiles["tune"].view.word == "done"
        tab.choose("broken")
        assert tab.output.toPlainText() == said and tab.params.control("message").text() == "no lock"

        ran = len(window._runs)
        tab.choose("typo")                                                   # its devices are asked first
        tab.run()
        assert spin(5, lambda: "not run" in tab.status.text())
        assert tab.output.toPlainText() == (
            "Nothing ran. insthub asked its devices first:\n"
            "  line 26: synth has no property 'frequncy'; did you mean 'frequency'?")
        assert tab.tiles["typo"].view.word == "ready"                        # (it did not run)
        spin(0.2)
        assert len(window._runs) == ran and server.devices["synth"]._freq == 2500.0


def test_stop_ends_a_recipe_and_quitting_stops_those_that_run(window):
    write_recipes("lab.py", LAB_RECIPES)
    with insthub.Server("t", [sim.SimSynth(), sim.Loopback()]):
        assert spin(5, lambda: word(window, "device", "local:t", "loopback") == "connected")
        window.open_device("local:t", "loopback")
        tab = window.device_page.recipes
        assert spin(5, lambda: [r.name for r in tab._recipes] == ["nap"])
        tab.choose("nap")
        tab.run()
        assert spin(20, lambda: "napping" in tab.output.toPlainText()), tab.output.toPlainText()
        assert tab.stop_button.isEnabled() and not tab.run_button.isEnabled()
        assert "nap: running" in tab.status.text() and tab.head.pill.text() == "running"
        window.show_page("recipes")                                          # its tile says so on every page
        assert spin(5, lambda: "nap" in window.recipes_page.view.tiles)
        nap = window.recipes_page.view.tiles["nap"].view
        assert (nap.status, nap.word) == ("busy", "running") and nap.caption.endswith(" s")
        window.open_device("local:t", "loopback")
        assert tab.is_open() and tab.current().name == "nap"                 # (as it was left: it runs)
        tab.stop_button.click()
        assert spin(10, lambda: "waking" in tab.output.toPlainText())
        assert not tab.stop_button.isEnabled() and "nap: stopping" in tab.status.text()  # Stop is not offered twice
        tab.stop()                                                           # (nor does it stop twice)
        assert spin(10, lambda: "was stopped after" in tab.status.text()), tab.output.toPlainText()
        assert tab.output.toPlainText() == "napping\nwaking\nwoken\n\nrecipe nap was stopped"  # its finally ran
        assert tab.run_button.isEnabled() and not tab.stop_button.isEnabled()
        assert tab.tiles["nap"].view.word == "stopped"

        tab.run()
        assert spin(20, lambda: "napping" in tab.output.toPlainText())
        job = tab._run
        window.open_device("local:t", "synth")                               # another page: it goes on running
        assert tab._run is job and "nap: running" in tab.status.text() and not job.done()
        assert tab.is_open() and tab.head.title.text() == "nap"             # (and stays in sight)
        window.close()                                                       # (no tray: the window quits)
        assert spin(10, job.done) and job.output().endswith("waking\nwoken\n")


def test_a_recipe_stopped_as_the_window_quits_finishes_its_cleanup(window):
    write_recipes("lab.py", LAB_RECIPES)
    with insthub.Server("t", [sim.Loopback()]):
        assert spin(5, lambda: word(window, "device", "local:t", "loopback") == "connected")
        window.open_device("local:t", "loopback")
        tab = window.device_page.recipes
        assert spin(5, lambda: [r.name for r in tab._recipes] == ["nap"])
        tab.choose("nap")
        tab.run()
        assert spin(20, lambda: "napping" in tab.output.toPlainText()), tab.output.toPlainText()
        job = tab._run
        tab.stop()
        assert spin(10, lambda: "waking" in job.output())
        window.close()                                                       # while it cleans up: left to finish
        assert spin(10, job.done) and job.output() == "napping\nwaking\nwoken\n"


def test_recipes_started_here_are_stopped_when_the_program_ends_from_the_tray(tray_window):
    window = tray_window
    write_recipes("lab.py", LAB_RECIPES)
    app = qt.application()
    guard = qt.QtCore.QTimer()                                               # (were the quit refused: never hang)
    guard.setSingleShot(True)
    guard.timeout.connect(lambda: app.exit(1))
    with insthub.Server("t", [sim.Loopback()]):
        try:
            window.show()
            assert spin(5, lambda: word(window, "device", "local:t", "loopback") == "connected")
            nap = next(r for r in recipes.read_file(recipes.folder() / "lab.py")[0] if r.name == "nap")
            job = window.start_recipe(nap, {})
            assert spin(20, lambda: "napping" in job.output())
            window.close()                                                   # to the tray: it goes on running
            assert not window._closed and not job.done()
            qt.QtCore.QTimer.singleShot(0, app.quit)                         # as Ctrl-C or SIGTERM do (qt.application)
            guard.start(5000)
            assert app.exec() == 0                                           # the event loop ends: so does the run
            assert window._closed and spin(10, job.done) and job.output() == "napping\nwaking\nwoken\n"
        finally:
            guard.stop()


def test_a_recipe_that_uses_what_is_dangerous_asks_first(window, monkeypatch):
    write_recipes("rig.py", 'import insthub\n\n\ndef blast(ms: int = 5):\n    """Fire."""\n'
                            '    return insthub.device("rig").fire(ms)\n')
    with insthub.Server("t", [Rig("rig")]) as server:
        assert spin(5, lambda: word(window, "device", "local:t", "rig") == "connected")
        window.open_device("local:t", "rig")
        tab = window.device_page.recipes
        assert spin(5, lambda: [r.name for r in tab._recipes] == ["blast"])
        tab.choose("blast")
        asked = []
        monkeypatch.setattr(window, "confirm", lambda *a: asked.append(a) and False)
        tab.run()
        assert spin(5, lambda: tab.output.toPlainText() == "Not run.")
        assert asked[0][0] == "Run blast?" and "• rig: its command 'fire'" in asked[0][1]
        assert server.devices["rig"].fired == 0
        monkeypatch.setattr(window, "confirm", lambda *a: True)
        tab.run()
        assert spin(20, lambda: tab.output.toPlainText() == "Result: 5"), tab.output.toPlainText()
        assert server.devices["rig"].fired == 1


def test_a_command_is_saved_as_a_recipe_and_then_listed(window, monkeypatch):
    with insthub.Server("t", [sim.Loopback()]):
        assert spin(5, lambda: word(window, "device", "local:t", "loopback") == "connected")
        window.open_device("local:t", "loopback")
        page, tab = window.device_page, window.device_page.recipes
        assert spin(5, lambda: not tab.empty.isHidden())                    # none yet: how to make one
        assert "No recipe uses loopback yet" in tab.empty.text() and not tab.tiles and tab.detail.isHidden()
        commands = page.commands
        commands.choose("echo")
        commands.args.setText("hello")
        asked = []
        monkeypatch.setattr(qt.QtWidgets.QInputDialog, "getText",
                            lambda *a, **k: asked.append((a, k)) or ("greet", True))
        commands.save_button.click()
        path = recipes.folder() / "loopback.py"
        assert asked[0][1]["text"] == "echo" and str(path) in asked[0][0][2]  # its name, by default; and where
        assert "def greet():\n" in path.read_text()
        assert "    return insthub.device('loopback').echo('hello')\n" in path.read_text()
        assert window.toast.text() == f"Saved the recipe greet in {path}"
        assert spin(5, lambda: [r.name for r in tab._recipes] == ["greet"])
        assert page.tabs.tabText(5) == "Recipes (1)"
        assert tab.empty.isHidden() and list(tab.tiles) == ["greet"]
        tab.choose("greet")
        assert tab.params.isHidden() and tab.params.values() == {}           # (it has no parameters)
        tab.run()
        assert spin(20, lambda: tab.output.toPlainText() == "Result: hello"), tab.output.toPlainText()

        commands.args.setText("again")                                       # the same name: asked first
        replies = []
        monkeypatch.setattr(window, "confirm", lambda *a: replies.append(a[0]) and False)
        commands.save_button.click()
        assert replies == ["Replace greet?"] and "again" not in path.read_text()
        monkeypatch.setattr(window, "confirm", lambda *a: True)
        commands.save_button.click()
        assert "echo('again')" in path.read_text() and path.read_text().count("def greet") == 1
        monkeypatch.setattr(qt.QtWidgets.QInputDialog, "getText", lambda *a, **k: ("two words", True))
        warned = []
        monkeypatch.setattr(qt.QtWidgets.QMessageBox, "warning", lambda *a: warned.append(a[2]))
        commands.save_button.click()
        assert "'two words' cannot be a recipe's name" in warned[0]


def test_saving_a_recipe_under_a_name_another_file_has_asks_first(window, monkeypatch):
    write_recipes("lab.py", LAB_RECIPES)
    path = recipes.folder() / "loopback.py"
    with insthub.Server("t", [sim.Loopback()]):
        assert spin(5, lambda: word(window, "device", "local:t", "loopback") == "connected")
        window.open_device("local:t", "loopback")
        commands = window.device_page.commands
        commands.choose("echo")
        commands.args.setText("hello")
        names, offered, asked = iter(["nap", "greet"]), [], []
        monkeypatch.setattr(qt.QtWidgets.QInputDialog, "getText",
                            lambda *a, **k: offered.append(k["text"]) or (next(names), True))
        monkeypatch.setattr(window, "confirm", lambda *a: asked.append(a) and False)
        commands.save_button.click()                                         # Cancel: another name, then
        assert asked[0][0] == "Another recipe called nap?" and asked[0][2] == "Save as nap"
        assert "(lab.py, line 29)" in asked[0][1] and "as lab.nap or loopback.nap" in asked[0][1]
        assert offered == ["echo", "nap"] and len(asked) == 1                # (greet: no other has it)
        assert "def greet():" in path.read_text() and "def nap" not in path.read_text()
        assert recipes.find("greet").full_name == "loopback.greet"

        names = iter(["nap"])
        monkeypatch.setattr(window, "confirm", lambda *a: asked.append(a) or True)
        commands.save_button.click()                                         # saved all the same, if you say so
        assert len(asked) == 2 and "def nap():" in path.read_text()
        with pytest.raises(recipes.RecipeError, match="several recipes are called 'nap'"):
            recipes.find("nap")
        names = iter(["nap"])
        commands.save_button.click()                                         # (in its own file: Replace? only)
        assert [a[0] for a in asked[2:]] == ["Replace nap?"]


def test_long_output_keeps_the_line_you_read_and_what_you_selected(window):
    write_recipes("lab.py", LAB_RECIPES)
    window.resize(1200, 900)
    window.show()
    window.show_page("recipes")
    view = window.recipes_page.view
    assert spin(5, lambda: len(view._recipes) == 4)
    view.choose("nap")
    spin(0.1)
    box, bar = view.output, view.output.verticalScrollBar()

    def top():
        return box.cursorForPosition(qt.QtCore.QPoint(0, 0)).block()

    lines = [f"line {i:06d} " + "x" * 60 + "\n" for i in range(5000)]
    view._say("".join(lines[:3000]))
    spin(0.1)
    bar.setValue(bar.maximum() // 2)                                         # you scroll up to read, and select
    cursor = qt.QtGui.QTextCursor(top().next())
    cursor.movePosition(qt.QtGui.QTextCursor.MoveOperation.EndOfBlock, qt.QtGui.QTextCursor.MoveMode.KeepAnchor)
    box.setTextCursor(cursor)
    reading, selected = top().text(), cursor.selectedText()
    assert reading.startswith("line 00") and selected.startswith("line 00") and reading != selected
    for start in (300, 600, 900):                                            # a Run keeps the last lines printed:
        view._say("".join(lines[start:start + 3000]))                        # some go from the start as more come
        spin(0.05)
        assert box.toPlainText() == "".join(lines[start:start + 3000])
        assert top().text() == reading and box.textCursor().selectedText() == selected
    bar.setValue(bar.maximum())                                              # at the end, it follows the end
    view._say("".join(lines[1500:4500]))
    spin(0.05)
    assert bar.value() == bar.maximum() and box.toPlainText().endswith(lines[4499])
    bar.setValue(bar.maximum() // 3)                                         # not what it had: written anew, the
    where = bar.value()                                                      # scroll bar where it was
    view._say("something else\n" * 3000)
    spin(0.05)
    assert bar.value() == where and box.toPlainText() == "something else\n" * 3000


def test_what_a_recipe_returned_and_uses_as_the_window_writes_them():
    assert cookbook._result_text(None) == "(no result)" and cookbook._result_text(5) == "Result: 5"
    assert cookbook._result_text({"a": 1}) == 'Result:\n{\n  "a": 1\n}'
    long = cookbook._result_text(list(range(200_000)))                       # (as JSON: a line each)
    assert long.startswith("Result:\n[\n  0,\n  1,\n") and len(long) < cookbook.RESULT_SHOWN + 100
    assert long.endswith(",\n... and 1,688,896 more characters, not shown")  # (at the end of a line)
    assert cookbook._result_text("x" * 300_000) == \
        f"Result:\n{'x' * 200_000}\n... and 100,000 more characters, not shown"
    uses = (recipes.Use("sa.ch1", "center", "set", 3), recipes.Use("sa.ch1", "sweep", "call", 4),
            recipes.Use("sa", "center", "get", 5))
    r = recipes.Recipe("look", devices=("sa.ch1", "sa"), uses=uses)
    assert cookbook._uses(r) == "Uses <b>sa.ch1</b>: center = ..., sweep() · <b>sa</b>: center"
    assert cookbook._cut("a\nb\nc\n", "a\nb\nc\nd\n") == 0 and cookbook._cut("a\nb\nc\n", "b\nc\nd\n") == 2
    assert cookbook._cut("a\nb\n", "x\ny\n") is None
    assert cookbook._cut("ab\nb\n", "b\nc\n") == 3  # (whole lines only)
    assert cookbook._units("a\U0001f600b") == 4


FORM_RECIPES = '''\
from typing import Literal

import insthub
from insthub.recipes import recipe

LEVEL = 3


@recipe(params={"count": {"min": 1, "max": 100, "doc": "how many sweeps"}})
def setup(label: str, mode: Literal["cw", "sweep"] = "cw", on: bool = True, gains: list = [1, 2], count: int = 3,
          note: str = "hello", level=LEVEL, **more):
    """Every kind of parameter."""
    return [label, mode, on, gains, count, note, level, more]


def scale(factor: float, big: float = 1e15):
    """A number that must be given, and one no spin box holds."""
    return factor * big
'''


def test_a_recipes_parameters_each_get_the_control_they_ask_for(window):
    write_recipes("form.py", FORM_RECIPES)
    window.show_page("recipes")
    view = window.recipes_page.view
    assert spin(5, lambda: [r.name for r in view._recipes] == ["setup", "scale"])
    assert view.tiles["setup"].view.chips == ("label (required)", 'mode="cw"', "on=True", "gains=[1, 2]", "count=3",
                                              'note="hello"', "level=LEVEL")
    view.choose("setup")
    form = view.params
    controls = {name: type(form.control(name)).__name__ for name in form.controls}
    assert controls == {"label": "QLineEdit", "mode": "QComboBox", "on": "Switch", "gains": "QLineEdit",
                        "count": "NumberBox", "note": "QLineEdit", "level": "QLineEdit"}
    label, mode, on, gains, count, note, level = (form.control(n) for n in form.controls)
    assert label.text() == "" and label.placeholderText() == "required · str"
    assert [mode.itemText(i) for i in range(mode.count())] == ["cw", "sweep"] and mode.currentText() == "cw"
    assert on.isChecked() and gains.text() == "[1, 2]" and count.value() == 3 and count.decimals() == 0
    assert (count.minimum(), count.maximum()) == (1, 100) and note.text() == "hello"
    assert level.text() == "" and level.placeholderText() == "its default: LEVEL"  # (not a literal: not shown)
    assert form.more is not None and not form.reset_button.isEnabled()
    assert form.values() == {}                                               # only what differs from its default

    view.run()                                                               # one that must be given, is not
    assert view.output.toPlainText() == "Nothing ran: recipe setup needs label=..." and window._runs == []
    assert label.property("invalid") is True
    label.setText("x y")                                                     # (an edit clears the mark)
    assert not label.property("invalid") and form.reset_button.isEnabled()
    mode.setCurrentIndex(1)
    on.setChecked(False)
    gains.setText("[3, 4.5]")
    count.setValue(7)
    note.setText("")
    level.setText("5")
    assert form.values() == {"label": "x y", "mode": "sweep", "on": False, "gains": [3, 4.5], "count": 7,
                             "note": "", "level": 5}
    assert type(form.values()["count"]) is int
    for typed, said in (("gain=2 loose", "give each as NAME=VALUE: loose has no name"),
                        ("mode=cw", "mode has a field of its own"),
                        ("x='open", "a ' is not closed")):
        form.more.setText(typed)
        view.run()
        assert view.output.toPlainText() == f"Cannot read the parameters: {said}" and window._runs == []
        assert form.more.property("invalid") is True
    form.more.setText('gain=2 tag="a b"')
    view.run()
    assert spin(20, lambda: "done in" in view.status.text()), view.output.toPlainText()
    assert json.loads(view.output.toPlainText().partition("Result:")[2]) == [
        "x y", "sweep", False, [3, 4.5], 7, "", 5, {"gain": 2, "tag": "a b"}]
    form.reset()
    assert form.values() == {} and label.text() == "" and mode.currentText() == "cw" and on.isChecked()

    view.choose("scale")                                                     # another recipe: its own controls
    factor, big = view.params.control("factor"), view.params.control("big")
    assert type(factor).__name__ == type(big).__name__ == "QLineEdit"       # (required; beyond a spin box)
    assert big.text() == "1e15" and view.params.values() == {}
    factor.setText("abc")
    view.run()
    assert view.output.toPlainText() == "Cannot read the parameters: factor takes a number: abc is not one"
    factor.setText("2")
    assert view.params.values() == {"factor": 2}


def test_what_a_recipe_s_tile_shows():
    r = recipes.Recipe("look", "lab", Path("/x/lab.py"), 4, title="Look at it.", doc="Closely.",
                       devices=("sa", "scope"), named_later=True, dangerous=True,
                       params={"f": recipes.Param("f", 1e3, "1e3", meta={"unit": "Hz"})})
    view = cookbook.recipe_view(r)
    assert (view.title, view.subtitle, view.message, view.chips) == (
        "look", "sa · scope · one named when it runs", "Look at it.", ("f=1e3 Hz",))
    assert (view.badge, view.word) == ("DANGEROUS", "ready")
    assert view.tip == "lab.look · your recipes · lab.py, line 4\nLook at it.\nClosely."
    plain = cookbook.recipe_view(recipes.Recipe("bare", "lab", Path("/x/lab.py"), 9, title="bare"))
    assert (plain.subtitle, plain.message, plain.chips, plain.badge) == ("no device", "", (), "")  # (no docstring)
    broken = cookbook.recipe_view(dataclasses.replace(r, error="it is an async def"), ("bad", "cannot be used", ""))
    assert (broken.status, broken.message) == ("bad", "Cannot be used: it is an async def")
    app = qt.application()
    font = app.font()
    metrics = qt.QtGui.QFontMetricsF(font)
    width = metrics.horizontalAdvance("ab ab") + 1
    assert ui.wrapped_lines("ab ab ab ab ab", metrics, width, 5) == ["ab ab", "ab ab", "ab"]
    two = ui.wrapped_lines("ab ab ab ab ab ab", metrics, width, 2)
    assert two[0] == "ab ab" and two[1].endswith("…") and len(two) == 2     # (the last line cut short)
    assert ui.wrapped_lines("", metrics, width, 3) == []


def test_the_recipes_page_lists_every_recipe_and_opens_nothing_by_itself(window, monkeypatch):
    opened = []
    monkeypatch.setattr(cookbook, "open_path", lambda path: opened.append(path) or True)
    window.show_page("recipes")
    page = window.recipes_page
    assert window.pages.currentWidget() is page and window.sidebar.nav["recipes"].isChecked()
    assert spin(5, lambda: not page.view.empty.isHidden())                  # none yet: what one is, where it goes
    assert not page.view.tiles and page.view.empty.findChild(qt.QtWidgets.QLabel).text() == "No recipes yet"
    assert page.search.isHidden()                                            # (nothing to search)
    assert not recipes.folder().exists()                                     # (made only when you open it)

    write_recipes("lab.py", LAB_RECIPES)
    write_recipes("bad.py", "def oops(:\n    pass\n")
    write_recipes("more.py", 'import insthub\n\n\ndef blink(times: int = 3):\n    """Blink."""\n'
                             '    insthub.device("led").blink(times)\n')
    window.show_page("recipes")                                              # (read again when it opens)
    view = page.view
    assert spin(5, lambda: [r.full_name for r in view._recipes] == ["lab.tune", "lab.broken", "lab.typo", "lab.nap",
                                                                     "more.blink"])
    assert page.header.subtitle.text().startswith("5 recipes in 2 files")
    assert not view.notice.isHidden() and "bad.py:1" in view.warning.text()  # it cannot be read
    lab, more = (view.groups[recipes.folder() / name] for name in ("lab.py", "more.py"))  # a section per file
    assert lab.name.text() == "lab.py" and lab.detail.text() == "your recipes · 4 recipes"
    assert list(lab.tiles) == [(str(recipes.folder() / "lab.py"), n) for n in ("tune", "broken", "typo", "nap")]
    nap = view.tiles["nap"].view
    assert (nap.subtitle, nap.chips, nap.message) == ("loopback", ("seconds=60",), "Sleeps until it is stopped.")
    assert view.tiles["blink"].view.chips == ("times=3",)

    page.search.setText("SYNTH")                                             # a search, by its devices too
    shown = [name for name, tile in view.tiles.items() if tile.isVisibleTo(view)]
    assert shown == ["tune", "broken", "typo"] and more.isHidden() and view.nothing.isHidden()
    page.search.setText("blink")
    assert [n for n, t in view.tiles.items() if t.isVisibleTo(view)] == ["blink"] and lab.isHidden()
    page.search.setText("nothing like it")
    assert not view.nothing.isHidden() and "nothing like it" in view.nothing.text()
    page.search.clear()
    menu = view.menu_for(cookbook._key(view._recipes[0]))                    # a tile's menu
    assert [(x.text(), x.isEnabled()) for x in menu.actions()] == [
        ("Run", True), ("Open its file", True), ("Open in your editor", True), ("Copy the command that runs it", True)]

    view.choose("nap")                                                       # opened: it takes the page
    assert view.is_open() and page.header.isHidden() and view.head.back.text() == "All recipes"
    assert view.head.title.property("role") == "h1" and view.listing.isHidden()
    assert view.code.toPlainText().startswith("def nap(") and view.run_button.isEnabled()
    spin(0.3)
    assert opened == [] and window._runs == [] and window.file_editors == {}  # nothing opened or run by itself
    view.open_button.click()                                                 # its file, in a window of its own
    lab_file, = window.file_editors.values()
    assert lab_file.path == recipes.folder() / "lab.py" and lab_file.isVisible()
    assert lab_file.code.textCursor().blockNumber() + 1 == view.current().line  # (at the recipe)
    lab_file.close()
    view.head.back.click()                                                   # back to the tiles
    assert not view.is_open() and not page.header.isHidden() and not view.listing.isHidden()
    page.folder_button.click()
    lab.name.click()                                                         # (a section's name opens its file)
    assert [ed.path for ed in window.file_editors.values()] == [recipes.folder() / "lab.py"]
    assert opened == [recipes.folder()]                                      # (only the folder: elsewhere)
    view.choose("tune")
    window.show_page("recipes")                                              # the sidebar: the tiles again
    assert not view.is_open() and not page.header.isHidden()


def test_recipes_that_cannot_be_read_at_all_are_said_so_on_their_page(window, monkeypatch):
    def unreadable(*args):
        raise OSError("the disk is gone")

    monkeypatch.setattr(recipes, "available", unreadable)                    # (in the worker that reads them)
    window.show_page("recipes")
    view = window.recipes_page.view
    assert spin(5, lambda: "OSError: the disk is gone" in view.warning.text())
    assert not view.notice.isHidden() and window.known_recipes() == ([], ["OSError: the disk is gone"])


Qt = qt.QtCore.Qt
CTRL = Qt.KeyboardModifier.ControlModifier


def change(box, old, new):
    """Change the first `old` in a code box to `new`, as an edit (one step to undo)."""
    text = box.toPlainText()
    at = text.index(old)
    cursor = box.textCursor()
    cursor.setPosition(at)
    cursor.setPosition(at + len(old), qt.QtGui.QTextCursor.MoveMode.KeepAnchor)
    cursor.beginEditBlock()
    cursor.insertText(new)
    cursor.endEditBlock()
    box.setTextCursor(cursor)


def cursor_after(box, text):
    cursor = box.textCursor()
    cursor.setPosition(box.toPlainText().index(text) + len(text))
    box.setTextCursor(cursor)


def open_recipe(window, name):
    """A recipe opened on the Recipes page (its view)."""
    window.show_page("recipes")
    view = window.recipes_page.view
    assert spin(5, lambda: name in view.tiles)
    view.choose(name)
    return view


def test_a_recipe_s_code_is_changed_and_saved_into_its_file(window):
    path = recipes.folder() / "lab.py"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xef\xbb\xbf" + LAB_RECIPES.replace("\n", "\r\n").encode())  # a BOM, and \r\n line ends
    path.chmod(0o640)
    view = open_recipe(window, "tune")
    code = view.code
    assert isinstance(code, editor.CodeEdit) and not code.isReadOnly() and code.isUndoRedoEnabled()
    assert code.toPlainText().startswith("def tune(mhz: float = 1000") and "\r" not in code.toPlainText()
    assert code._number(0) == "7" and code._number(3) == "10"               # the file's own line numbers
    assert not view.save_button.isHidden() and not view.save_button.isEnabled()        # (Save: there, to edit)
    assert "edited" not in view.code_caption.text() and not code.is_dirty()
    assert view.code_caption.text().startswith("Code · lab.py, line 7 · your recipes") and window.unsaved() == []

    change(code, "mhz: float = 1000", "mhz: float = 1500")                  # an edit: Save comes, and a mark
    assert code.is_dirty() and view.save_button.isEnabled() and "edited" in view.code_caption.text()
    assert window.unsaved() == [code] and code.accessibleName() == "The code of tune (lab.py)"
    key(code, Qt.Key.Key_S, CTRL)                                            # Ctrl+S: written into its file
    want = LAB_RECIPES.replace("mhz: float = 1000", "mhz: float = 1500")
    assert path.read_bytes() == b"\xef\xbb\xbf" + want.replace("\n", "\r\n").encode()  # (all else as it was)
    assert path.stat().st_mode & 0o777 == 0o640
    assert not code.is_dirty() and not view.save_button.isEnabled() and "edited" not in view.code_caption.text()
    assert view.tiles["tune"].view.chips == ("mhz=1500", "dbm=0")           # its tile and parameters, at once
    assert view.params.control("mhz").value() == 1500 and "Saved lab.py" in window.toast.text()
    assert code.document().isUndoAvailable()                                 # (what was done can still be undone)

    change(code, "def tune(", "def retune(")                                 # renamed: open under its new name
    code.saveRequested.emit()
    assert view.is_open() and view.current().name == "retune" and view.head.title.text() == "retune"
    assert "retune" in view.tiles and "tune" not in view.tiles and code.toPlainText().startswith("def retune(")

    change(code, "dbm: float = 0)", "/, dbm: float = 0)")                    # what `insthub check` says, on its line
    assert view.save() and code.toPlainText().startswith("def retune(mhz: float = 1500, /, dbm")
    assert [(p.line, p.severity) for p in code._problems] == [(1, "error")]  # (line 7 of the file: the def's)
    assert "cannot be given by name" in code._problems[0].message and not view.run_button.isEnabled()
    change(code, "synth.power = dbm", "synth.power = = dbm")                 # not Python: marked as typed
    code.check_now()
    assert [(p.line, p.severity) for p in code._problems] == [(7, "error")]
    code.undo()                                                              # (back to what was saved)
    assert not code.is_dirty()
    change(code, "1500, /, dbm", "1500, dbm")
    assert view.save() and code._problems == [] and view.run_button.isEnabled()
    assert path.read_bytes() == b"\xef\xbb\xbf" + want.replace("def tune(", "def retune(").replace("\n", "\r\n").encode()


def test_edits_are_never_replaced_when_the_file_changes_on_disk(window, monkeypatch):
    path = write_recipes("lab.py", LAB_RECIPES)
    view = open_recipe(window, "tune")
    code = view.code
    change(code, "synth.power = dbm", "synth.power = dbm + 1")
    path.write_text("# a line more above\n" + LAB_RECIPES)                  # another part of the file changed
    assert spin(5, lambda: code._number(0) == "8") and view.disk.isHidden()  # meanwhile: its lines are followed
    assert "dbm + 1" in code.toPlainText() and code.is_dirty()
    so = "# a line more above\n" + LAB_RECIPES.replace("It says where it is.", "It says so.")
    path.write_text(so)                                                      # its own lines changed by another
    assert spin(5, lambda: not view.disk.isHidden())                         # editor: said, and the edit kept
    assert "dbm + 1" in code.toPlainText() and code.is_dirty() and "It says so." not in code.toPlainText()
    assert view.disk.text.text().startswith("<b>lab.py</b> changed on disk.")
    looks, reads, read, look = [], [], cookbook._read_code, view._refresh_code
    monkeypatch.setattr(cookbook, "_read_code", lambda r: reads.append(r) or read(r))
    monkeypatch.setattr(view, "_refresh_code", lambda *a, **k: looks.append(1) or look(*a, **k))
    assert spin(2, lambda: len(looks) >= 3) and reads == []                 # (that version is not read again
    monkeypatch.setattr(cookbook, "_read_code", read)                       # at each render)
    monkeypatch.delattr(view, "_refresh_code")
    assert not view.save()                                                   # a save writes nothing then
    assert "lab.py changed on disk" in view.status.text() and "dbm + 1" not in path.read_text()
    view.disk.reload.click()                                                 # Reload: the file's version
    assert not code.is_dirty() and "dbm + 1" not in code.toPlainText() and view.disk.isHidden()
    assert "It says so." in code.toPlainText()
    assert code._number(0) == "8" and view.code_caption.text().startswith("Code · lab.py, line 8")

    change(code, "synth.power = dbm", "synth.power = dbm + 2")
    path.write_text("# two lines more\n# above\n" + LAB_RECIPES)             # (its docstring as it was)
    assert spin(5, lambda: not view.disk.isHidden())
    view.disk.keep.click()                                                   # Keep mine: saving asks first
    assert view.disk.isHidden() and code.is_dirty()
    spin(0.4)
    assert view.disk.isHidden()                                              # (and it is not said again)
    asked = []
    monkeypatch.setattr(window, "confirm", lambda title, *a: asked.append(title) and False)
    assert not view.save() and "dbm + 2" not in path.read_text() and code.is_dirty()
    monkeypatch.setattr(window, "confirm", lambda title, *a: asked.append(title) or True)
    assert view.save() and asked == ["Save over lab.py?", "Save over lab.py?"]
    assert path.read_text() == "# two lines more\n# above\n" + LAB_RECIPES.replace(
        "It says where it is.", "It says so.").replace("synth.power = dbm", "synth.power = dbm + 2")
    assert not code.is_dirty() and code._number(0) == "9"                   # (where the recipe is now)
    path.write_text(LAB_RECIPES)                                             # changed while nothing is edited:
    assert spin(5, lambda: code._number(0) == "7" and "dbm + 2" not in code.toPlainText())  # shown as it is
    assert view.disk.isHidden() and not code.is_dirty()

    change(code, "synth.power = dbm", "synth.power = dbm + 3")              # gone from its file meanwhile
    path.write_text(LAB_RECIPES.replace("def tune(", "def retuned("))       # (renamed there): Keep mine, then
    assert spin(5, lambda: not view.disk.isHidden())                         # Save, adds it at its end
    view.disk.reload.click()
    assert code.is_dirty() and window.toast.text() == "lab.py has no tune now: your code is kept (Keep mine, Save: " \
        "at its end)"
    view.disk.keep.click()
    asked.clear()
    assert view.save() and asked == ["Add tune to lab.py?"] and not code.is_dirty()
    text = path.read_text()
    assert text.startswith(LAB_RECIPES.replace("def tune(", "def retuned(")) and text.endswith(
        "\n\n\ndef tune(mhz: float = 1000, dbm: float = 0):\n" + "".join(LAB_RECIPES.partition(
            "def tune(mhz: float = 1000, dbm: float = 0):\n")[2].partition("\n\n\n")[0]).replace(
            "synth.power = dbm", "synth.power = dbm + 3") + "\n")
    first = text.split("\n").index("def tune(mhz: float = 1000, dbm: float = 0):") + 1
    assert code._number(0) == str(first) and view.is_open() and view.current().name == "tune"
    assert view.current().line == first


def test_run_saves_the_code_first_and_runs_nothing_if_it_cannot(window):
    path = write_recipes("lab.py", LAB_RECIPES)
    with insthub.Server("t", [sim.SimSynth(), sim.Loopback()]):
        assert spin(5, lambda: word(window, "device", "local:t", "synth") == "connected")
        window.open_device("local:t", "synth")
        tab = window.device_page.recipes
        assert spin(5, lambda: "tune" in tab.tiles)
        tab.choose("tune")
        change(tab.code, '"tuned to {mhz} MHz"', '"now at {mhz} MHz"')
        tab.run()                                                            # (a run reads the file)
        assert not tab.code.is_dirty() and '"now at {mhz} MHz"' in path.read_text()
        assert spin(20, lambda: "done in" in tab.status.text()), tab.output.toPlainText()
        assert tab.output.toPlainText().startswith("now at 1000 MHz\n")

        if os.name == "posix" and os.geteuid() != 0:                         # a save that fails: nothing runs
            path.chmod(0o444)
            change(tab.code, "now at", "then at")
            runs = len(window._runs)
            tab.run()
            said = tab.output.toPlainText()
            assert said.startswith("Nothing ran: it could not be saved first: the file is read-only"), said
            assert tab.status.property("role") == "error" and len(window._runs) == runs and tab.code.is_dirty()
            assert '"now at {mhz} MHz"' in path.read_text()
            path.chmod(0o644)
            tab.code.revert()


def test_edits_not_saved_are_asked_about_before_they_are_left(window, monkeypatch):
    path = write_recipes("lab.py", LAB_RECIPES)
    asked, answer = [], ["cancel"]
    monkeypatch.setattr(window, "_unsaved_choice",
                        lambda boxes, why: asked.append((why, [b.accessibleName() for b in boxes])) or answer[0])
    with insthub.Server("t", [sim.SimSynth(), sim.Loopback()]):
        assert spin(5, lambda: word(window, "device", "local:t", "loopback") == "connected")
        view = open_recipe(window, "tune")
        window.show_page("devices")                                          # nothing to ask: nothing asked
        assert asked == [] and window.pages.currentWidget() is window.devices_page
        view = open_recipe(window, "tune")
        change(view.code, "dbm: float = 0", "dbm: float = 3")
        view.head.back.click()                                               # Cancel: each stays as it is
        window.show_page("devices")
        window.open_device("local:t", "synth")
        window.quit()
        assert [why for why, _ in asked] == ["close tune", "go to Devices", "open synth", "quit"]
        assert asked[0][1] == ["The code of tune (lab.py)"]
        assert view.is_open() and window.pages.currentWidget() is window.recipes_page and not window._closed
        assert view.code.is_dirty() and not window._quitting

        answer[0] = "discard"                                                # Discard: the file's version again
        window.show_page("devices")
        assert window.pages.currentWidget() is window.devices_page and not view.code.is_dirty()
        assert "dbm: float = 3" not in view.code.toPlainText() and path.read_text() == LAB_RECIPES

        view = open_recipe(window, "tune")                                   # Save: written, then it goes on
        change(view.code, "dbm: float = 0", "dbm: float = 3")
        answer[0] = "save"
        window.show_page("servers")
        assert window.pages.currentWidget() is window.servers_page and not view.code.is_dirty()
        assert path.read_text() == LAB_RECIPES.replace("dbm: float = 0", "dbm: float = 3")

        window.open_device("local:t", "loopback")                            # a device's page: Back and the
        tab = window.device_page.recipes                                     # next device ask too
        assert spin(5, lambda: "nap" in tab.tiles)
        tab.choose("nap")
        change(tab.code, "seconds: float = 60", "seconds: float = 6")
        answer[0] = "cancel"
        window.go_back()
        window.open_device("local:t", "synth")
        assert [why for why, _ in asked[-2:]] == ["go back", "open synth"]
        assert window._detail == ("device", "local:t", "loopback") and tab.is_open() and tab.code.is_dirty()
        path.write_text(LAB_RECIPES + "\n")                                  # (the file changed, not nap: its
        assert spin(5, lambda: tab._stamp == recipes.stamp(path)) and tab.disk.isHidden()  # lines are followed)
        path.write_text(LAB_RECIPES.replace('"""Sleeps until', '"""Naps until'))  # (nap changed meanwhile: kept)
        assert spin(5, lambda: not tab.disk.isHidden()) and tab.code.is_dirty()
        answer[0] = "save"                                                   # a save that fails: it stays
        window.open_device("local:t", "synth")
        assert window._detail == ("device", "local:t", "loopback") and tab.code.is_dirty()
        answer[0] = "discard"
        window.open_device("local:t", "synth")
        assert window._detail == ("device", "local:t", "synth") and not tab.is_open() and window.unsaved() == []


def test_the_question_before_edits_are_left_is_save_discard_or_cancel(window):
    write_recipes("lab.py", LAB_RECIPES)
    view = open_recipe(window, "tune")
    change(view.code, "dbm: float = 0", "dbm: float = 3")
    buttons, said = qt.QtWidgets.QMessageBox.StandardButton, []

    def answer(button):  # (in the question's own event loop)
        box = next(w for w in qt.QtWidgets.QApplication.topLevelWidgets()
                   if isinstance(w, qt.QtWidgets.QMessageBox) and w.isVisible())
        said.append(box.text())
        box.button(button).click()

    for button, choice in ((buttons.Cancel, "cancel"), (buttons.Discard, "discard"), (buttons.Save, "save")):
        qt.QtCore.QTimer.singleShot(0, lambda button=button: answer(button))
        assert window._unsaved_choice([view.code], "quit") == choice
    assert said[0] == "The code of tune (lab.py) has changes that are not saved.\n\nSave them before you quit?"
    view.code.revert()


def test_hiding_to_the_tray_keeps_edits_and_asks_nothing(tray_window, monkeypatch):
    window = tray_window
    write_recipes("lab.py", LAB_RECIPES)
    monkeypatch.setattr(window, "_unsaved_choice", lambda *a: pytest.fail("asked"))
    window.show()
    view = open_recipe(window, "tune")
    change(view.code, "dbm: float = 0", "dbm: float = 3")
    window.close()                                                           # to the tray
    assert window.isHidden() and not window._closed and view.code.is_dirty()
    window.bring_up()
    assert view.is_open() and "dbm: float = 3" in view.code.toPlainText()
    view.code.revert()


def test_quit_asks_only_of_what_it_can_save_and_shows_why_a_save_failed(tray_window, monkeypatch):
    window = tray_window
    path = write_recipes("lab.py", LAB_RECIPES)
    asked = []
    monkeypatch.setattr(window, "_unsaved_choice", lambda boxes, why: asked.append(why) or "save")
    window.show()
    dialog = forms.ServerDialog(window)                                      # a form's more keys: its own Save
    at_end(dialog.extra, "lazy = true")                                      # and Cancel keep or drop them
    assert dialog.extra.is_dirty() and window.unsaved() == []
    dialog.extra.revert()
    dialog.close()
    view = open_recipe(window, "tune")
    change(view.code, "dbm: float = 0", "dbm: float = 3")
    window.close()                                                           # to the tray, the edit kept
    path.write_text(LAB_RECIPES.replace("It says where it is.", "It says so."))  # (its lines, elsewhere)
    window.quit()                                                            # Save: it fails; the window says why
    assert asked == ["quit"] and not window._closed and window.isVisible() and view.code.is_dirty()
    assert view.status.text().startswith("Not saved: lab.py changed on disk") and path.read_text() != LAB_RECIPES
    view.code.revert()


def test_code_not_saved_when_the_program_ends_without_asking_is_kept_and_offered(window, monkeypatch):
    path = write_recipes("lab.py", LAB_RECIPES)
    view = open_recipe(window, "tune")
    change(view.code, "dbm: float = 0", "dbm: float = 4")
    other = write_recipes("other.py", "def other():\n    return 1\n")
    ed = window.edit_file(other, kind="recipes")
    at_end(ed.code, "# more\n")
    window._shutdown()                                                       # (SIGTERM, a log out: nobody asked)
    kept = path.with_name(".lab.unsaved.py")
    assert kept.read_text() == LAB_RECIPES.replace("dbm: float = 0", "dbm: float = 4") and path.read_text() == \
        LAB_RECIPES                                                          # (the file as it would be saved)
    assert kept.stat().st_mode & 0o777 == 0o600                              # (yours only)
    assert other.with_name(".other.unsaved.py").read_text() == "def other():\n    return 1\n# more\n"
    assert sorted(r.name for r in recipes.available()[0]) == ["broken", "nap", "other", "tune", "typo"]  # (no recipes)
    assert window.settings.value("unsaved-copies").split("\n") == [str(kept), str(other.with_name(".other.unsaved.py"))]
    view.code.revert()
    asked = []
    monkeypatch.setattr(manager.Manager, "confirm", lambda self, title, text, *a: asked.append((title, text)) or True)
    again = manager.Manager(refresh_ms=150)                                  # the next start: offered
    try:
        assert spin(2, lambda: asked) and asked[0][0] == "Changes not saved" and str(kept) in asked[0][1]
        key_of = file_window.FileEditor.key_of
        assert {key_of(kept), key_of(other.with_name(".other.unsaved.py"))} <= set(again.file_editors)
        assert again.settings.value("unsaved-copies") is None                # (asked once)
    finally:
        again.close()
    third = manager.Manager(refresh_ms=150)
    spin(0.2)
    assert len(asked) == 1
    third.close()


def test_code_that_is_not_python_is_not_run_and_saved_only_with_a_word(window):
    path = write_recipes("lab.py", LAB_RECIPES)
    view = open_recipe(window, "tune")
    code = view.code
    change(code, "synth.power = dbm", "synth.power = dbm +")
    line = LAB_RECIPES.split("\n").index("    synth.power = dbm") + 1
    runs = len(window._runs)
    view.run()                                                               # Run: nothing written, nothing runs
    assert path.read_text() == LAB_RECIPES and len(window._runs) == runs and code.is_dirty()
    assert view.output.toPlainText().startswith(f"Nothing ran, and nothing was saved: line {line}: ")
    assert code.textCursor().blockNumber() == line - 7 and view.status.property("role") == "error"
    assert view.save()                                                       # Save: written, as an editor does,
    assert "dbm +" in path.read_text() and view.status.property("role") == "error"  # and said
    assert view.status.text().startswith(f"Saved lab.py, but line {line}: ")
    assert "none of its recipes can be used until it is fixed" in view.status.text()
    assert spin(5, lambda: "nap" not in view.tiles) and view.is_open() and view.current() is None
    assert view.open_button.isEnabled() and view.head.pill.text() == "cannot be used"
    assert "Open it here" in view.warning.text()                            # (on the tiles: a link to fix it)
    view.warning.linkActivated.emit("0")
    ed = editor_of(window, path)
    assert ed.code.textCursor().blockNumber() + 1 == line
    ed.close_now()
    change(code, "synth.power = dbm +", "synth.power = dbm")               # fixed here: all is well again
    assert view.save() and spin(5, lambda: "nap" in view.tiles) and view.current().name == "tune"
    assert view.status.text() == "" and path.read_text() == LAB_RECIPES


def test_open_it_here_is_offered_for_a_file_none_of_whose_recipes_can_be_used(window, tmp_path):
    """The link comes from the parts of a problem (recipes.FileProblem): a file that is there, none of
    whose recipes can be used, at the line it names; not for a problem of one recipe, of a file as a
    whole (no line), of a file that is not there, or of the folder (plain text)."""
    path = write_recipes("lab.py", LAB_RECIPES)
    window.show_page("recipes")
    view = window.recipes_page.view
    view.load(([], [recipes.FileProblem(path, 4, "invalid syntax (so none of its recipes can be used)", True),
                    recipes.FileProblem(path, 9, "recipe tune: it has no such device"),
                    recipes.FileProblem(path, None, "cannot be read: it is not UTF-8", True),
                    recipes.FileProblem(tmp_path / "gone.py", 2, "invalid syntax", True),
                    "insthub runs none of its recipes, since every user may change its folder"]))
    assert view._broken == [(path, 4)] and view.warning.text().count("Open it here") == 1
    view.warning.linkActivated.emit("0")
    ed = editor_of(window, path)
    assert ed.code.textCursor().blockNumber() + 1 == 4
    ed.close_now()


def test_ctrl_s_saves_a_recipe_from_its_parameters_and_open_file_asks_first(window, monkeypatch):
    path = write_recipes("lab.py", LAB_RECIPES)
    active(window)
    view = open_recipe(window, "tune")
    change(view.code, "dbm: float = 0", "dbm: float = 2")
    field = view.params.control("mhz")
    field.setFocus()
    focused = qt.QtWidgets.QApplication.focusWidget
    assert spin(1, lambda: focused() is not None and (focused() is field or field.isAncestorOf(focused())))
    QTest.keyClick(focused(), Qt.Key.Key_S, CTRL)                           # (in a parameter, not the code box)
    assert "dbm: float = 2" in path.read_text() and not view.code.is_dirty()
    change(view.code, "dbm: float = 2", "dbm: float = 5")
    asked, answer = [], ["cancel"]
    monkeypatch.setattr(window, "_unsaved_choice", lambda boxes, why: asked.append(why) or answer[0])
    view.open_button.click()                                                 # Open file: first, save?
    assert asked == ["open lab.py"] and window.file_editors == {}
    answer[0] = "save"
    view.open_button.click()
    assert "dbm: float = 5" in path.read_text() and "dbm: float = 5" in editor_of(window, path).code.toPlainText()


def test_a_recipe_s_code_has_room_to_be_edited(window):
    write_recipes("lab.py", LAB_RECIPES)
    window.resize(1920, 1150)
    window.show()
    view = open_recipe(window, "tune")
    assert spin(1, lambda: view.code.height() > cookbook._lines_high(view.code, 30))  # the Recipes page: all it has
    assert view.code.width() > view.output.width() * 1.3                    # (and more of its width than Output)
    with insthub.Server("t", [sim.SimSynth(), sim.Loopback()]):
        assert spin(5, lambda: word(window, "device", "local:t", "synth") == "connected")
        window.resize(1220, 800)
        window.open_device("local:t", "synth")
        tab = window.device_page.recipes
        child, parent = tab, tab.parentWidget()
        while parent is not None:  # (its tab chosen)
            if isinstance(parent, qt.QtWidgets.QTabWidget) and parent.indexOf(child) >= 0:
                parent.setCurrentWidget(child)
            child, parent = parent, parent.parentWidget()
        assert spin(5, lambda: "tune" in tab.tiles)
        tab.choose("tune")
        assert spin(1, lambda: tab.code.height() >= cookbook._lines_high(tab.code, cookbook.CODE_LINES_LEAST))


def test_a_file_that_holds_a_paragraph_separator_is_only_shown(window, tmp_path):
    path = write_recipes("lab.py", LAB_RECIPES.replace("It says where it is.", "It says where it is."))
    view = open_recipe(window, "tune")                                       # (a save would write a line
    assert view.code.isReadOnly() and view.save_button.isHidden()          # break in its place)
    assert "Read-only: line 4 holds the character U+2029" in view.code_caption.toolTip()
    ed = window.edit_file(path, kind="recipes")
    assert ed.code.isReadOnly() and ed.save_button.isHidden() and not ed.header.badge.isHidden()
    assert ed.status.text().startswith("Read-only: line 10 holds the character U+2029")
    config = tmp_path / "bench.toml"
    config.write_text('[server]\nname = "a b"\n', encoding="utf-8")
    ed = window.edit_file(config, kind="server")
    assert ed.code.isReadOnly() and ed.save_button.isHidden()
    config.write_text('[server]\nname = "ab"\n', encoding="utf-8")         # (taken out elsewhere: to edit again)
    assert spin(3, lambda: not ed.code.isReadOnly()) and not ed.save_button.isHidden() and ed.header.badge.isHidden()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root may write any file")
def test_a_recipe_file_that_is_not_yours_to_change_is_shown_read_only(window):
    path = write_recipes("lab.py", LAB_RECIPES)
    path.chmod(0o444)
    view = open_recipe(window, "tune")
    code = view.code
    assert code.isReadOnly() and not code.isUndoRedoEnabled() and code._number(0) == "7"
    assert view.code_caption.text().endswith(" · read-only")
    assert view.code_caption.toolTip().endswith("Read-only: lab.py is read-only for you")
    type_text(code, "x")                                                     # (in vain: it says why)
    assert qt.QtWidgets.QToolTip.text() == "Read-only: lab.py is read-only for you"
    key(code, Qt.Key.Key_S, CTRL)
    assert code.toPlainText().startswith("def tune(") and not code.is_dirty() and window.unsaved() == []
    assert view.save_button.isHidden() and code.extraSelections() == []    # (no current line in a box to read)
    path.chmod(0o644)
    assert recipes.edit_blocker(path) == ""
    path.parent.chmod(0o777)                                                 # a folder every user may change
    try:
        assert recipes.edit_blocker(path).startswith(f"every user may change {path.parent}")
    finally:
        path.parent.chmod(0o755)


def test_the_code_box_completes_what_the_devices_have(window):
    write_recipes("lab.py", LAB_RECIPES)
    with insthub.Server("t", [sim.SimSynth(), sim.Loopback()]):
        assert spin(5, lambda: word(window, "device", "local:t", "synth") == "connected")
        context = window.python_context(("mhz", "dbm"), "lab.py")            # what the window knows of them
        assert context.devices["synth"]["type"] == "SimSynth" and "rf" in context.devices["synth"]["commands"]
        assert context.where["synth"] == "SimSynth · t · simulated" and context.params == ("mhz", "dbm")
        assert window.python_context(("mhz", "dbm"), "lab.py") is context    # (the same while none changed,
        probe = window.servers["local:t"].probe                              # also after a probe that found
        assert spin(5, lambda: window.servers["local:t"].probe is not probe)  # only what they do now)
        assert window.python_context(("mhz", "dbm"), "lab.py") is context
        assert window.python_context(("mhz",), "lab.py") is not context
        view = open_recipe(window, "tune")
        code = view.code
        code.setFocus()
        cursor_after(code, "synth.power = dbm")
        type_text(code, "\nsynth.")                                          # after a device: what it has
        assert code._completion.is_open()
        kinds = {item.text: item.kind for item in code._completion.popup.items}
        assert kinds["rf"] == "command" and kinds["sweep"] == "command" and kinds["frequency"] == "property"
        type_text(code, "fr")
        assert code._completion.popup.items[0].text == "frequency"
        key(code, Qt.Key.Key_Tab)                                            # Tab takes it
        assert not code._completion.is_open() and "    synth.power = dbm\n    synth.frequency\n" in code.toPlainText()
        type_text(code, '\nx = insthub.device("')                            # the names of the devices
        assert code._completion.is_open()
        found = {item.text: item.detail for item in code._completion.popup.items}
        assert found["synth"] == "SimSynth · t · simulated" and "loopback" in found
        key(code, Qt.Key.Key_Escape)
        assert not code._completion.is_open() and window.pages.currentWidget() is window.recipes_page
        code.revert()


# ---------------------------------------------------------------- a file, in a window of its own
def editor_of(window, path):
    """The window a file is open in (Manager.edit_file)."""
    return window.file_editors[file_window.FileEditor.key_of(path)]


def menu_item(menu, text):
    """Choose the item of a menu that says `text`."""
    next(x for x in menu.actions() if x.text() == text).trigger()


def test_a_recipes_file_is_changed_and_saved_in_a_window_of_its_own(window, monkeypatch):
    path = recipes.folder() / "lab.py"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xef\xbb\xbf" + LAB_RECIPES.replace("\n", "\r\n").encode())  # a BOM, and \r\n line ends
    view = open_recipe(window, "tune")
    view.open_button.click()                                                 # Open file: all of it, at the recipe
    ed = editor_of(window, path)
    assert isinstance(ed, file_window.FileEditor) and ed.isVisible() and ed.windowTitle() == "lab.py[*] - insthub"
    assert not ed.isWindowModified()                                         # ([*]: marked while edited)
    assert ed.header.title.text() == "lab.py" and str(path.parent) in ed.header.subtitle.text()
    code = ed.code
    assert code.language == "python" and not code.isReadOnly() and code.toPlainText() == LAB_RECIPES
    assert code._number(0) == "1" and code.textCursor().blockNumber() == 6  # (line 7: def tune)
    assert ed.header.pill.isHidden() and not ed.save_button.isEnabled() and window.unsaved() == []

    nap = next(r for r in view._recipes if r.name == "nap")                  # its tile's menu: the same window,
    menu_item(view.menu_for(cookbook._key(nap)), "Open its file")           # at that recipe
    assert editor_of(window, path) is ed and len(window.file_editors) == 1
    assert code.textCursor().blockNumber() + 1 == nap.line
    opened = []
    for module in (cookbook, file_window):                                   # (a recipe's menu, the file's window)
        monkeypatch.setattr(module, "open_path", lambda p: opened.append(p) or True)
    menu_item(view.menu_for(cookbook._key(nap)), "Open in your editor")     # and in your editor, as before
    ed.open_button.click()
    assert opened == [path, path]

    change(code, "mhz: float = 1000", "mhz: float = 1200")                  # an edit: marked
    assert code.is_dirty() and not ed.header.pill.isHidden() and ed.header.pill.text() == "edited"
    assert ed.isWindowModified()
    assert ed.save_button.isEnabled() and window.unsaved() == [code]
    key(code, Qt.Key.Key_S, CTRL)                                            # Ctrl+S: written, as the file was
    want = LAB_RECIPES.replace("mhz: float = 1000", "mhz: float = 1200")
    assert path.read_bytes() == b"\xef\xbb\xbf" + want.replace("\n", "\r\n").encode()
    assert not code.is_dirty() and ed.header.pill.isHidden() and ed.status.text() == "Saved lab.py"
    assert view.tiles["tune"].view.chips == ("mhz=1200", "dbm=0")           # its tiles, at once
    assert view.params.control("mhz").value() == 1200                       # and the recipe open, its code too
    assert view.code.toPlainText().startswith("def tune(mhz: float = 1200") and not view.code.is_dirty()

    code.setFocus()
    cursor_after(code, "synth.power = dbm")
    type_text(code, "\ninsthub.dev")                                         # completions, as in a recipe's code
    assert "device" in offered(code)
    key(code, Qt.Key.Key_Escape)                                             # Esc closes them...
    assert not code._completion.is_open() and ed.isVisible()
    key(code, Qt.Key.Key_Escape)                                             # ...and never the window
    assert ed.isVisible()
    at_end(code, "\ndef oops(:\n    pass\n")                                # what is wrong: underlined, and listed
    code.check_now()
    line = code.toPlainText().split("\n").index("def oops(:") + 1
    assert not ed.problems.isHidden() and f"Line {line}</a>: invalid syntax" in ed.problems.text()
    assert [p.line for p in code._problems] == [line]
    ed.problems.linkActivated.emit(f"{line}:9")                              # a click goes there
    assert code.textCursor().blockNumber() == line - 1 and code.textCursor().positionInBlock() == 9
    code.revert()
    code.check_now()
    assert ed.problems.isHidden() and path.read_bytes() == b"\xef\xbb\xbf" + want.replace("\n", "\r\n").encode()


def test_a_file_changed_elsewhere_is_shown_and_edits_are_never_written_over(window, monkeypatch):
    path = write_recipes("lab.py", LAB_RECIPES)
    ed = window.edit_file(path, kind="recipes")
    code = ed.code
    cursor_after(code, "def nap(")
    path.write_text("# a line above\n" + LAB_RECIPES)                       # changed elsewhere, nothing edited
    assert spin(3, lambda: code.toPlainText().startswith("# a line above\n"))  # here: shown as it is now
    assert not code.is_dirty() and ed.disk.isHidden() and code.textCursor().blockNumber() == 28  # (same line)

    change(code, "seconds: float = 60", "seconds: float = 6")
    path.write_text(LAB_RECIPES)                                             # changed again, while edited here:
    assert spin(3, lambda: not ed.disk.isHidden())                           # said, and the edits kept
    assert ed.disk.text.text().startswith("<b>lab.py</b> changed on disk.") and code.is_dirty()
    assert "seconds: float = 6)" in code.toPlainText()
    asked = []
    monkeypatch.setattr(window, "confirm", lambda title, *a: asked.append(title) and False)
    assert not ed.save() and path.read_text() == LAB_RECIPES and code.is_dirty()  # a save asks: Cancel
    assert asked == ["Save over lab.py?"] and ed.status.text().startswith("Not saved: lab.py changed on disk")
    ed.disk.keep.click()                                                     # Keep mine: not said again...
    ed._look()
    assert ed.disk.isHidden()
    path.write_text(LAB_RECIPES + "\n")                                     # ...until it changes once more
    ed._look()
    assert not ed.disk.isHidden()
    monkeypatch.setattr(window, "confirm", lambda title, *a: asked.append(title) or True)
    assert ed.save() and asked == ["Save over lab.py?", "Save over lab.py?"]  # Save over: yours
    assert path.read_text() == "# a line above\n" + LAB_RECIPES.replace("seconds: float = 60", "seconds: float = 6")
    assert not code.is_dirty() and ed.disk.isHidden()

    change(code, "# a line above\n", "")
    path.write_text(LAB_RECIPES + "# below\n")
    assert spin(3, lambda: not ed.disk.isHidden())
    ed.disk.reload.click()                                                   # Reload: the file's version
    assert code.toPlainText() == LAB_RECIPES + "# below\n" and not code.is_dirty() and ed.disk.isHidden()
    path.unlink()                                                            # gone: said, nothing to reload
    assert spin(3, lambda: not ed.disk.isHidden()) and ed.disk.reload.isHidden()
    assert "is not on disk any more" in ed.disk.text.text()
    change(code, "# below\n", "# below, again\n")
    assert ed.save() and asked[-1] == "Write lab.py again?" and path.read_text().endswith("# below, again\n")

    view = open_recipe(window, "tune")                                       # a recipe's code box and the file's
    change(view.code, "dbm: float = 0", "dbm: float = 1")                   # window, both edited: one recipe
    change(code, '"""Sleeps until it is stopped."""', '"""Sleeps."""')     # each, both are saved
    assert ed.save() and '"""Sleeps."""' in path.read_text()
    assert spin(3, lambda: view._stamp == recipes.stamp(path)) and view.disk.isHidden() and view.code.is_dirty()
    assert view.save() and "dbm: float = 1" in path.read_text() and '"""Sleeps."""' in path.read_text()
    assert spin(3, lambda: "dbm: float = 1" in code.toPlainText()) and not code.is_dirty()
    change(view.code, "dbm: float = 1", "dbm: float = 2")                   # the same recipe: what is saved
    change(code, "dbm: float = 1", "dbm: float = 3")                        # second asks, or is refused
    assert ed.save() and "dbm: float = 3" in path.read_text()
    assert spin(3, lambda: not view.disk.isHidden()) and view.code.is_dirty()
    assert not view.save() and "dbm: float = 2" not in path.read_text()
    view.code.revert()


def test_a_new_recipe_file_is_made_and_opened_to_write_recipes_in(window, monkeypatch):
    window.show_page("recipes")
    page = window.recipes_page
    assert spin(5, lambda: not page.view.empty.isHidden())                   # none yet: the empty page offers it
    names, warned = [], []
    monkeypatch.setattr(qt.QtWidgets.QInputDialog, "getText", lambda *a, **k: (names.pop(0), True))
    monkeypatch.setattr(qt.QtWidgets.QMessageBox, "warning", lambda *a: warned.append(a[2]))
    names.append("bench_2")
    page.view.empty.new_button.click()
    path = recipes.folder() / "bench_2.py"
    assert path.read_text() == recipes._NEW_FILE + "\n\n" and warned == []   # (the folder made too)
    ed = editor_of(window, path)
    assert ed.code.textCursor().blockNumber() == ed.code.blockCount() - 1    # where the first recipe goes
    at_end(ed.code, 'def blink(times: int = 3):\n    """Blink."""\n    insthub.device("led").blink(times)\n')
    key(ed.code, Qt.Key.Key_S, CTRL)
    assert spin(5, lambda: "blink" in page.view.tiles) and page.view.empty.isHidden()
    for name, said in (("bench_2.py", "has a file bench_2.py already"), ("two words", "cannot be the name"),
                       ("_mine", "would hold no recipes"), ("time", "would hide Python's module time"),
                       ("sub/lab", "cannot be the name"), ("class", "cannot be the name")):
        names.append(name)
        page.new_button.click()                                              # (the page's own, beside the search)
        assert said in warned[-1], warned
    assert [p.name for p in recipes.folder().iterdir()] == ["bench_2.py"]


SERVED = ('# the bench: comments like this one stay\r\n[server]\r\nname = "edited"\r\n\r\n'
          '[devices.scope]\r\ndriver = "insthub.sim:SimScope"   # the scope\r\n')


def test_a_server_s_config_is_changed_as_text_then_restarted(window, monkeypatch, tmp_path):
    path = tmp_path / "edited.toml"
    path.write_bytes(SERVED.encode())
    window.start_server([sys.executable, "-m", "insthub", "serve", str(path)], "edited", cwd=tmp_path)
    try:
        assert spin(15, lambda: word(window, "device", "local:edited", "scope") == "connected")
        window.open_server("local:edited")
        page = window.server_page
        assert page.open_file.isVisible() and page.open_file.text() == "Open edited.toml as text"
        assert page.open_outside.isVisible()                                 # (and in your editor, as before)
        page.open_file.trigger()
        ed = editor_of(window, path)
        code = ed.code
        assert code.language == "toml" and ed.kind == "server" and code.toPlainText() == SERVED.replace("\r", "")
        code.setFocus()
        cursor_after(code, "# the scope")
        type_text(code, "\nla")                                              # insthub's keys, then their values
        assert "lazy" in offered(code)
        key(code, Qt.Key.Key_Tab)
        assert sorted(offered(code)) == ["false", "true"]
        type_text(code, "t")
        key(code, Qt.Key.Key_Tab)
        assert code.toPlainText().endswith("# the scope\nlazy = true\n")
        type_text(code, "\npo")                                              # its driver's arguments (a worker
        assert spin(5, lambda: key(code, Qt.Key.Key_Space, CTRL) or "points" in offered(code))    # reads them)
        key(code, Qt.Key.Key_Escape)
        type_text(code, "ints = 64\n")                                       # (Enter: a new line, never the
        key(code, Qt.Key.Key_Escape)                                         # default offered, 1000)
        assert code.toPlainText().endswith("lazy = true\npoints = 64\n\n") and ed.isVisible()
        text = code.toPlainText()                                            # the device's commands, as its
        found = ed._complete(text + 'dangerous = ["', len(text) + 14, True)  # server described them
        assert "set_timebase" in [i.text for i in found[1]]
        change(code, "points = 64\n\n", "points = 64\n")

        change(code, 'name = "edited"', 'name = "edited"\nnmae = "x"')     # what is wrong: said
        code.check_now()
        assert "nmae: not one of name, tcp, ipc" in ed.problems.text()
        change(code, '\nnmae = "x"', "")
        code.check_now()
        assert ed.problems.isHidden()

        restarts, asked = [], []
        monkeypatch.setattr(window, "restart_server", lambda s, **k: restarts.append((s.key, k)))
        monkeypatch.setattr(window, "confirm", lambda title, *a: asked.append(title) or True)
        key(code, Qt.Key.Key_S, CTRL)                                        # saved: its comments and \r\n kept,
        assert path.read_bytes() == SERVED.replace("# the scope\r\n", "# the scope\r\nlazy = true\r\n"  # then a
                                                   "points = 64\r\n").encode()  # restart is offered
        assert asked == ["Restart edited?"] and restarts == [("local:edited", {"after": "saved edited.toml"})]
        monkeypatch.setattr(window, "confirm", lambda title, *a: asked.append(title) and False)
        change(code, "points = 64", "points = 32")
        assert ed.save() and restarts == [("local:edited", {"after": "saved edited.toml"})]  # (not now)
        assert ed.status.text() == "Saved edited.toml; restart edited to use it"
        for broken in ("points = 32\n[devices.scope", 'points = 32\n[server]\nnmae = "x"'):  # saved, but not
            asked.clear()                                                                # TOML, or a key config
            change(code, "points = 32", broken)
            assert ed.save() and asked == [] and len(restarts) == 1                      # refuses: no restart
            assert ed.status.text().startswith("Saved edited.toml, but line ") and ed.status.text().endswith(
                ": not restarted, as edited could not start from it") and ed.status.property("role") == "error"
            change(code, broken, "points = 32")
            assert ed.save()
    finally:
        for proc in window._spawned:
            proc.process.terminate()
            proc.process.wait(10)

    script = tmp_path / "bench.py"                                           # a server that is a script: Python
    script.write_text("import insthub\n")
    assert window.edit_file(script, kind="server").code.language == "python"


def test_devices_toml_is_changed_in_a_window_of_its_own(window, monkeypatch):
    window.show_page("settings")
    row = window.settings_page.paths["devices"].parentWidget()
    edit = next(b for b in row.findChildren(qt.QtWidgets.QPushButton) if b.text() == "Edit")
    path = registry.devices_file()
    assert not path.exists()
    edit.click()                                                             # made if missing, then opened
    ed = editor_of(window, path)
    assert ed.kind == "devices" and ed.code.language == "toml" and ed.code.toPlainText().startswith("# Devices on")
    at_end(ed.code, '\n[devices]\nawg = "tcp://192.168.1.20:8701"\nbad = 5\n')
    ed.code.check_now()
    assert "bad: should be an address in quotes" in ed.problems.text()
    text = "[devices]\nx = "
    assert '"tcp://"' in [i.text for i in ed._complete(text, len(text), True)[1]]
    change(ed.code, "bad = 5\n", "")
    refreshed = []
    monkeypatch.setattr(window, "refresh", lambda: refreshed.append(True))
    assert ed.save() and registry.static_devices() == {"awg": "tcp://192.168.1.20:8701"} and refreshed


def test_a_file_s_window_asks_before_its_edits_are_left(window, monkeypatch):
    path = write_recipes("lab.py", LAB_RECIPES)
    asked, answer = [], ["cancel"]
    monkeypatch.setattr(window, "_unsaved_choice",
                        lambda boxes, why: asked.append((why, [b.accessibleName() for b in boxes])) or answer[0])
    window.edit_file(path, kind="recipes").close()                           # nothing to ask
    assert asked == [] and window.file_editors == {}
    ed = window.edit_file(path, kind="recipes")
    change(ed.code, "dbm: float = 0", "dbm: float = 3")
    window.quit()                                                            # Cancel: each stays as it is
    ed.close()
    assert asked == [("quit", ["lab.py"]), ("close it", ["lab.py"])] and not window._closed
    assert ed.isVisible() and ed.code.is_dirty() and editor_of(window, path) is ed
    answer[0] = "discard"                                                    # Discard: closed, the file as it was
    ed.close()
    assert window.file_editors == {} and path.read_text() == LAB_RECIPES
    ed = window.edit_file(path, kind="recipes")
    change(ed.code, "dbm: float = 0", "dbm: float = 3")
    told = []                                                                # (a file that cannot be read: said)
    monkeypatch.setattr(window, "confirm", lambda title, text, *a: told.append(text) and False)
    assert window.edit_file(recipes.folder() / "missing.py") is None and told[0].startswith("Cannot open")
    answer[0] = "save"                                                       # Save: written, then it quits
    window.quit()
    assert window._closed and path.read_text() == LAB_RECIPES.replace("dbm: float = 0", "dbm: float = 3")


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root may write any file")
def test_a_file_that_is_not_yours_to_change_is_only_shown(window):
    path = write_recipes("lab.py", LAB_RECIPES)
    path.chmod(0o444)
    try:
        ed = window.edit_file(path, kind="recipes")
        assert ed.code.isReadOnly() and ed.save_button.isHidden() and not ed.header.badge.isHidden()
        assert ed.header.badge.toolTip().endswith("lab.py is read-only for you")
        type_text(ed.code, "x")
        key(ed.code, Qt.Key.Key_S, CTRL)
        assert not ed.code.is_dirty() and window.unsaved() == [] and path.read_text() == LAB_RECIPES
    finally:
        path.chmod(0o644)


def test_previews_show_the_last_frame_without_subscribing(window, monkeypatch):
    window.show()                                                            # previews are fetched while shown
    with insthub.Server("t", [sim.SimScope(), sim.SimCamera(), sim.Loopback()], tcp=0) as server:
        scope = server.device("scope").subscribe("ch1")                     # somebody watches: frames flow
        camera = server.device("camera").subscribe("image")
        def tile(name):
            return window.devices_page.tiles.get(("local:t", name))

        def kind(name):
            tile = window.devices_page.tiles.get(("local:t", name))
            return tile.view.preview.kind if tile is not None and tile.view.preview is not None else None

        assert spin(8, lambda: kind("scope") == "trace" and kind("camera") == "image")
        trace = tile("scope").view.preview
        assert len(trace.data) == 1 and trace.data[0].shape == (320,) and trace.unit == "V"
        image = tile("camera").view.preview.data
        assert max(image.width(), image.height()) <= inventory.PREVIEW_PIXELS
        assert spin(3, lambda: tile("scope").view.caption.startswith("ch1"))
        assert server.devices["scope"].subscribers("ch1") == 1             # ours only: the window took none
        assert kind("loopback") is None and tile("loopback").view.message  # nothing published

        window.open_device("local:t", "scope")
        assert spin(3, lambda: not window.device_page.preview_box.isHidden())
        assert "float32[1000]" in window.device_page.preview_caption.text()
        s, page = window.servers["local:t"], window.device_page
        ch2 = server.device("scope").subscribe("ch2")
        assert spin(5, lambda: s.device("scope")["streams"]["ch2"]["time"] is not None)
        menu = qt.QtWidgets.QMenu()
        window.add_preview_choices(menu, s, "scope")                        # what a right-click on it offers
        choices = {a.text().partition("\t")[0]: a for a in menu.actions() if a.text()}
        assert list(choices) == ["Automatic", "ch1", "ch2"] and choices["Automatic"].isChecked()
        choices["ch2"].trigger()
        assert spin(3, lambda: page.preview_caption.text().startswith("ch2"))
        assert window.preview_choice("scope") == "ch2"                      # remembered, for its tile too
        window.show_page("devices")
        assert spin(3, lambda: tile("scope").view.preview.stream == "ch2")
        window.choose_preview(s, "scope", None)                             # automatic: both are live, so
        spin(0.5)
        assert tile("scope").view.preview.stream == "ch2"                   # it keeps the one it shows ...
        monkeypatch.setattr(inventory, "STALE", 0.5)
        ch2.close()
        assert spin(3, lambda: tile("scope").view.preview.stream == "ch1")  # ... until it is not live
        monkeypatch.setattr(pages, "STALE", 0.3)
        scope.close()
        assert spin(5, lambda: tile("scope").view.stale)        # no new frames: drawn faded
        assert "ago" in tile("scope").view.caption
        window.settings.setValue("previews", False)
        assert spin(3, lambda: kind("scope") is None and tile("scope").view.figures)
        camera.close()


def test_preview_stream_prefers_the_chosen_one_then_a_live_one():
    d = {"streams": {"state": {"time": 99}, "a": {"time": 1}, "b": {"time": None}, "c": {"time": 98},
                     "d": {"time": 97}}}
    pick = lambda chosen=None, current=None: inventory.preview_stream(d, chosen, current, now=100.0)
    assert pick() == "c"                                            # a is not live, c and d are: the first
    assert pick(current="d") == "d" and pick(current="a") == "c"    # the one shown is kept while it is live
    assert pick("a") == "a"                                         # chosen: even when it is not live
    assert pick("b") == "c" and pick("gone") == "c" and pick("state") == "c"  # nothing yet, none, not one
    stale = {"streams": {n: dict(st, time=st["time"] and 1) for n, st in d["streams"].items()}}
    assert inventory.preview_stream(stale, now=100.0) == "a"        # none live: the first that published
    assert inventory.preview_stream(stale, current="d", now=100.0) == "d"
    assert inventory.preview_stream({"streams": {"b": {"time": None}}}) is None


def test_shrink_makes_frames_small():
    kind, data, unit = inventory.shrink(np.sin(np.linspace(0, 20, 100_000)), {"unit": "V"})
    assert kind == "trace" and data[0].shape == (2 * inventory.PREVIEW_POINTS,) and unit == "V"
    assert data[0].max() == pytest.approx(1, abs=1e-3) and data[0].min() == pytest.approx(-1, abs=1e-3)
    kind, data, _ = inventory.shrink(np.arange(2000 * 3000, dtype=np.uint16).reshape(2000, 3000), {})
    assert kind == "image" and data.dtype == np.uint8 and max(data.shape) <= inventory.PREVIEW_PIXELS
    assert inventory.shrink({"a": np.zeros(10), "b": np.ones(10), "t": 3}, {})[0] == "trace"
    assert inventory.shrink(np.float64(2.5), {"unit": "mW"}) == ("number", 2.5, "mW")
    assert inventory.shrink("hello", {}) == ("text", "hello", "")
    assert inventory.shrink(np.full(50, np.nan), {})[0] == "trace"                # no crash on NaN
    assert inventory.elements("uint16[480x640]") == 307200 and inventory.elements("float") == 0


def test_search_filters_the_tiles(window):
    with insthub.Server("t", [sim.SimScope(), sim.Loopback()]):
        page = window.devices_page
        assert spin(5, lambda: word(window, "device", "local:t", "scope") == word(window, "device", "local:t",
                                                                                   "loopback") == "connected")
        page.search.setText("LOOP")
        assert page.tiles["local:t", "scope"].isHidden() and not page.tiles["local:t", "loopback"].isHidden()
        page.search.setText("simscope")                                      # its class counts too
        assert not page.tiles["local:t", "scope"].isHidden() and page.tiles["local:t", "loopback"].isHidden()
        page.search.setText("nothing like it")
        assert page.sections["local:t"].isHidden() and "No device matches" in page.nothing.text()
        page.search.clear()
        assert not page.sections["local:t"].isHidden() and page.nothing.isHidden()


def test_other_programs_and_stopping_a_server(window, spawned, monkeypatch):
    spawned.start()
    watcher = subprocess.Popen([sys.executable, "-m", "insthub", "watch", "scope", "ch1"], env=os.environ.copy(),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert spin(10, lambda: word(window, "device", "local:child", "scope") == "connected")
        window.open_device("local:child", "scope")
        if sys.platform.startswith("linux"):                                 # programs are named from /proc
            assert spin(10, lambda: "insthub watch scope ch1 (ch1)" in window.device_page.watchers.text())
        window.open_server("local:child")
        assert spin(3, lambda: window.server_page.clients.rowCount() == 1)
        assert window.server_page.clients.item(0, 3).text() == "scope/ch1"
        assert not window.server_page.stop.isHidden()
        asked = []
        monkeypatch.setattr(window, "confirm", lambda *a: asked.append(a) or True)
        window.server_page.stop.click()
        spawned.proc.wait(10)
        assert asked and spawned.proc.returncode == 0                        # a clean shutdown, asked over
        assert b"server 'child' stops: asked by " in spawned.proc.stderr.read()  # its connection (not SIGTERM)
        assert spin(5, lambda: "local:child" not in window.servers)
    finally:
        watcher.terminate()
        watcher.wait(5)


def test_services_and_remote_devices(monkeypatch, tmp_path):
    (tmp_path / "devices.toml").write_text('[devices]\nawg = "tcp://127.0.0.1:1"\n\n[servers]\nrig = "tcp://127.0.0.1:2"\n')
    monkeypatch.setenv("INSTHUB_DEVICES", str(tmp_path / "devices.toml"))
    unit = {"enabled": True, "command": '"python" "-m" "insthub" "serve" "t.toml"', "unit": "u"}
    monkeypatch.setattr(service, "units", lambda: [
        {**unit, "name": "t", "state": "active", "sub": "running", "pid": os.getpid(), "restarts": 2},
        {**unit, "name": "lab", "state": "failed", "sub": "failed", "pid": None, "restarts": 5,
         "result": "start-limit-hit"}])
    calls = []
    for action in ("start", "stop", "restart", "remove"):
        monkeypatch.setattr(service, action, lambda name, action=action: calls.append((action, name)))
    qt.application()
    with insthub.Server("t", [sim.Loopback()]):
        window = manager.Manager(refresh_ms=150)
        monkeypatch.setattr(window, "confirm", lambda *a: True)
        try:
            assert spin(5, lambda: word(window, "server", "service:lab") == "failed"
                        and word(window, "server", "remote:tcp://127.0.0.1:1") == "unreachable"
                        and word(window, "device", "local:t", "loopback") == "connected")
            assert word(window, "device", "remote:tcp://127.0.0.1:1", "awg") == "unknown"
            assert spin(5, lambda: word(window, "server", "remote:tcp://127.0.0.1:2") == "unreachable")  # [servers]
            awg = pages.device_view(window.servers["remote:tcp://127.0.0.1:1"], "awg")
            assert awg.message.startswith("Its server does not answer")
            assert window.servers["local:t"].service["name"] == "t"          # matched by pid
            assert window.add_service.isEnabled()
            lab = window.devices_page.sections["service:lab"]
            assert spin(3, lambda: not lab.start.isHidden() and "Logs shows why" in lab.note.text())
            assert "(restarted 5 times, gave up: too many restarts)" in lab.note.text()
            assert window.sidebar.nav["servers"].count() == "4"

            window.open_server("local:t")
            page = window.server_page
            assert "insthub-t · active · restarted 2 times" in page.service.text() and page.login.isChecked()
            assert page.start.isHidden() and not page.restart.isHidden()
            page.restart.click()
            page.stop.click()                                                 # a service is stopped by systemd
            window.open_server("service:lab")
            assert "Logs shows why" in page.state.text() and not page.start.isHidden()
            page.start.click()
            assert spin(5, lambda: len(calls) == 3)
            assert calls == [("restart", "t"), ("stop", "t"), ("start", "lab")]

            window.open_server("remote:tcp://127.0.0.1:2")
            assert not page.forget.isVisible()                               # [servers]: nothing it may remove
            window.open_server("remote:tcp://127.0.0.1:1")
            assert "Does not answer" in page.state.text() and "devices.toml" in page.header.subtitle.text()
            assert page.forget.isVisible() and page.stop.isHidden()          # (nothing there to ask)
            window.forget_remote(window.servers["remote:tcp://127.0.0.1:1"])  # Remove from devices.toml
            assert spin(5, lambda: "remote:tcp://127.0.0.1:1" not in window.servers)
            assert registry.static_devices() == {}
        finally:
            window.close()
            spin(0.1)


def test_a_server_on_another_computer_is_stopped_from_here(window, far, monkeypatch):
    registry.devices_file().write_text(f'[servers]\nlabpc = "{far}"\n')
    key = f"remote:{far}"
    assert spin(10, lambda: word(window, "server", key) == "running")
    shown = []
    monkeypatch.setattr(qt.QtWidgets.QMenu, "exec", lambda self, *a: shown.extend(a.text() for a in self.actions()))
    info = window.servers[key].probe["info"]
    features, info["features"] = info["features"], [f for f in info["features"] if f != "stop"]
    window.server_menu(key, None)
    window.open_server(key)
    page = window.server_page
    assert "Stop" not in shown and page.stop.isHidden()                 # an older insthub there: nothing to ask
    info["features"], shown[:] = features, []
    window.server_menu(key, None)
    window.render()
    assert "Stop" in shown and not page.stop.isHidden()                 # any program may stop a server
    asked = []
    monkeypatch.setattr(window, "confirm", lambda title, text, action: asked.append(text) or True)
    page.stop.click()
    assert f"Stop the server “far” on another computer ({far})?" in asked[0]
    assert "Nothing on this computer can start it again." in asked[0]
    assert spin(10, lambda: word(window, "server", key) == "unreachable")
    assert page.stop.isHidden()


def test_a_server_here_that_devices_toml_names_by_another_address_has_one_card(window):
    with insthub.Server("lan", [sim.Loopback()], tcp=0) as srv:
        key = f"remote:tcp://localhost:{srv.addresses[-1].rpartition(':')[2]}"   # an address it does not announce
        registry.devices_file().write_text(f'[servers]\nlabpc = "{key[7:]}"\n')
        assert spin(5, lambda: word(window, "device", "local:lan", "loopback") == "connected"
                    and key[7:] in window._here and key not in window.servers)       # it was asked, and is ours
        assert not spin(1, lambda: key in window.servers)                            # not shown again by a scan
        assert [k for k in window.servers if k.startswith("remote:")] == []


class Flaky(insthub.Device):
    """Connected until its cable is pulled; then it stays down."""

    reconnect_interval = 60.0

    def open(self):
        if getattr(self, "broken", False):
            raise OSError("cable pulled")

    @insthub.command
    def pull_cable(self):
        self.broken = True
        raise OSError("cable pulled")          # a link error: the session is dropped


def test_tray_keeps_watching_and_tells_when_something_breaks(tray_window, monkeypatch):
    window, told = tray_window, tray_window.told
    monkeypatch.setattr(manager, "HIDDEN_REFRESH_MS", 200)
    with insthub.Server("t", [Flaky("flaky")]) as server:
        window.show()
        assert spin(5, lambda: word(window, "device", "local:t", "flaky") == "connected")
        menu = [a.text() for a in window.tray.menu.actions()]
        assert "t: running · 1 device" in menu and "Quit (servers keep running)" in menu
        assert window.tray.toolTip().startswith("insthub: 1 server, 1 device")

        window.close()                                                   # to the tray, not gone
        assert not window.isVisible() and not window._closed
        assert told and told[0][0] == "insthub is still here"
        window.close()
        assert len(told) == 1                                            # said once only

        with pytest.raises(OSError):
            server.device("flaky").pull_cable()
        assert spin(5, lambda: len(told) == 2)                           # noticed while hidden
        assert told[1] == ("flaky on t: not connected", "Not connected: OSError: cable pulled")
        assert "flaky on t: not connected" in window.tray.toolTip()
        window.tray.messageClicked.emit()                                # clicking it shows the device
        assert window.isVisible() and window._detail == ("device", "local:t", "flaky")
        assert window.sidebar.nav["devices"]._alert and "1 not connected" in window.sidebar.summary.text()
        assert pages.device_view(window.servers["local:t"], "flaky").message == "Not connected: OSError: cable pulled"

        login = next(a for a in window.tray.menu.actions() if a.text().startswith("Start at login"))
        login.trigger()
        assert launcher.autostart()
        if sys.platform.startswith("linux"):
            assert '"gui" "--tray"' in launcher.autostart_path().read_text()
        login.trigger()
        assert not launcher.autostart()
        notify = next(a for a in window.tray.menu.actions() if a.text().startswith("Notify me"))
        notify.trigger()
        assert window.tray.notify is False
        window.show_page("settings")
        assert not window.settings_page.notify.isChecked()               # the same setting as the tray's

        window.quit()
        assert window._closed and not window.tray.isVisible()


def test_tray_icon_is_a_status_light():
    qt.application()

    def pixel(status, x, y):
        return qt.QtGui.QColor(systray._tray_icon(status).pixmap(32, 32).toImage().pixel(x, y))

    assert pixel(None, 16, 16).lightness() > 200                         # the hub: white, like the top bar's icons
    assert pixel("good", 25, 25).name() == "#33d17a" and pixel("bad", 25, 25).name() == "#ed333b"
    assert pixel(None, 25, 25).lightness() > 200                         # no light: an ordinary node


def test_the_tray_menu_changes_its_items_and_never_makes_them_anew(tray_window, monkeypatch):
    """GNOME's tray extension keeps a copy of the tray menu, and its click names an item by the number
    Qt gave it.  The menu was made anew as a server changed, its items numbered anew, and a click in a
    copy not yet updated named an item gone: Quit did nothing.  Its items stay, changed or hidden."""
    window, tray = tray_window, tray_window.tray
    shown = []
    monkeypatch.setattr(window, "bring_up", lambda select=None: shown.append(select))
    made = tray.menu.actions()
    quit_item = made[-1]

    def listed():
        return [a.text() for a in tray.menu.actions() if a.isVisible() and not a.isSeparator()]

    def stayed():
        return all(any(a is b for b in tray.menu.actions()) for a in made)

    tray._show((("local:a", "a", "good", "running", 1), ("local:b", "b", "bad", "not answering", None)),
               ["Claude Code on a"])
    assert listed()[:4] == ["Show insthub", "a: running · 1 device", "b: not answering", "Claude Code on a"]
    assert stayed() and tray.menu.actions()[-1] is quit_item
    tray._show((("local:a", "a", "good", "running", 2),), [])
    assert listed()[:3] == ["Show insthub", "a: running · 2 devices", "Notify me when something breaks"]
    assert stayed() and tray.menu.actions()[-1] is quit_item
    tray._servers[1].trigger()                                           # b, in a copy older than its going
    tray._servers[0].trigger()
    assert shown == [None, ("server", "local:a")]
    tray._show((), [])
    assert listed()[:2] == ["Show insthub", "No server is running"]

    window.settings.setValue("notify", False)                            # on the Settings page
    tray.refresh([], [], [])
    assert not tray._notify.isChecked() and window.settings.value("notify", type=bool) is False


class Agent:
    """`insthub mcp` started the way an agent starts it, asked to list the devices."""

    def __init__(self):
        self.proc = subprocess.Popen([sys.executable, "-m", "insthub", "mcp"], env=os.environ.copy(), text=True,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def ask(self, mid, method, params=None):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})
                              + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def list_devices(self):
        self.ask(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "test", "version": "0"}})
        return self.ask(2, "tools/call", {"name": "list_devices", "arguments": {}})

    def stop(self):
        self.proc.stdin.close()
        self.proc.wait(10)
        self.proc.stdout.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="programs are named from /proc")
def test_ai_agents_are_shown_and_announced(tray_window):
    window, told = tray_window, tray_window.told
    assert inventory.agent_name(["/home/u/.local/bin/claude", "--output-format", "stream-json"]) == "Claude Code"
    assert inventory.agent_name(["/usr/bin/python3", "my_agent.py"]) == "my_agent.py"
    assert inventory.agent_name([]) == "unknown"
    with insthub.Server("t", [sim.Loopback()]):
        agent = Agent()
        try:
            assert spin(5, lambda: word(window, "device", "local:t", "loopback") == "connected")
            assert not window.agents()
            assert "loopback" in agent.list_devices()["result"]["content"][0]["text"]
            assert spin(5, lambda: window.agents())
            (pid, (name, servers)), = window.agents().items()
            assert pid == agent.proc.pid and name.startswith("AI agent (pytest") and servers == ["t"]
            assert inventory.program_name(agent.proc.pid) == name
            assert "1 AI agent connected" in window.sidebar.summary.text() and window.sidebar.nav["agents"].count() == "1"
            assert spin(3, lambda: told)
            assert told == [("An AI agent is using the instruments", f"{name} connected to t.")]
            assert f"{name} on t" in window.tray.toolTip()
            assert f"{name} on t" in [a.text() for a in window.tray.menu.actions()]
            window.open_server("local:t")
            assert spin(3, lambda: window.server_page.clients.rowCount() == 1)
            assert window.server_page.clients.item(0, 0).text() == name
            agent.stop()
            assert spin(5, lambda: not window.agents())                  # gone when it leaves
        finally:
            if agent.proc.poll() is None:
                agent.stop()


def test_agents_page_sets_up_claude_code(window, monkeypatch):
    real_which = shutil.which
    installed = {"yes": True}
    monkeypatch.setattr(pages.shutil, "which",
                        lambda name: ("/usr/bin/claude" if installed["yes"] else None) if name == "claude"
                        else real_which(name))
    registered, calls = set(), []

    def claude(*args):
        calls.append(args)
        if args[:2] == ("mcp", "get"):
            code = 0 if args[2] in registered else 1
        elif args[:2] == ("mcp", "add"):
            registered.add(args[4])
            code = 0
        else:
            registered.discard(args[4])
            code = 0
        return subprocess.CompletedProcess(("claude", *args), code, "", "")

    monkeypatch.setattr(pages, "_claude", claude)
    window.show_page("agents")
    page = window.agents_page
    assert window.pages.currentWidget() is page
    assert spin(3, lambda: page.status.text() == "not set up yet")
    assert not page.setup.isHidden() and page.remove.isHidden()
    page.setup.click()
    assert spin(3, lambda: "set up, for all your projects" in page.status.text())
    add = next(c for c in calls if c[:2] == ("mcp", "add"))
    assert add[:6] == ("mcp", "add", "--scope", "user", "insthub", "--") and add[-1] == "mcp"
    assert add[6:] == tuple(inventory.mcp_command())
    page.remove.click()
    assert spin(3, lambda: page.status.text() == "not set up yet")
    assert "No agent is connected" in page.connected.text()
    installed["yes"] = False
    page.check()
    assert "Not installed here" in page.status.text() and page.setup.isHidden()


def test_new_server_writes_its_config_and_starts_it(window, monkeypatch, tmp_path):
    monkeypatch.setattr(forms, "servers_folder", lambda: tmp_path / "servers")
    started = []
    monkeypatch.setattr(window, "start_server", lambda command, name, cwd=None: started.append((command, name)) or True)
    dialog = forms.ServerDialog(window)
    assert dialog.dev_name.text() == "scope" and set(dialog._arg_edits) == {"points", "latency"}
    assert dialog._arg_edits["points"].placeholderText() == "1000"           # the driver's default
    dialog.name.setText("bench")
    dialog._arg_edits["points"].setText("500")
    dialog._arg_edits["points"].textEdited.emit("500")
    dialog._add()
    _choose(dialog, "loopback")                                              # one insthub's own extension offers
    assert dialog.dev_name.text() == "loopback"                              # named after it
    dialog.reach.setCurrentIndex(dialog.reach.findData(forms.NETWORK))
    dialog.port.setValue(8799)
    assert '[devices.loopback]\ndriver = "insthub.sim:Loopback"\nextension = "insthub-sim"' in \
        dialog.preview.toPlainText()
    dialog.dev_name.setText("scope")                                         # two of the same name: refused
    dialog.dev_name.textEdited.emit("scope")
    assert "same name" in dialog.problem.text() and not dialog.create.isEnabled()
    dialog.dev_name.setText("echo")
    dialog.dev_name.textEdited.emit("echo")
    assert dialog.create.isEnabled()
    dialog.then.setCurrentIndex(dialog.then.findData(dialog.SAVE))
    assert dialog.with_window.isHidden()                                     # (only for a server started now)
    dialog.then.setCurrentIndex(dialog.then.findData(dialog.ONCE))
    assert not dialog.with_window.isHidden() and not dialog.with_window.isChecked()
    dialog.with_window.click()                                               # whenever the window opens, too
    dialog.create.click()
    path = tmp_path / "servers" / "bench.toml"
    kwargs, devices = config.load(path)
    assert kwargs == {"name": "bench", "tcp": "0.0.0.0:8799"} and [d.name for d in devices] == ["scope", "echo"]
    assert devices[0].points == 500
    assert started == [([sys.executable, "-m", "insthub", "serve", str(path)], "bench")]
    assert spin(3, lambda: inventory.autostart_servers() == {"bench": {"file": str(path), "python": sys.executable}})

    monkeypatch.setattr(window, "start_server", lambda command, name, cwd=None: False)   # (it cannot be started)
    dialog = forms.ServerDialog(window)
    dialog.name.setText("rig")
    dialog.then.setCurrentIndex(dialog.then.findData(dialog.ONCE))
    dialog.with_window.click()
    dialog.create.click()
    assert (tmp_path / "servers" / "rig.toml").is_file()
    assert not spin(0.5, lambda: "rig" in inventory.autostart_servers())   # not listed either


def test_new_server_offers_the_devices_of_extensions(window, monkeypatch, tmp_path):
    folder = tmp_path / "hp"
    (folder / ".venv" / "bin").mkdir(parents=True)
    (folder / ".venv" / "bin" / "python").write_text("")
    (folder / "hpdrv.py").write_text("class Analyzer:\n    def __init__(self, pad=1, sim=False):\n        pass\n")
    (folder / "insthub-extension.toml").write_text(
        '[extension]\nid = "hp8562a"\ntitle = "HP 8562A"\n\n[devices.analyzer-sim]\ndriver = "hpdrv:Analyzer"\n'
        'doc = "a simulated analyzer"\nsim = true\nexclude = ["write"]\n')
    monkeypatch.setenv("INSTHUB_EXTENSIONS", str(folder))
    dialog = forms.ServerDialog(window)
    shown = lambda: [dialog.offers.item(r).text() for r in range(dialog.offers.rowCount())]
    assert shown()[0] == "Simulated instruments: a simulated two-channel oscilloscope"  # insthub's own, at once
    assert spin(3, lambda: "HP 8562A: a simulated analyzer" in shown())  # the others once found
    assert dialog.driver.currentText() == "insthub.sim:SimScope"  # what the field held stays
    dialog._add()
    _choose(dialog, "analyzer-sim")
    assert dialog.dev_name.text() == "analyzer-sim" and dialog.driver.currentText() == "hpdrv:Analyzer"
    assert dialog.dev_folder.text() == str(folder) and dialog.python.text() == str(folder / ".venv/bin/python")
    assert dialog._arg_edits["sim"].isReadOnly() and not dialog._arg_edits["pad"].isReadOnly()  # given: as is
    table = tomllib.loads(dialog.preview.toPlainText())["devices"]["analyzer-sim"]
    assert table == {"driver": "hpdrv:Analyzer", "path": str(folder), "extension": "hp8562a", "sim": True,
                     "exclude": ["write"]}


def _extension(folder, ext_id, offers, python=".venv/bin/python"):
    """An extension's folder: a Python of its own (a stand-in), a driver module, and a manifest that offers
    each of `offers` (name -> more lines of its table) with that one driver."""
    (folder / python).parent.mkdir(parents=True)
    (folder / python).write_text("")
    (folder / f"drv_{ext_id}.py").write_text("class D:\n    def __init__(self, pad=1, sim=False):\n        pass\n")
    declared = "" if python == ".venv/bin/python" else f'python = "{python}"\n'
    (folder / "insthub-extension.toml").write_text(f'[extension]\nid = "{ext_id}"\ntitle = "{ext_id.upper()}"\n'
                                                   f'{declared}' + "".join(
        f'\n[devices.{name}]\ndriver = "drv_{ext_id}:D"\ndoc = "{name} of {ext_id}"\n{more}' for name, more in offers.items()))
    return folder


def test_a_device_chosen_from_the_list_is_named_after_it_until_it_is_another(window, monkeypatch, tmp_path):
    hp = _extension(tmp_path / "hp", "hp", {"spectrum": "pad = 18\n", "spectrum-sim": "sim = true\n"})  # one driver
    monkeypatch.setenv("INSTHUB_EXTENSIONS", str(hp))
    dialog = forms.ServerDialog(window)
    assert spin(3, lambda: any(dialog.offers.item(r).data(forms._OFFER)[0].id == "hp"
                               for r in range(dialog.offers.rowCount())))
    devices = lambda: tomllib.loads(dialog.preview.toPlainText())["devices"]
    _choose(dialog, "spectrum")                                       # the first device, named by the dialog too
    assert dialog.dev_name.text() == "spectrum"
    _choose(dialog, "scope")
    assert dialog.dev_name.text() == "scope" and devices()["scope"] == {"driver": "insthub.sim:SimScope",
                                                                         "extension": "insthub-sim"}
    dialog._add()
    _choose(dialog, "spectrum-sim")                                   # the field gets the driver first: two offer it
    assert dialog.dev_name.text() == "spectrum-sim"
    assert devices()["spectrum-sim"] == {"driver": "drv_hp:D", "path": str(hp), "extension": "hp", "sim": True}
    _choose(dialog, "spectrum")                                       # the name was the dialog's: chosen again
    assert devices()["spectrum"] == {"driver": "drv_hp:D", "path": str(hp), "extension": "hp", "pad": 18}
    _type(dialog.dev_name, "rf")                                      # a name of its own stays
    _choose(dialog, "spectrum-sim")
    assert dialog.dev_name.text() == "rf"
    dialog.extra.setPlainText(dialog.extra.toPlainText() + "\nbaud = 9600")
    dialog.driver.setEditText("mydrv:Other")                          # another driver: no longer the extension's
    assert devices()["rf"] == {"driver": "mydrv:Other", "path": str(hp), "baud": 9600}  # what you wrote stays


def test_a_new_server_runs_in_its_devices_python_and_says_what_does_not_fit(window, monkeypatch, tmp_path):
    a, b = _extension(tmp_path / "a", "aaa", {"aaadev": ""}), _extension(tmp_path / "b", "bbb", {"bbbdev": ""})
    py_a, py_b = str(a / ".venv/bin/python"), str(b / ".venv/bin/python")
    monkeypatch.setenv("INSTHUB_EXTENSIONS", os.pathsep.join([str(a), str(b)]))
    dialog = forms.ServerDialog(window)
    assert spin(3, lambda: dialog.offers.offer("drv_bbb:D") is not None)
    dialog._add()
    _choose(dialog, "aaadev")
    assert dialog.python.text() == py_a and dialog.driver_note.isHidden()
    dialog._add()
    _choose(dialog, "bbbdev")
    assert dialog.python.text() == py_a                               # a server runs in one Python ...
    note = dialog.driver_note.text()                                  # ... and the device it does not suit says so
    assert not dialog.driver_note.isHidden() and "Its extension, BBB, runs in " + py_b in note
    assert f"the server runs in {py_a}, which aaadev needs" in note and "separate servers" in note
    dialog.list.setCurrentRow(1)
    assert dialog.driver_note.isHidden()                              # aaadev: in its Python
    dialog._remove()
    assert dialog.python.text() == py_b and dialog.driver_note.isHidden()  # bbbdev's, now that it alone needs one
    _type(dialog.python, "/opt/py/bin/python")                        # chosen by hand: it stays
    dialog._add()
    _choose(dialog, "aaadev")
    assert dialog.python.text() == "/opt/py/bin/python"
    assert "but the server is to run in /opt/py/bin/python" in dialog.driver_note.text()


def test_adding_an_extension_s_device_says_when_its_server_runs_another_python(window, monkeypatch, tmp_path):
    a = _extension(tmp_path / "a", "aaa", {"aaadev": ""}, python="py/python3")  # named in its manifest
    monkeypatch.setenv("INSTHUB_EXTENSIONS", str(a))
    path = tmp_path / "rig.toml"
    path.write_text('[devices.echo]\ndriver = "insthub.sim:Loopback"\n')
    monkeypatch.setattr(service, "units", lambda: [{"name": "rig", "state": "inactive", "sub": "dead", "pid": None,
                                                    "enabled": False, "unit": "u",
                                                    "command": f'"/srv/py/bin/python" "-m" "insthub" "serve" "{path}"'}])
    assert spin(5, lambda: "service:rig" in window.servers)
    dialog = forms.ServerDialog(window, path, server=window.servers["service:rig"], add=True)
    assert spin(3, lambda: dialog.offers.offer("drv_aaa:D") is not None)
    _choose(dialog, "aaadev")
    note = dialog.driver_note.text()
    assert f"Its extension, AAA, runs in {a / 'py' / 'python3'}, but rig runs in /srv/py/bin/python" in note


def menu_of(window, monkeypatch, key, name) -> list[str]:
    """What a right-click on a device's tile offers."""
    shown = []
    monkeypatch.setattr(qt.QtWidgets.QMenu, "exec", lambda self, *a: shown.extend(a.text() for a in self.actions()))
    window.device_menu(key, name, None)
    return shown


def test_a_device_opens_the_uis_of_its_extension(window, monkeypatch):
    """Open runs a UI of the device's extension as a program of its own, with the extension's Python
    (insthub's own panel for its scope: this Python); the window imports none of it."""
    monkeypatch.delitem(sys.modules, "insthub.sim_ui", raising=False)   # (an earlier test may have imported it)
    monkeypatch.delattr(insthub, "sim_ui", raising=False)
    with insthub.Server("t", [sim.SimScope(), sim.SimSynth()]) as server:
        assert spin(5, lambda: word(window, "device", "local:t", "scope") == "connected")
        assert spin(5, lambda: "Open Scope panel" in menu_of(window, monkeypatch, "local:t", "scope"))
        assert not any(text.startswith("Open ") for text in menu_of(window, monkeypatch, "local:t", "synth"))
        window.open_device("local:t", "synth")
        page = window.device_page
        assert spin(5, lambda: window.device_uis(window.servers["local:t"], "synth") == (
            extensions.load(extensions.OWN, "insthub"), [], None))         # found out: the scope's UI only
        assert page.ui_buttons.count() == 0
        window.open_device("local:t", "scope")
        assert spin(5, lambda: page.ui_buttons.count() == 1)
        button = page.ui_buttons.itemAt(0).widget()
        assert button.text() == "Open Scope panel" and button.isEnabled() and sys.executable in button.toolTip()
        button.click()
        panel, = (p for p in window._spawned if p.title == "Scope panel for scope")
        try:                                                             # it watches the scope, from its program
            assert spin(20, lambda: server.devices["scope"].subscribers("ch1") > 0), panel.log.read_text()
            assert panel.process.args[1:4] == ["-m", "insthub", "-a"] and "panel" in panel.process.args
        finally:
            panel.process.terminate()
            panel.process.wait(10)
    assert "insthub.sim_ui" not in sys.modules


def test_a_device_with_several_uis_opens_them_from_one_button(window, monkeypatch, tmp_path):
    """One Open button with a menu of them, kept at its full size: a button for each crowded the header."""
    folder = tmp_path / "two"
    folder.mkdir()
    (folder / "insthub-extension.toml").write_text(
        f'[extension]\nid = "two"\ntitle = "Two"\npython = "{sys.executable}"\n\n[ui.panel]\ntitle = "Laser panel"\n'
        'panel = "twouis:make"\n\n[ui.app]\ntitle = "Laser app"\nrun = ["-c", "pass"]\n')
    (folder / "twouis.py").write_text("import insthub\n\nclass Box(insthub.Device):\n    extension = 'two'\n")
    box = config.load_object("twouis:Box", str(folder))
    opened = []
    monkeypatch.setattr(window, "open_ui", lambda s, name, ext, u: opened.append((name, u.name)))
    window.show()
    try:
        with insthub.Server("t", [box("laser")]):
            assert spin(5, lambda: "local:t" in window.servers and window.servers["local:t"].device("laser"))
            window.open_device("local:t", "laser")
            page = window.device_page
            assert spin(5, lambda: page.ui_buttons.count() == 1)
            button = page.ui_buttons.itemAt(0).widget()
            assert button.text() == "Open" and [a.text() for a in button.menu().actions()] == ["Laser panel",
                                                                                                "Laser app"]
            assert "Laser panel, Laser app" in button.toolTip() and sys.executable in button.toolTip()
            button.menu().actions()[1].trigger()
            assert opened == [("laser", "app")]
            assert menu_of(window, monkeypatch, "local:t", "laser")[2:4] == ["Open Laser panel", "Open Laser app"]
            spin(0.3)                                                    # at the window's own size, all in full
            shown = [page.connect_now, page.release, page.pause, page.live, button]
            assert not page.header.actions_below and all(b.width() >= b.sizeHint().width() for b in shown)
            window.resize(window.minimumWidth(), window.height())        # the narrowest: they go below the name
            assert spin(3, lambda: page.header.actions_below) and spin(1, lambda: button.width() >=
                                                                          button.sizeHint().width())
    finally:
        window.hide()


def test_where_a_server_s_log_is_read(window, monkeypatch, tmp_path):
    """Its service's journal, else the output of a server this window started, else what it keeps itself."""
    monkeypatch.setattr(service, "units", lambda: [{"name": "lab", "state": "active", "sub": "running",
                                                    "pid": os.getpid(), "enabled": True, "unit": "u",
                                                    "command": "python -m insthub serve lab.toml"}])
    monkeypatch.setattr(service, "journal", lambda name, lines=200: f"the journal of {name}")
    with insthub.Server("t", [sim.Loopback()], tcp=0):                     # (it stands in for the service's)
        assert spin(5, lambda: "local:t" in window.servers and window.servers["local:t"].service)
        s = window.servers["local:t"]
        assert inventory.server_python(s) == Path(sys.executable)          # as its registry file says
        window.show_logs(s)
        dialog = window._logs["lab"]
        assert dialog.windowTitle() == "insthub-lab: log"
        assert spin(5, lambda: dialog.text.toPlainText() == "the journal of lab")
        dialog.hide()
    monkeypatch.setattr(service, "units", list)
    cfg = tmp_path / "outp.toml"
    cfg.write_text('[devices.echo]\ndriver = "insthub.sim:Loopback"\n')
    window.start_server([sys.executable, "-m", "insthub", "serve", str(cfg)], "outp", cwd=tmp_path)
    try:
        assert spin(15, lambda: "local:outp" in window.servers and word(window, "server", "local:outp") == "running")
        window.show_logs(window.servers["local:outp"])
        dialog = window._logs[str(inventory.server_log("outp"))]
        assert dialog.windowTitle() == "outp: output"
        assert spin(5, lambda: f"serve {cfg}" in dialog.text.toPlainText())  # (the line that says what ran)
        dialog.hide()
    finally:
        for proc in window._spawned:
            proc.process.terminate()
            proc.process.wait(10)


def test_what_a_device_says_of_its_extension_is_shown_as_text(window):
    class Odd(insthub.Device):
        extension = "<b>x</b>"                                          # (it came over the network)
        extension_version = "<i>1</i>"

    with insthub.Server("t", [Odd("odd")]):
        assert spin(5, lambda: "local:t" in window.servers and window.servers["local:t"].device("odd"))
        window.open_device("local:t", "odd")
        page = window.device_page
        assert spin(5, lambda: "not installed" in page.extension.text())
        version, hint = page.extension.text().split("<br>")
        assert version == "&lt;b&gt;x&lt;/b&gt; &lt;i&gt;1&lt;/i&gt;"
        assert "extension &lt;b&gt;x&lt;/b&gt; is not installed" in hint and "<b>x" not in hint


def test_the_window_says_which_server_runs_older_code(window, monkeypatch, tmp_path):
    """Its card, its section of the Devices page, its page (with Restart, where the window can restart it)
    and its devices' pages say that it runs older code than its folders hold, and why; nothing while it
    does not."""
    folder = tmp_path / "proj"
    folder.mkdir()
    (folder / "olddev.py").write_text("import insthub\n\nclass Dev(insthub.Device):\n    pass\n")
    dev = config.load_object("olddev:Dev", str(folder))
    with insthub.Server("t", [dev("box")]):
        assert spin(5, lambda: "local:t" in window.servers and window.servers["local:t"].probe)
        s = window.servers["local:t"]
        window.open_server("local:t")
        page = window.server_page
        assert s.outdated == [] and page.code.isHidden() and pages.server_view(s).badge == ""   # up to date
        st = (folder / "olddev.py").stat()
        os.utime(folder / "olddev.py", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))   # the driver edited
        why = "Out of date: proj/olddev.py changed since it started."
        assert spin(5, lambda: why in page.code.text()) and not page.code.isHidden()
        assert "Restart it where you started it to load the new code." in page.code.text()   # (started by hand)
        view = pages.server_view(s)
        assert view.badge == pages.OUTDATED and why in view.tip
        monkeypatch.setattr(window, "started_here", lambda s: True)          # one the window can restart
        restarted = []
        monkeypatch.setattr(window, "restart_server", lambda s, ask=False, **_: restarted.append((s.name, ask)))
        assert spin(5, lambda: "<a href='restart'>Restart</a> loads the new code." in page.code.text())
        page.code.linkActivated.emit("restart")
        assert restarted == [("t", True)]                                    # as its Restart button does
        window.show_page("devices")
        tag = window.devices_page.sections["local:t"].outdated
        assert not tag.isHidden() and why in tag.toolTip()
        window.open_device("local:t", "box")
        assert spin(5, lambda: why in window.device_page.via.text())
        os.utime(folder / "olddev.py", ns=(st.st_atime_ns, st.st_mtime_ns))  # as it was: up to date again
        assert spin(5, lambda: why not in window.device_page.via.text()) and s.outdated == []
        window.show_page("devices")
        assert tag.isHidden()


def test_a_program_that_ends_between_two_looks_is_still_reported(window, monkeypatch, tmp_path):
    said = []
    monkeypatch.setattr(window, "say", lambda text, ms=5000: said.append(text))
    monkeypatch.setattr(qt.QtWidgets.QMessageBox, "show", lambda self: None)

    class Process:  # it ends right after the window's first look at it
        pid = 4242
        looks = iter([None])

        def poll(self):
            return next(self.looks, 1)

    log = tmp_path / "x.log"
    log.write_text("Traceback (most recent call last):\nValueError: no such port\n")
    window._spawned = [inventory.Launched(Process(), log, "x")]
    window.refresh()
    window.refresh()
    assert any(t.startswith("x ended with an error: ValueError: no such port") for t in said) and not window._spawned


def test_keep_a_server_running_picks_the_python_it_needs(window, tmp_path):
    (tmp_path / "rig" / ".venv" / "bin").mkdir(parents=True)
    python = tmp_path / "rig" / ".venv" / "bin" / "python"
    python.write_text("")
    lab = tmp_path / "rig" / "lab.toml"
    lab.write_text('[devices.echo]\ndriver = "insthub.sim:Loopback"\n')
    dialog = forms.ServiceDialog(window)
    dialog.target.setText(str(lab))
    assert dialog.python.text() == str(python) == extensions.python_for(lab)  # as `insthub check --import` uses
    assert dialog.name.text() == "lab"


def test_a_command_is_shown_as_the_shell_of_this_system_reads_it(monkeypatch):
    """(The dialog's "It runs:", the first line of a log.) A path with a space: quoted as cmd reads it, on Windows."""
    command = [r"C:\Users\Jo Smith\.venv\Scripts\python.exe", "-m", "insthub", "serve", Path("lab.toml")]
    assert inventory.command_line(command) == r"'C:\Users\Jo Smith\.venv\Scripts\python.exe' -m insthub serve lab.toml"
    monkeypatch.setattr(inventory.os, "name", "nt")
    assert inventory.command_line(command) == r'"C:\Users\Jo Smith\.venv\Scripts\python.exe" -m insthub serve lab.toml'


def test_keep_a_server_running_installs_a_service_where_there_is_systemd(window, monkeypatch, tmp_path):
    """Its service, at login or not; the window starts nothing itself, and lists nothing in autostart.toml.
    Offered once the first look says whether there is systemd."""
    assert not window._scanned and not window.add_service.isEnabled()
    assert spin(3, lambda: window._systemd)                                  # (conftest.py's: no unit)
    assert window.add_service.isEnabled() and "systemd user service" in window.add_service.toolTip()
    installed = []
    monkeypatch.setattr(service, "install", lambda *a, **k: installed.append((a, k)))
    monkeypatch.setattr(service, "linger_hint", lambda: None)
    monkeypatch.setattr(window, "start_server", lambda *a, **k: pytest.fail("started by the window"))
    lab = config_path(tmp_path)
    dialog = forms.ServiceDialog(window)
    dialog.target.setText(str(lab))
    dialog.python.setText(sys.executable)
    assert dialog.start.text() == "Install and start" and dialog.login.isChecked()
    dialog.login.click()
    dialog.start.click()
    assert spin(3, lambda: installed == [((str(lab), "lab"), {"python": sys.executable, "login": False})])
    assert inventory.autostart_servers() == {}


def test_keep_a_server_running_without_systemd_starts_it_with_the_window(window, monkeypatch, tmp_path):
    """Where there are no systemd user services, the window starts the server: marked as its own, with its
    Python, in its file's folder; and lists it in autostart.toml unless Start with this window is off. Its name
    is the one the server takes, which the window knows it by: a .toml config's [server] name, refused if
    typed otherwise; not one that runs already. A .py script names its server in its code: it is listed under
    that name once it runs."""
    monkeypatch.setattr(service, "units", lambda: (_ for _ in ()).throw(service.BusError("no systemd")))
    assert spin(3, lambda: window._scanned and not window._systemd)
    assert window.add_service.isEnabled() and "whenever this window opens" in window.add_service.toolTip()
    warned = []
    monkeypatch.setattr(qt.QtWidgets.QMessageBox, "warning", lambda *a: warned.append(a[2]))
    folder = tmp_path / "rig"
    folder.mkdir()
    lab = folder / "lab.toml"
    lab.write_text('[server]\nname = "bench"\n\n[devices.echo]\ndriver = "insthub.sim:Loopback"\n')
    dialog = forms.ServiceDialog(window)
    dialog.target.setText(str(lab))
    dialog.python.setText(sys.executable)
    assert dialog.name.text() == "bench"                                     # its [server] name, not the file's
    assert dialog.start.text() == "Start" and dialog.with_window.isChecked()
    dialog.name.setText("lab")
    dialog.start.click()
    assert warned == ["lab.toml names its server “bench”: start it as bench, the name the window knows."]
    assert window._spawned == [] and inventory.autostart_servers() == {}
    odd = folder / "My Lab.toml"                                             # (no [server] name; a Windows file name)
    odd.write_text('[devices.echo]\ndriver = "insthub.sim:Loopback"\n')
    flat = folder / "flat.toml"
    flat.write_text('server = "lab"\n')                                     # (no table: neither guessed nor started)
    for path, why in ((odd, "That is the name My Lab.toml gives its server: set another in it"),
                      (flat, f"{flat}: [server] should be a table")):
        dialog.target.setText(str(path))
        dialog.start.click()
        assert why in warned[-1] and window._spawned == []
    dialog.target.setText(str(lab))
    dialog.python.setText(sys.executable)
    dialog.name.setText("bench")
    dialog.start.click()
    try:
        assert spin(15, lambda: word(window, "server", "local:bench") == "running")
        entry = window.servers["local:bench"].entry
        assert entry["started_by"] == "window" and entry["cwd"] == str(folder.resolve())
        assert entry["command"] == [sys.executable, "-m", "insthub", "serve", str(lab.resolve())]
        assert spin(3, lambda: inventory.autostart_servers() == {"bench": {"file": str(lab.resolve()),
                                                                            "python": sys.executable}})
        again = forms.ServiceDialog(window)
        again.target.setText(str(lab))
        again.python.setText(sys.executable)
        again.start.click()
        assert warned[-1] == "A server named “bench” runs already." and len(window._spawned) == 1

        script = folder / "probe.py"
        script.write_text("import insthub\nfrom insthub import sim\n\n"
                          "insthub.Server('scope', [sim.Loopback()]).serve_forever()\n")
        dialog = forms.ServiceDialog(window)
        dialog.target.setText(str(script))
        dialog.python.setText(sys.executable)
        assert dialog.name.text() == "probe"                                 # (a guess: its code names its server)
        dialog.start.click()
        assert spin(15, lambda: word(window, "server", "local:scope") == "running")
        assert window.servers["local:scope"].entry["cwd"] == str(folder.resolve())
        assert spin(3, lambda: inventory.autostart_servers().get("scope") == {"file": str(script.resolve()),
                                                                             "python": sys.executable})
        assert "probe" not in inventory.autostart_servers()                  # (the window would start it again)
    finally:
        for proc in window._spawned:
            proc.process.terminate()
            proc.process.wait(10)

    started = []
    monkeypatch.setattr(window, "start_server", lambda *a, **k: started.append((a, k)) or True)
    inventory.remove_autostart("scope")
    dialog = forms.ServiceDialog(window)
    dialog.target.setText(str(script))
    dialog.python.setText(sys.executable)
    dialog.with_window.click()                                               # started now only
    dialog.start.click()
    assert started == [(([sys.executable, str(script.resolve())], "probe"), {"cwd": folder.resolve()})]
    monkeypatch.setattr(window, "start_server", lambda *a, **k: False)       # (it cannot be started)
    dialog = forms.ServiceDialog(window)
    dialog.target.setText(str(script))
    dialog.python.setText(sys.executable)
    dialog.start.click()                                                     # (Start with this window on)
    assert not spin(0.5, lambda: "probe" in inventory.autostart_servers())  # listed in neither case


def test_a_window_opened_for_a_device_says_why_it_failed(window, monkeypatch, tmp_path):
    said = []
    monkeypatch.setattr(window, "say", lambda text, ms=5000: said.append(text))
    gone = inventory.Server("local:gone", "gone", "local", ["tcp://127.0.0.1:9"])  # nothing answers there
    window.live_view(gone, "scope")                                      # its output goes to a log, which says why
    assert spin(20, lambda: any(t.startswith("The live view of scope ended with an error: ") for t in said)), said
    assert inventory.ui_log("scope").read_text().strip() and str(inventory.ui_log("scope")) in said[-1]
    folder = tmp_path / "hp"
    folder.mkdir()
    (folder / "insthub-extension.toml").write_text(
        f'[extension]\nid = "hp"\npython = "{sys.executable}"\n\n[ui.quick]\ntitle = "Quick look"\n'
        'run = ["-c", "import sys; sys.exit(\'No module named PyQt6: install the gui extra\')"]\n')
    ext = extensions.load(folder / "insthub-extension.toml")
    window.open_ui(gone, "sa", ext, ext.ui["quick"])
    assert spin(20, lambda: "Quick look for sa ended with an error: No module named PyQt6: install the gui extra "
                f"(its log: {inventory.ui_log('sa', 'quick')})" in said), said
    warned = []
    monkeypatch.setattr(qt.QtWidgets.QMessageBox, "warning", lambda *a: warned.append(a[2]))
    window.open_ui(gone, "../sa", ext, ext.ui["quick"])                   # a name that must not fill a placeholder
    assert warned and warned[0].startswith("Cannot open Quick look for ../sa.\n\nbad device name '../sa'")
    window.live_view(gone, "../../../x")                                 # nor name a log elsewhere
    assert warned[1].startswith("Cannot open the live view of ../../../x.\n\nbad device name '../../../x'")
    assert not (registry.runtime_dir().parent / "x-view.log").exists()


def test_the_uis_of_a_server_s_devices_are_looked_up_at_once(window, monkeypatch):
    """One worker job finds out what each device of a server can open (for a server elsewhere: with
    one discovery for all), asked again only after a while; what came over the network is only compared."""
    window._timer.stop()                                                 # (no scans: nothing else renders)
    calls, renders = [], []
    real = extensions.discover
    monkeypatch.setattr(extensions, "discover", lambda: calls.append(1) or real())
    s = inventory.Server("remote:x", "x", "remote", ["tcp://127.0.0.1:9"])
    scope = {"type": "SimScope", "extension": "insthub-sim", "status": {}, "streams": {}}
    s.probe = {"devices": {"scope": scope, "scope2": scope, "synth": {**scope, "type": "SimSynth"},
                           "box": {**scope, "extension": ["a", "list"]}, "lamp": {**scope, "extension": "lamps"}}}
    assert window.device_uis(s, "box") == (None, [], None)              # not text: no extension, and no crash
    assert window.device_uis(s, "scope") is None                          # being found out ...
    assert spin(5, lambda: window.device_uis(s, "scope") is not None) and calls == [1]  # ... all, in one discovery
    own = extensions.load(extensions.OWN, "insthub")
    assert window.device_uis(s, "scope") == window.device_uis(s, "scope2") == (own, [own.ui["scope"]], None)
    assert window.device_uis(s, "synth") == (own, [], None)
    missing = "extension lamps is not installed on this computer: insthub ext add FOLDER"
    assert window.device_uis(s, "lamp") == (None, [], missing)
    spin(0.3)
    assert calls == [1]                                                  # asked once, however often it is shown
    monkeypatch.setattr(window, "render", lambda: renders.append(1))
    window._uis[s.address] = (-math.inf, *window._uis[s.address][1:])    # a while later: asked again ...
    window.device_uis(s, "scope")
    assert spin(5, lambda: len(calls) == 2) and not spin(0.3, lambda: renders)  # ... and nothing new: nothing to show
    s.probe["devices"]["lamp"] = {**scope, "extension": "insthub-sim"}   # a device that says something new: at once
    assert window.device_uis(s, "lamp") is None and spin(5, lambda: renders) and len(calls) == 3
    assert window.device_uis(s, "lamp") == (own, [own.ui["scope"]], None)


def test_pause_and_resume_from_the_window(window):
    with insthub.Server("t", [Lamp("lamp")]) as server:
        assert spin(5, lambda: word(window, "device", "local:t", "lamp") == "connected")
        window.open_device("local:t", "lamp")
        page = window.device_page
        assert page.pause.text() == "Pause" and page.edit_file.isEnabled() is False   # in this process: no file
        page.pause.click()
        assert spin(5, lambda: word(window, "device", "local:t", "lamp") == "paused")
        assert server.devices["lamp"].connected is False
        assert spin(3, lambda: page.pause.text() == "Resume") and not page.connect_now.isEnabled()
        assert "Paused since" in page.instrument.text() and "by this window" in page.instrument.text()
        view = pages.device_view(window.servers["local:t"], "lamp")
        assert view.status == "paused" and view.icon == "pause" and view.message.startswith("Paused since")
        with pytest.raises(insthub.DevicePaused):
            _ = server.device("lamp").on
        page.pause.click()                                                   # Resume
        assert spin(5, lambda: word(window, "device", "local:t", "lamp") == "connected")
        assert spin(3, lambda: page.pause.text() == "Pause")


class BlinkingLamp(Lamp):
    blinks = 0

    @insthub.command
    def blink(self, times: int = 1) -> int:
        """Blink it."""
        BlinkingLamp.blinks += times
        return times


def test_a_program_knows_its_own_pause_over_tcp_too():
    with insthub.Server("t", [Lamp("lamp")], tcp=0, ipc=False) as server, insthub.connect(server.addresses[-1]) as c:
        paused = c.device("lamp").bus.pause()["paused"]                        # what the window sends: a token
        assert "pid" not in paused and paused["peer"].startswith("127.0.0.1:")
        assert inventory.paused_here(paused) and inventory.paused_by(paused) == "this window"
        c.device("lamp").bus.resume()
        paused = c._t.request("lamp", "$pause", ("experiment.py",), {}).result(5)["paused"]      # no token
        assert not inventory.paused_here(paused) and inventory.paused_by(paused) == "experiment.py"
        c.device("lamp").bus.resume()


def test_the_window_knows_its_own_pause_and_runs_nothing_while_paused(window, monkeypatch):
    asked = []
    monkeypatch.setattr(window, "confirm", lambda *a: asked.append(a[0]) or True)
    with insthub.Server("t", [BlinkingLamp("lamp")], tcp=0) as server:
        assert spin(5, lambda: word(window, "device", "local:t", "lamp") == "connected")
        window.open_device("local:t", "lamp")
        page = window.device_page
        level = page.props.rows["level"]
        assert spin(3, lambda: level.edit.text() == "0.5")
        page.pause.click()
        assert spin(5, lambda: word(window, "device", "local:t", "lamp") == "paused")
        assert spin(3, lambda: "by this window" in page.instrument.text())
        sets = []
        monkeypatch.setattr(page.props, "write", lambda *a: sets.append(a))
        assert spin(3, lambda: level.edit.isReadOnly())
        level.edit.returnPressed.emit()                                      # Enter in a held field: nothing
        page.commands.choose("blink")
        assert not page.commands.run_button.isEnabled()
        page.commands.args.returnPressed.emit()                              # nor in the arguments line
        spin(0.3)
        assert sets == [] and BlinkingLamp.blinks == 0 and "paused" not in page.commands.result.toPlainText()
        page.pause.click()                                                   # Resume: its own pause, no question
        assert spin(5, lambda: word(window, "device", "local:t", "lamp") == "connected")
        assert asked == []
        with insthub.connect(server.addresses[-1]) as other:                 # another program's pause (no token) ...
            other._t.request("lamp", "$pause", ("experiment.py",), {}).result(5)
        assert spin(5, lambda: word(window, "device", "local:t", "lamp") == "paused")
        assert spin(3, lambda: "by experiment.py" in page.instrument.text())
        page.pause.click()                                                   # ... is resumed only when confirmed
        assert spin(5, lambda: asked == ["Resume lamp?"])


def test_restart_of_a_server_started_here_asks_runs_once_and_comes_back(window, monkeypatch):
    class Proc:
        def __init__(self, pid):
            self.pid, self.args = pid, ["python", "-m", "insthub", "serve", "x.toml"]

        def poll(self):
            return None

        def terminate(self):
            time.sleep(0.2)

        def wait(self, timeout=None):
            return 0

    spawned = []
    log = inventory.server_log("x")
    monkeypatch.setattr(manager, "spawn", lambda *a, **k: spawned.append(a) or
                        inventory.Launched(Proc(4343), log, "x"))
    window._spawned.append(inventory.Launched(Proc(4242), log, "x"))
    s = type("S", (), {"service": None, "pid": 4242, "name": "x", "key": "local:x", "origin": "local",
                       "entry": None, "address": None,
                       "supports": lambda self, feature: False})()             # (an older insthub: SIGTERM)
    answers = [False, True, True]
    monkeypatch.setattr(window, "confirm", lambda *a: answers.pop(0))
    window.restart_server(s, ask=True)                                     # Cancel: nothing happens
    spin(0.3)
    assert spawned == [] and not window.restarting
    window.restart_server(s, ask=True)
    window.restart_server(s, ask=True)                                     # a second click while it restarts:
    assert spin(3, lambda: len(spawned) == 1) and not spin(0.5, lambda: len(spawned) > 1)
    assert answers == [True]                                               # not even asked
    window._detail = ("server", "local:x")                                 # its page, while it is gone ...
    window.pages.setCurrentWidget(window.server_page)
    window.render()
    assert window.pages.currentWidget() is window.servers_page and window._follow == ("local:x", None)
    opened = []
    monkeypatch.setattr(window, "open_server", lambda key, ask=True: opened.append((key, ask)))
    monkeypatch.setattr(window, "servers", {"local:x": type("S", (), {**vars(type(s)), "pid": 4343})()})
    window.render()                                                        # ... comes back once it is up
    assert opened == [("local:x", False)] and not window.restarting and window._follow is None  # (not asking)


def test_a_server_an_earlier_window_started_is_restarted_by_a_later_one(window, monkeypatch, tmp_path):
    """Its registry entry says that the window started it, and how. The window's own list is empty, as after
    it was closed and opened again, yet it offers Restart in its card's menu and on its page, and Update once
    it runs older code. Restart stops it (it closes its instruments, then ends) and
    starts the same command in the same folder, marked again."""
    (tmp_path / "lab.toml").write_text('[devices.echo]\ndriver = "insthub.sim:Loopback"\n')
    command = [sys.executable, "-m", "insthub", "serve", "lab.toml"]       # (a path from its folder)
    window.start_server(command, "lab", tmp_path)
    earlier, = window._spawned
    window._spawned.clear()                                                # as in a window opened later
    try:
        assert spin(15, lambda: word(window, "server", "local:lab") == "running")
        s = window.servers["local:lab"]
        assert window._spawned == [] and window.started_here(s)
        shown = []
        monkeypatch.setattr(qt.QtWidgets.QMenu, "exec", lambda self, *a: shown.extend(a.text() for a in self.actions()))
        window.server_menu("local:lab", None)
        assert "Restart" in shown and "Edit lab.toml..." in shown
        outdated = dataclasses.replace(s, probe={**s.probe, "outdated": ["lab.py changed since it started"]})
        assert window.update_plan(outdated) == ["restart"]
        window.open_server("local:lab")
        page = window.server_page
        assert not page.restart.isHidden() and "started from the window" in page.service.text()
        monkeypatch.setattr(window, "confirm", lambda *a: True)
        first = s.pid
        page.restart.click()
        assert earlier.process.wait(15) == 0                               # asked to stop, and it ended well
        assert "server 'lab' stops: asked by " in inventory.server_log("lab").read_text()
        assert spin(20, lambda: (n := window.servers.get("local:lab")) is not None
                    and n.pid not in (None, first) and word(window, "server", "local:lab") == "running")
        again = window.servers["local:lab"].entry
        assert (again["command"], again["cwd"], again["started_by"]) == (command, str(tmp_path), "window")
    finally:
        for proc in [earlier, *window._spawned]:
            proc.process.terminate()
            proc.process.wait(10)


def test_restart_ends_a_program_that_goes_on_and_a_renamed_server_stays_listed(window, monkeypatch, tmp_path):
    """A program that hosts its server goes on once the server has stopped: Restart ends it, as SIGTERM did,
    then starts it again. A server of autostart.toml that takes another name (Save and restart renamed it) is
    listed under that name, once it runs."""
    monkeypatch.setattr(manager, "ENDS_S", 0.5)
    assert spin(3, lambda: window._scanned)                                  # (it starts nothing listed later)
    script = tmp_path / "rig.py"
    script.write_text("import time\n\nimport insthub\nfrom insthub import sim\n\n"
                      "insthub.Server('rig', [sim.Loopback()]).start()\ntime.sleep(600)\n")
    rig = window.start_server([sys.executable, str(script)], "rig", cwd=tmp_path)
    lab = config_path(tmp_path)
    window.start_server(service.command_for(lab), "lab", cwd=tmp_path)
    inventory.add_autostart("lab", lab, sys.executable)
    try:
        assert spin(15, lambda: "lab" in window.autostart and all(word(window, "server", key) == "running"
                                                                    for key in ("local:rig", "local:lab")))
        window.restart_server(window.servers["local:rig"])
        assert spin(10, lambda: not rig.running)                             # (else: 30 s, then "Cannot restart")
        assert spin(15, lambda: (s := window.servers.get("local:rig")) is not None and s.pid not in (None, rig.pid)
                    and word(window, "server", "local:rig") == "running")
        lab.write_text('[server]\nname = "bench"\n\n' + lab.read_text())
        window.restart_server(window.servers["local:lab"], name="bench")
        assert spin(20, lambda: word(window, "server", "local:bench") == "running")
        assert spin(3, lambda: inventory.autostart_servers() == {"bench": {"file": str(lab), "python": sys.executable}})
        assert window.autostart == inventory.autostart_servers()
    finally:
        for proc in window._spawned:
            proc.process.terminate()
            proc.process.wait(10)


def test_a_server_started_by_hand_is_not_restarted_from_the_window(window, spawned, monkeypatch):
    """Its registry entry says how it was started, but not that the window started it: no Restart and no
    Update, and the window says to restart it where it was started (it never takes a terminal's server
    away)."""
    spawned.start()
    assert spin(10, lambda: word(window, "server", "local:child") == "running")
    s = window.servers["local:child"]
    assert s.entry["command"] and not window.started_here(s)
    shown = []
    monkeypatch.setattr(qt.QtWidgets.QMenu, "exec", lambda self, *a: shown.extend(a.text() for a in self.actions()))
    window.server_menu("local:child", None)
    window.open_server("local:child")
    assert "Restart" not in shown and window.server_page.restart.isHidden()
    assert window.update_plan(dataclasses.replace(s, probe={**s.probe, "outdated": ["sim.py changed"]})) == []
    said = []
    monkeypatch.setattr(window, "say", lambda text, ms=5000: said.append(text))
    window.restart_server(s, ask=True)
    assert said == ["restart child where you started it, to use the changes"]
    assert not spin(0.5, lambda: spawned.proc.poll() is not None)          # it runs on


def config_path(folder: Path) -> Path:
    """A server's config in `folder`, of one simulated device."""
    path = folder / "lab.toml"
    path.write_text('[devices.echo]\ndriver = "insthub.sim:Loopback"\n')
    return path


def test_the_servers_autostart_toml_lists_start_once_when_the_window_opens(monkeypatch, tmp_path):
    """After its first scan the window starts each server of autostart.toml as it starts any: marked as the
    window's, in its file's folder, its output in its log. Not one of that name that runs already, nor one
    whose name a service has. One whose file is gone is said, and stays listed. Nothing starts again in that
    run: not at a later scan, nor when the window comes back from the tray."""
    folder = tmp_path / "lab"
    folder.mkdir()
    config = config_path(folder)
    monkeypatch.setattr(service, "units", lambda: [{"name": "svc", "state": "inactive", "sub": "dead", "pid": None,
                                                    "enabled": False, "unit": "u",
                                                    "command": f'"python" "-m" "insthub" "serve" "{config}"'}])
    for name, file in (("lab", config), ("t", config), ("svc", config), ("gone", tmp_path / "gone.toml")):
        inventory.add_autostart(name, file, sys.executable)
    started = []
    start = manager.Manager.start_server
    monkeypatch.setattr(manager.Manager, "start_server", lambda self, command, name, cwd=None:
                        started.append((name, Path(cwd).resolve())) or start(self, command, name, cwd))
    qt.application()
    with insthub.Server("t", [sim.Loopback()]):                            # runs already
        window = manager.Manager(refresh_ms=150)
        try:
            assert spin(15, lambda: word(window, "server", "local:lab") == "running"), started
            assert started == [("lab", folder.resolve())]
            s = window.servers["local:lab"]
            assert s.entry["started_by"] == "window" and s.entry["cwd"] == str(folder.resolve())
            assert window.started_here(s) and inventory.server_log("lab").is_file()
            assert window.autostart_problems == [f"gone was not started: {tmp_path / 'gone.toml'} does not exist"]
            window.show_page("servers")
            assert "gone was not started" in window.servers_page.header.subtitle.text()
            assert set(inventory.autostart_servers()) == {"lab", "t", "svc", "gone"}   # (all still listed)
            inventory.remove_autostart("gone")
            assert spin(3, lambda: window.autostart_problems == [])                # said while it is listed
            lab, = window._spawned
            window.backend.stop(window.servers["local:lab"])                # (as Stop does: it ends well on every OS)
            assert lab.process.wait(10) == 0 and spin(5, lambda: "local:lab" not in window.servers)
            window.show()                                                    # (as from the tray)
            window.hide()
            window.show()
            spin(1)
            assert started == [("lab", folder.resolve())] and "local:lab" not in window.servers
        finally:
            for proc in window._spawned:
                proc.process.terminate()
                proc.process.wait(10)
            window.close()
            spin(0.1)


def test_a_broken_autostart_toml_is_said_and_starts_nothing(monkeypatch, tmp_path):
    """Said when the window opens, naming the file, and on the Servers and Settings pages while it is so."""
    path = inventory.autostart_file()
    path.write_text(f"[lab]\nfile = '{config_path(tmp_path)}'\npython = '{sys.executable}'\n[rf\n")  # (Windows paths too)
    started, said = [], []
    monkeypatch.setattr(manager.Manager, "start_server", lambda self, *a, **k: started.append(a))
    monkeypatch.setattr(manager.Manager, "say", lambda self, text, ms=5000: said.append(text))
    qt.application()
    window = manager.Manager(refresh_ms=150)
    try:
        assert spin(5, lambda: window._scanned)
        assert any(t.startswith(f"{path}: Expected ']'") and t.endswith("no server was started from it")
                   for t in said), said
        window.show_page("servers")
        assert f"{path}: Expected ']'" in window.servers_page.header.subtitle.text()
        window.show_page("settings")
        assert "Expected ']'" in window.settings_page.paths["autostart"].text()
        path.write_text(path.read_text().replace("[rf\n", ""))              # mended: no longer said, but
        assert spin(3, lambda: not window.autostart_problems and "lab" in window.autostart)
        assert started == []                                                 # started only when the window opens
    finally:
        window.close()
        spin(0.1)


def test_starts_with_this_window_is_switched_on_the_page_of_a_server_the_window_started(window, monkeypatch,
                                                                                         tmp_path):
    """Only for a server the window started that runs a file and is not a service. The switch adds it to
    autostart.toml, with its file and Python, or takes it off; Stop then says that it starts again."""
    config = config_path(tmp_path)
    asked = []
    monkeypatch.setattr(window, "confirm", lambda title, text, *a: asked.append(text) and False)
    with insthub.Server("t", [sim.Loopback()]):
        assert spin(5, lambda: word(window, "server", "local:t") == "running")
        window.open_server("local:t")
        page = window.server_page
        assert page.with_window_row.isHidden()                               # started by hand
        monkeypatch.setattr(window, "started_here", lambda s: True)
        window.render()
        assert page.with_window_row.isHidden()                               # as insthub sim: it runs no file
        assert "lingering" in page.service.text()                            # (systemd: see below)
        monkeypatch.setattr(pages, "server_file", lambda s: config)
        window.render()
        assert not page.with_window_row.isHidden() and not page.with_window.isChecked()
        read = inventory.autostart_servers  # (slow: a scan that read the file before it changed ends after)
        monkeypatch.setattr(inventory, "autostart_servers", lambda: (read(), time.sleep(0.2))[0])
        page.with_window.click()
        assert not spin(1.5, lambda: not page.with_window.isChecked())      # not even as such a scan read it
        listed = {"t": {"file": str(config), "python": sys.executable}}
        assert read() == listed and window.autostart == listed and page.with_window.isEnabled()
        assert page.with_window_row.hint.text().startswith("On:")
        window.stop_server(window.servers["local:t"])
        assert "starts again the next time this window opens" in asked[-1]
        page.with_window.click()
        assert spin(3, lambda: inventory.autostart_servers() == {})
        assert spin(3, lambda: page.with_window.isEnabled() and not page.with_window.isChecked())
        window.stop_server(window.servers["local:t"])
        assert "starts again" not in asked[-1]

        monkeypatch.setattr(service, "units", lambda: (_ for _ in ()).throw(service.BusError("no systemd")))
        assert spin(3, lambda: "lingering" not in page.service.text())       # (where logging out ends it)
        unit = {"enabled": True, "command": f'"python" "-m" "insthub" "serve" "{config}"', "unit": "u", "name": "t",
                "state": "active", "sub": "running", "pid": os.getpid()}
        monkeypatch.setattr(service, "units", lambda: [unit])
        assert spin(3, lambda: not page.login_row.isHidden() and page.with_window_row.isHidden())   # a service


def test_a_refused_start_at_login_change_shows_the_real_state_at_once(monkeypatch):
    unit = {"enabled": True, "command": '"python" "-m" "insthub" "serve" "t.toml"', "unit": "u", "name": "t",
            "state": "active", "sub": "running", "pid": os.getpid()}
    monkeypatch.setattr(service, "units", lambda: [unit])
    monkeypatch.setattr(service, "disable", lambda name: (_ for _ in ()).throw(service.BusError("no luck")))
    monkeypatch.setattr(manager.QtWidgets.QMessageBox, "warning", lambda *a: None)
    qt.application()
    with insthub.Server("t", [sim.Loopback()]):
        window = manager.Manager(refresh_ms=1000)
        try:
            assert spin(5, lambda: "local:t" in window.servers and window.servers["local:t"].service)
            window.open_server("local:t")
            page = window.server_page
            page.login.click()                                               # off: refused
            assert spin(3, lambda: not window.login_pending)                 # at once, not seconds later
            assert spin(3, lambda: page.login.isChecked() and page.login.isEnabled())
        finally:
            window.close()
            spin(0.1)


def test_start_at_login_is_switched_on_the_server_page(monkeypatch):
    unit = {"enabled": True, "command": '"python" "-m" "insthub" "serve" "t.toml"', "unit": "u", "name": "t",
            "state": "active", "sub": "running", "pid": os.getpid()}
    monkeypatch.setattr(service, "units", lambda: [unit])
    calls = []
    for action in ("enable", "disable"):
        monkeypatch.setattr(service, action, lambda name, action=action: calls.append((action, name)))
    qt.application()
    with insthub.Server("t", [sim.Loopback()]):
        window = manager.Manager(refresh_ms=150)
        try:
            assert spin(5, lambda: "local:t" in window.servers and window.servers["local:t"].service)
            window.open_server("local:t")
            page = window.server_page
            assert not page.login_row.isHidden() and page.login.isChecked()
            assert "started when you log in" in page.login_row.hint.text()
            page.login.click()                                               # off
            assert not page.login.isEnabled()                                # at once: no second click meanwhile
            assert spin(3, lambda: calls == [("disable", "t")])
            spin(0.3)                                                        # scans still say it is enabled ...
            assert not page.login.isChecked()                                # ... but the switch shows what was asked
            unit["enabled"] = False
            assert spin(3, lambda: not page.login.isChecked() and page.login.isEnabled()
                        and "only when you start it" in page.login_row.hint.text())
            page.login.click()                                               # on again
            assert spin(3, lambda: calls[-1] == ("enable", "t"))
        finally:
            window.close()
            spin(0.1)


EDITED = """# The bench.  Comments like this one must survive an edit.

[server]
name = "bench"   # how clients find it

# a box on the serial port
[devices.box]
driver = "boxdriver:Box"
path = "{folder}"
port = "18"            # a string that looks like a number
gain = 1

[devices.echo]
driver = "insthub.sim:Loopback"
"""


def test_a_config_is_edited_in_place(window, tmp_path):
    (tmp_path / "boxdriver.py").write_text("class Box:\n    def __init__(self, port, gain=1, mode='fast'):\n"
                                           "        pass\n")
    path = tmp_path / "bench.toml"
    path.write_text(EDITED.format(folder=tmp_path))
    dialog = forms.ServerDialog(window, path, select="box")
    assert dialog.windowTitle() == "Edit bench.toml" and dialog.name.text() == "bench"
    assert [dialog.list.item(i).text() for i in range(dialog.list.count())] == ["box", "echo"]
    assert dialog.dev_name.text() == "box" and set(dialog._arg_edits) == {"port", "gain", "mode"}
    assert dialog._arg_edits["port"].text() == "18" and dialog._arg_edits["mode"].placeholderText() == "fast"
    assert not dialog.create.isEnabled()                                     # nothing changed yet
    assert [dialog.then.itemData(i) for i in range(dialog.then.count())] == [dialog.SAVE]   # no server runs it
    dialog._arg_edits["gain"].setText("3")
    dialog._arg_edits["gain"].textEdited.emit("3")
    dialog.open_now.click()                                                  # lazy
    dialog.list.setCurrentRow(1)
    dialog._remove()                                                         # echo goes
    assert dialog.create.isEnabled() and dialog.create.text() == "Save"
    dialog.create.click()
    text = path.read_text()
    assert text.startswith("# The bench.  Comments like this one must survive an edit.\n")
    assert 'name = "bench"   # how clients find it' in text and "# a box on the serial port" in text
    assert 'port = "18"            # a string that looks like a number' in text   # untouched, and still text
    assert "gain = 3\n" in text and "lazy = true" in text and "echo" not in text
    kwargs, devices = config.load(path)
    assert kwargs == {"name": "bench"} and [d.name for d in devices] == ["box"] and not devices[0].open_on_start
    assert "saved" in window.toast.text().lower()


TOUCHY = r"""# a config with values that are easy to spoil
[server]
name = "rig"
tcp = 8765          # an SSH tunnel: this computer only

# the box
[devices.box]
driver = "boxdriver:Box"
path = "."           # relative: the config's folder
port = 5             # text by default, a number here
term = "\r\n"
prefix = ""
label = "  padded  "
when = 2024-01-01
timeout = nan
gains = [1, 2]       # per channel

[devices.box.kwargs]
path = "/dev/serial/by-id/usb-1"   # the driver's own path argument

[devices.odd]        # no driver: insthub could not start it, but it must not block other changes
note = "unfinished"
"""


def _box(tmp_path):
    (tmp_path / "boxdriver.py").write_text("class Box:\n    def __init__(self, port='COM1', term='\\n', prefix='>',"
                                           " label='', when=None, timeout=1.0, path='', mode='a'):\n        pass\n")
    path = tmp_path / "rig.toml"
    path.write_text(TOUCHY)
    return path


def test_editing_writes_only_what_was_changed(window, tmp_path):
    path = _box(tmp_path)
    dialog = forms.ServerDialog(window, path, select="box")
    assert dialog.dev_name.text() == "box" and "port" in dialog._arg_edits        # its folder counts from the file's
    assert dialog._arg_edits["path"].text() == "/dev/serial/by-id/usb-1"          # its own path, from kwargs
    assert "when = 2024-01-01" in dialog.extra.toPlainText()
    assert dialog.reach.currentData() == forms.TCP_HERE and dialog.port.value() == 8765
    assert not dialog.create.isEnabled()                                          # nothing changed: nothing to save
    dialog.name.setText("rig2")                                                   # a change elsewhere ...
    assert dialog.preview.toPlainText() == TOUCHY.replace('name = "rig"', 'name = "rig2"')   # ... changes only it
    dialog.reach.setCurrentIndex(dialog.reach.findData(forms.LOCAL))              # away and back: no change
    dialog.reach.setCurrentIndex(dialog.reach.findData(forms.TCP_HERE))
    assert "tcp = 8765          # an SSH tunnel" in dialog.preview.toPlainText()
    dialog.reach.setCurrentIndex(dialog.reach.findData(forms.NETWORK))            # the port is kept
    assert 'tcp = "0.0.0.0:8765"          # an SSH tunnel' in dialog.preview.toPlainText()
    dialog.reach.setCurrentIndex(dialog.reach.findData(forms.TCP_HERE))
    dialog._arg_edits["mode"].setText("b")
    dialog._arg_edits["mode"].textEdited.emit("b")                                 # one argument of box
    dialog._arg_edits["path"].setText("/dev/ttyS1")
    dialog._arg_edits["path"].textEdited.emit("/dev/ttyS1")
    dialog.dev_name.setText("psu")
    dialog.dev_name.textEdited.emit("psu")                                        # and its name
    dialog.create.click()
    text = path.read_text()
    assert "# the box\n[devices.psu]\n" in text and "[devices.psu.kwargs]" in text and "[devices.box" not in text
    doc = tomllib.loads(text)
    psu = doc["devices"]["psu"]
    assert psu["path"] == "." and psu["kwargs"] == {"path": "/dev/ttyS1"} and psu["mode"] == "b"
    assert psu["port"] == 5 and psu["term"] == "\r\n" and psu["prefix"] == "" and psu["label"] == "  padded  "
    assert str(psu["when"]) == "2024-01-01" and psu["gains"] == [1, 2] and psu["timeout"] != psu["timeout"]
    assert 'gains = [1, 2]       # per channel' in text and doc["server"] == {"name": "rig2", "tcp": 8765}
    assert doc["devices"]["odd"] == {"note": "unfinished"}


def _type(edit, text):
    edit.setText(text)
    edit.textEdited.emit(text)


def _choose(dialog, offer: str):
    """Choose a device an extension offers from the driver list, as a click on it does."""
    row = next(r for r in range(dialog.offers.rowCount()) if dialog.offers.item(r).data(forms._OFFER)[1].name == offer)
    dialog.driver.setCurrentIndex(row)
    dialog.driver.activated.emit(row)


KWARGS = """[devices.box]
driver = "boxdriver:Box"
path = "."
gain = 3
close = "shutdown"     # insthub's: what it calls at the end

[devices.box.kwargs]
port = "COM1"
extra_thing = 1

[devices.echo]
driver = "insthub.sim:Loopback"
lazy = true
reconnect_interval = 9
"""


def _kwargs(tmp_path):
    (tmp_path / "boxdriver.py").write_text(
        "class Box:\n    def __init__(self, port, gain=1, mode='fast', close=None, channels=()):\n        pass\n\n"
        "class Other:\n    def __init__(self, port, speed=1):\n        pass\n")
    path = tmp_path / "k.toml"
    path.write_text(KWARGS)
    return path


def test_arguments_are_written_where_the_file_gives_them(window, tmp_path):
    dialog = forms.ServerDialog(window, _kwargs(tmp_path), select="box")
    e = dialog._arg_edits
    assert e["port"].text() == "COM1" and e["close"].text() == ""           # insthub's close is not the argument
    assert 'close = "shutdown"' in dialog.extra.toPlainText() and "kwargs.extra_thing = 1" in dialog.extra.toPlainText()
    _type(e["port"], "COM2")                                                  # under kwargs, where it was
    box = tomllib.loads(dialog.preview.toPlainText())["devices"]["box"]
    assert box["kwargs"]["port"] == "COM2" and "port" not in box and box["close"] == "shutdown"
    dialog.extra.setPlainText('close = "shutdown"')                           # a kwargs.* line deleted: it goes
    assert "extra_thing" not in dialog.preview.toPlainText() and "port = \"COM2\"" in dialog.preview.toPlainText()
    dialog.extra.setPlainText('close = "shutdown"\nchannels = [1, 2]')        # an argument given there ...
    assert e["channels"].isReadOnly() and "more keys" in e["channels"].placeholderText()   # ... not in its field
    dialog.extra.setPlainText('close = "shutdown"')
    assert not e["channels"].isReadOnly()
    _type(e["gain"], "5")
    dialog.driver.setCurrentText("boxdriver:Other")                           # another driver by mistake ...
    assert "gain" not in tomllib.loads(dialog.preview.toPlainText())["devices"]["box"]
    dialog.driver.setCurrentText("boxdriver:Box")                             # ... and back: nothing lost
    assert dialog._arg_edits["gain"].text() == "5"
    assert tomllib.loads(dialog.preview.toPlainText())["devices"]["box"]["gain"] == 5
    assert "Removed:" in dialog.removed.text() and "extra_thing = 1" in dialog.removed.text()


def test_the_docs_kwargs_path_example_with_a_driver_not_readable_here(window, tmp_path):
    path = tmp_path / "psu.toml"
    path.write_text('[devices.psu]\ndriver = "mydriver:PowerSupply"\npath = "nowhere"\n\n'
                    '[devices.psu.kwargs]\npath = "/dev/serial/by-id/usb-1"\n')
    dialog = forms.ServerDialog(window, path)
    assert dialog.extra.toPlainText() == 'kwargs.path = "/dev/serial/by-id/usb-1"'   # not the driver's folder
    dialog.open_now.click()
    assert not dialog.problem.text() and dialog.create.isEnabled()
    doc = tomllib.loads(dialog.preview.toPlainText())["devices"]["psu"]
    assert doc == {"driver": "mydriver:PowerSupply", "path": "nowhere", "lazy": True,
                   "kwargs": {"path": "/dev/serial/by-id/usb-1"}}


def test_names_freed_in_the_same_edit_can_be_taken(window, tmp_path):
    path = _kwargs(tmp_path)
    dialog = forms.ServerDialog(window, path, select="echo")
    dialog._remove()                                                          # echo goes, and a new echo comes:
    dialog._add()
    _type(dialog.dev_name, "echo")
    dialog.driver.setCurrentText("insthub.sim:SimScope")
    assert tomllib.loads(dialog.preview.toPlainText())["devices"]["echo"] == {"driver": "insthub.sim:SimScope"}
    assert "<code>[devices.echo]</code>" in dialog.removed.text()            # nothing of the old one is kept

    dialog = forms.ServerDialog(window, path, select="echo")
    dialog._remove()
    dialog.list.setCurrentRow(0)
    _type(dialog.dev_name, "echo")                                            # box takes the removed one's name
    assert not dialog.problem.text(), dialog.problem.text()
    text = dialog.preview.toPlainText()
    assert list(tomllib.loads(text)["devices"]) == ["echo"] and "[devices.echo.kwargs]" in text
    assert 'driver = "boxdriver:Box"' in text and "lazy" not in text

    dialog = forms.ServerDialog(window, path, select="box")                   # and two swap their names
    _type(dialog.dev_name, "x")
    dialog.list.setCurrentRow(1)
    _type(dialog.dev_name, "box")
    dialog.list.setCurrentRow(0)
    _type(dialog.dev_name, "echo")
    assert not dialog.problem.text(), dialog.problem.text()
    devices = tomllib.loads(dialog.preview.toPlainText())["devices"]
    assert devices["echo"]["driver"] == "boxdriver:Box" and devices["box"]["driver"] == "insthub.sim:Loopback"
    assert not dialog.removed.text()                                          # renames remove nothing
    dialog.create.click()
    assert tomllib.loads(path.read_text())["devices"] == devices


def test_arguments_stay_in_sight_when_the_driver_changes(window, tmp_path):
    path = _kwargs(tmp_path)
    (tmp_path / "boxdriver.py").write_text(
        "class Box:\n    def __init__(self, port, gain=1, mode='fast', close=None, channels=()):\n        pass\n\n"
        "class BoxV2(Box):\n    pass\n\n"
        "class Other:\n    def __init__(self, port, speed=1):\n        pass\n")
    dialog = forms.ServerDialog(window, path, select="box")
    _type(dialog._arg_edits["gain"], "5")
    dialog.driver.setCurrentText("boxdriver:BoxV2")                           # inherits its constructor:
    assert set(dialog._arg_edits) == {"port", "gain"}                         # what the fields hold stays
    assert dialog._arg_edits["gain"].text() == "5" and "written" in dialog.args_note.text()
    box = tomllib.loads(dialog.preview.toPlainText())["devices"]["box"]
    assert box["gain"] == 5 and box["kwargs"]["port"] == "COM1" and box["driver"] == "boxdriver:BoxV2"
    dialog.driver.setCurrentText("boxdriver:Box")                             # its own fields again
    assert dialog._arg_edits["gain"].text() == "5" and dialog._arg_edits["port"].text() == "COM1"
    assert dialog.extra.toPlainText() == 'close = "shutdown"\nkwargs.extra_thing = 1'   # never rewritten
    dialog.driver.setCurrentText("nomodule:Thing")                            # not readable here: the same
    assert set(dialog._arg_edits) == {"port", "gain"}

    dialog = forms.ServerDialog(window, path, select="box")                   # typed a key at a time ...
    _type(dialog._arg_edits["gain"], "5")
    for i in range(len("boxdriver:"), len("boxdriver:Other") + 1):
        dialog.driver.setCurrentText("boxdriver:Other"[:i])
    typed = dialog.preview.toPlainText()
    dialog = forms.ServerDialog(window, path, select="box")                   # ... or chosen at once: the same
    _type(dialog._arg_edits["gain"], "5")
    dialog.driver.setCurrentText("boxdriver:Other")
    assert typed == dialog.preview.toPlainText()
    assert "gain" not in tomllib.loads(typed)["devices"]["box"] and 'close = "shutdown"' in typed


def test_a_key_given_twice_points_to_the_one_in_effect(window, tmp_path):
    (tmp_path / "boxdriver.py").write_text("class Box:\n    def __init__(self, port, gain=1):\n        pass\n")
    path = tmp_path / "twice.toml"
    path.write_text('[devices.box]\ndriver = "boxdriver:Box"\npath = "."\nport = "COM1"\n'
                    'kwargs = { port = "COM9" }\n')
    dialog = forms.ServerDialog(window, path)
    port = dialog._arg_edits["port"]
    assert port.text() == "COM9" and not port.isReadOnly()                    # kwargs wins: its field is it
    assert dialog.extra.toPlainText() == 'port = "COM1"'


def test_renamed_and_added_under_the_old_name_and_other_small_things(window, tmp_path):
    path = _kwargs(tmp_path)
    dialog = forms.ServerDialog(window, path, select="echo")
    _type(dialog.dev_name, "echo_old")                                        # keep the old one under a new name
    dialog._add()
    _type(dialog.dev_name, "echo")                                            # and add a new one
    dialog.driver.setCurrentText("insthub.sim:SimScope")
    assert not dialog.problem.text(), dialog.problem.text()
    devices = tomllib.loads(dialog.preview.toPlainText())["devices"]
    assert devices["echo_old"]["lazy"] is True and devices["echo"] == {"driver": "insthub.sim:SimScope"}
    assert not dialog.removed.text()

    path.write_text('[devices.device_psu]\ndriver = "insthub.sim:Loopback"\n')
    dialog = forms.ServerDialog(window, path)
    _choose(dialog, "synth")                                                  # an existing device keeps its name
    assert dialog.dev_name.text() == "device_psu"
    dialog._add()
    _choose(dialog, "synth")                                                  # a new device1 is named after it
    assert dialog.dev_name.text() == "synth"

    path.write_text('[server]\nname = "bare"\n')                              # no devices, no [devices]
    dialog = forms.ServerDialog(window, path)
    dialog.name.setText("bare2")
    assert not dialog.removed.text()


def test_a_new_port_keeps_the_address_and_the_preview_keeps_its_place(window, tmp_path):
    path = tmp_path / "n.toml"
    path.write_text('[server]\nname = "n"\ntcp = "192.168.1.5:8765"   # the lab network only\n\n'
                    + "".join(f'[devices.d{i}]\ndriver = "insthub.sim:Loopback"\n\n' for i in range(40)))
    dialog = forms.ServerDialog(window, path, select="d39")
    dialog.resize(1200, 780)
    dialog.show()
    dialog.port.setValue(8766)
    assert 'tcp = "192.168.1.5:8766"   # the lab network only' in dialog.preview.toPlainText()
    dialog.port.setValue(8765)
    bar = dialog.preview.verticalScrollBar()
    dialog.open_now.click()                                                   # a change at the bottom: shown
    assert spin(1, lambda: bar.value() > 0)
    at = bar.maximum()
    bar.setValue(at)
    dialog.extra.setPlainText("reconnect_interval = 2")                       # more, below it: it stays there
    assert bar.value() == at
    bar.setValue(0)
    dialog.name.setText("n2")                                                 # a change at the top: shown
    assert bar.value() == 0
    dialog.list.setCurrentRow(20)
    dialog.open_now.click()                                                   # then one further down: shown too
    assert spin(1, lambda: bar.value() > 0)
    dialog.hide()


def test_saving_when_the_file_vanished_or_changed(window, tmp_path, monkeypatch):
    path = _box(tmp_path)
    warned = []
    monkeypatch.setattr(forms.QtWidgets.QMessageBox, "warning", lambda *a: warned.append(a[2]))
    dialog = forms.ServerDialog(window, path)
    dialog.name.setText("rig2")
    path.unlink()
    dialog.create.click()                                                         # no crash: it says why
    assert warned and "Cannot read" in warned[0] and not path.exists()
    path.write_text(TOUCHY.replace("# the box", "# changed meanwhile"))
    monkeypatch.setattr(window, "confirm", lambda *a: True)                       # Save over them
    shown = dialog.preview.toPlainText()
    dialog.create.click()
    assert path.read_text() == shown                                              # exactly what was shown


def test_only_insthub_configs_are_edited(window, tmp_path):
    assert service.served(["python3", "srv.py", "settings.toml"]) == "srv.py"       # its own settings: not ours
    assert service.served(["/v/bin/python", "-m", "insthub", "serve", "lab.toml"]) == "lab.toml"
    assert service.served(["python3", "-X", "dev", "-W", "ignore", "-u", "srv.py"]) == "srv.py"
    assert service.served([]) is None
    other = tmp_path / "devices.toml"
    other.write_text('[devices]\nscope = "tcp://h:1"\n')
    with pytest.raises(ValueError, match="not an insthub server"):
        forms.ServerDialog(window, other)
    empty = tmp_path / "empty.toml"
    empty.write_text('[server]\nname = "x"\n')
    dialog = forms.ServerDialog(window, empty)                                     # no devices: none made up
    assert dialog.devices == [] and not dialog.device_editor.isEnabled()
    dialog.name.setText("y")
    assert 'name = "y"' in dialog.preview.toPlainText() and dialog.create.isEnabled()


def test_editing_restarts_the_server_that_reads_the_config(window, tmp_path, monkeypatch):
    path = tmp_path / "edited.toml"
    path.write_text('[server]\nname = "edited"\n\n[devices.scope]\ndriver = "insthub.sim:SimScope"\n')
    window.start_server([sys.executable, "-m", "insthub", "serve", str(path)], "edited", cwd=tmp_path)
    try:
        assert spin(15, lambda: word(window, "device", "local:edited", "scope") == "connected")
        s = window.servers["local:edited"]
        assert window.started_here(s) and inventory.server_file(s) == path
        opened = []
        monkeypatch.setattr(forms.ServerDialog, "exec", lambda self: opened.append(self))
        window.edit_config("local:edited", "scope")                         # what "Edit in its config..." does
        dialog, = opened
        assert dialog.then.currentData() == dialog.RESTART and dialog.create.text().startswith("Save")
        dialog._arg_edits["points"].setText("64")
        dialog._arg_edits["points"].textEdited.emit("64")
        assert dialog.create.text() == "Save and restart"
        first = s.pid
        dialog.create.click()
        assert spin(20, lambda: "local:edited" in window.servers and window.servers["local:edited"].pid
                    not in (None, first) and word(window, "device", "local:edited", "scope") == "connected")
        assert "points = 64" in path.read_text()
        assert insthub.device("scope").get_waveform().volts.shape == (64,)   # the new config is in effect
        assert "server 'edited' stops: asked by " in inventory.server_log("edited").read_text()  # (not SIGTERM)
        assert window.servers["local:edited"].entry["started_by"] == "window"   # (a later window restarts it too)
    finally:
        for proc in window._spawned:
            proc.process.terminate()
            proc.process.wait(10)


def test_editing_a_service_config_starts_it(window, monkeypatch, tmp_path):
    path = tmp_path / "rig.toml"
    path.write_text('[devices.echo]\ndriver = "insthub.sim:Loopback"\n')
    monkeypatch.setattr(service, "units", lambda: [{"name": "rig", "state": "inactive", "sub": "dead", "pid": None,
                                                    "enabled": False, "unit": "u",
                                                    "command": f'"python" "-m" "insthub" "serve" "{path}"'}])
    started = []
    monkeypatch.setattr(service, "start", lambda name: started.append(name))
    assert spin(5, lambda: "service:rig" in window.servers)
    dialog = forms.ServerDialog(window, path, server=window.servers["service:rig"])
    assert dialog.then.currentData() == dialog.RESTART and "Start the service" in dialog.then.currentText()
    dialog.open_now.click()
    assert dialog.create.text() == "Save and start"
    dialog.create.click()
    assert spin(3, lambda: started == ["rig"]) and "lazy = true" in path.read_text()


def test_drivers_are_read_without_running_them(tmp_path):
    (tmp_path / "psu.py").write_text(
        "raise SystemExit('imported!')\n"                                    # reading it must not run it
        "class PowerSupply:\n"
        "    def __init__(self, port, baud=9600, *, name='x', timeout=1.0, mode='CV'):\n"
        "        pass\n"
        "class _Helper:\n    pass\n"
        "class Plain:\n    pass\n")
    assert forms.classes_in((tmp_path / "psu.py").read_text()) == {
        "PowerSupply": [("port", None, False), ("baud", "9600", False), ("timeout", "1.0", False),
                        ("mode", "CV", True)], "Plain": []}
    assert forms.constructor_args("psu:PowerSupply", str(tmp_path))[0] == ("port", None, False)
    assert forms.constructor_args("psu:PowerSupply", "") is None             # where is it? unknown
    assert forms.constructor_args("insthub.sim:SimScope") == [("points", "1000", False), ("latency", "0.0", False)]
    spec = forms.DeviceSpec("psu", "psu:PowerSupply", str(tmp_path), args={"port": "COM3", "baud": "19200",
                                                                          "mode": "1"}, texts={"mode"},
                            extra="# a comment\nretries = 3")
    assert spec.table() == {"driver": "psu:PowerSupply", "path": str(tmp_path), "port": "COM3", "baud": 19200,
                            "mode": "1", "retries": 3}
    with pytest.raises(ValueError, match="key = value"):
        forms.DeviceSpec("psu", "psu:PowerSupply", extra="retries").table()
    with pytest.raises(ValueError, match="module:Class"):
        forms.DeviceSpec("psu", "PowerSupply").table()


def test_devices_on_another_computer_are_added_to_devices_toml(window):
    with insthub.Server("far", [sim.Loopback("echo")], tcp=0) as server:
        address = server.addresses[1]
        dialog = forms.RemoteDialog(window)
        dialog.where.setText("nowhere")
        dialog.ask()
        assert "host:port" in dialog.status.text()
        dialog.where.setText(address.removeprefix("tcp://"))
        dialog.ask()
        assert spin(5, lambda: dialog.list.count() == 1)
        item = dialog.list.item(0)
        if "runs here" in item.text():                                  # found here first: not ticked for you
            assert item.checkState() == qt.QtCore.Qt.CheckState.Unchecked and not dialog.add.isEnabled()
            item.setCheckState(qt.QtCore.Qt.CheckState.Checked)
        assert "“far”" in dialog.status.text() and dialog.add.text() == "Add 1 device"
        dialog.add.click()
        assert registry.static_devices() == {"echo": address}
        assert "echo added to" in window.toast.text()


def test_theme_follows_the_setting(window):
    window.show_page("settings")
    page = window.settings_page
    page.theme.setCurrentIndex(page.theme.findData("dark"))
    assert ui.current() is ui.DARK and ui.DARK.window in window.styleSheet()
    assert window.settings.value("theme") == "dark"
    page.theme.setCurrentIndex(page.theme.findData("light"))
    assert ui.current() is ui.LIGHT and ui.LIGHT.window in window.styleSheet()


def test_extension_folders_are_added_and_removed_in_settings(window, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("INSTHUB_EXTENSIONS")
    good, broken = tmp_path / "good", tmp_path / "broken"
    for folder, api in ((good, 1), (broken, 9)):
        (folder / ".venv" / "bin").mkdir(parents=True)
        (folder / ".venv" / "bin" / "python").write_text("")
        (folder / "insthub-extension.toml").write_text(f'[extension]\nid = "{folder.name}"\ntitle = "The '
                                                       f'{folder.name} one"\napi = {api}\n')
    page = window.settings_page
    rows = lambda: [(r.findChildren(qt.QtWidgets.QLabel)[0].text(), r.hint.text())
                    for r in (page.ext_rows.itemAt(i).widget() for i in range(page.ext_rows.count()))]
    window.show_page("settings")
    assert spin(3, lambda: [t for t, _ in rows()] == ["Simulated instruments"])
    assert "comes with insthub" in rows()[0][1]
    for folder in (good, broken):
        monkeypatch.setattr(qt.QtWidgets.QFileDialog, "getExistingDirectory", lambda *a, f=folder: str(f))
        page._add_extension()
    assert spin(3, lambda: [t for t, _ in rows()] == ["Simulated instruments", "The good one", "The broken one"])
    assert "in your list" in rows()[1][1] and "written for a newer insthub" in rows()[2][1]  # broken: says why
    remove = page.ext_rows.itemAt(1).widget().findChildren(qt.QtWidgets.QPushButton)[0]
    remove.click()
    assert spin(3, lambda: [t for t, _ in rows()] == ["Simulated instruments", "The broken one"])
    assert extensions.listed_folders() == [str(broken)]


def test_every_page_paints_in_both_themes(window, tmp_path):
    window.resize(1100, 720)
    window.show()
    path = write_recipes("lab.py", LAB_RECIPES)
    code = window.recipes_page.view.code
    colours = {}

    def keyword_colour(box=code, line=0):  # (of `def`, the first word of the recipe's code)
        formats = box.document().findBlockByNumber(line).layout().formats()
        return next(r.format.foreground().color().name() for r in formats if r.start == 0)

    file = window.edit_file(path, 7, kind="recipes")                         # a file in a window of its own too
    file_colours = {}

    with insthub.Server("t", [*sim.devices(), Lamp("lamp")], tcp=0) as server:
        server.device("synth").rf(True)
        sub = server.device("sa").subscribe("trace")
        assert spin(8, lambda: word(window, "device", "local:t", "sa") == "connected"
                    and window.servers["local:t"].previews.get("sa") is not None)
        for theme in ("light", "dark"):
            window.settings.setValue("theme", theme)
            window.apply_theme()
            for show in (lambda: window.show_page("devices"), lambda: window.open_device("local:t", "sa"),
                         lambda: window.open_device("local:t", "lamp"), lambda: window.show_page("servers"),
                         lambda: window.open_server("local:t"), lambda: window.show_page("recipes"),
                         lambda: open_recipe(window, "tune"),  # (its code, in colour)
                         lambda: window.show_page("agents"), lambda: window.show_page("settings")):
                show()
                spin(0.2)
                assert not window.grab().isNull()
            colours[theme] = keyword_colour()
            assert not file.grab().isNull()
            file_colours[theme] = keyword_colour(file.code, 6)               # (line 7: def tune)
        assert colours["light"] != colours["dark"]                           # (recoloured with the theme)
        assert file_colours == colours
        for dialog in (forms.ServerDialog(window), forms.ServiceDialog(window), forms.RemoteDialog(window)):
            dialog.show()
            spin(0.1)
            assert not dialog.grab().isNull()
            dialog.close()
        sub.close()


def test_grid_and_figures():
    qt.application()
    host = qt.QtWidgets.QWidget()
    grid = ui.GridFlow(host, min_width=250)
    tiles = [ui.Tile(parent=host) for _ in range(5)]
    for tile in tiles:
        grid.addWidget(tile)
    assert grid.columns(1000) == 3 and grid.columns(200) == 1
    assert grid.heightForWidth(1000) == 2 * ui.Tile.HEIGHT + 14             # 3 + 2
    tiles[0].hide()
    assert grid.heightForWidth(800) == 2 * ui.Tile.HEIGHT + 14              # 4 left, 3 to a row at 800
    grid.set_order(list(reversed(tiles)))
    assert grid.itemAt(0).widget() is tiles[-1]
    assert [ui.format_value(v) for v in (True, 3, 1000.0, 0.001, 2.5e9, 1e-7, [480, 640], "x")] == \
        ["on", "3", "1000", "0.001", "2.5e9", "1e-7", "480 × 640", "x"]


def test_a_second_start_hands_the_window_its_activation_token(monkeypatch):
    """The dock hands each start an activation token and shows insthub as starting until a window uses
    it: a second start, which only knocks, passes its own on to the window it brings up."""
    qt.application()
    first = manager._single_instance(tray_only=False)
    held, shown = [], []
    monkeypatch.setattr(systray, "_set_activation_token", held.append)
    manager._answer_knocks(first, types.SimpleNamespace(bring_up=lambda: shown.append(list(held))))
    try:
        monkeypatch.setenv("XDG_ACTIVATION_TOKEN", "from-the-dock")
        assert manager._single_instance(tray_only=False) is None
        assert spin(3, lambda: shown) and shown == [["from-the-dock"]]          # held before it came up
        monkeypatch.delenv("XDG_ACTIVATION_TOKEN")
        assert manager._single_instance(tray_only=False) is None
        assert spin(3, lambda: len(shown) == 2) and held == ["from-the-dock"]  # none: up all the same
    finally:
        first.close()


def test_one_window_per_screen(monkeypatch):
    screen = manager._screen
    assert screen("wayland", ":0") == screen("xcb", ":0") == screen("xcb", "unix:1") == screen("offscreen", "") == ""
    assert screen("xcb", "localhost:10.0") == "-localhost_10.0"         # what `ssh -X` sets
    qt.application()
    here = manager._single_instance(tray_only=False)
    try:
        monkeypatch.setattr(manager, "_screen", lambda platform, display: "-localhost_10.0")
        there = manager._single_instance(tray_only=False)                # shown through ssh: a window of its own
        assert there is not None and there.isListening()
        there.close()
    finally:
        here.close()


def test_command_names():
    name = inventory.command_name
    assert name(["/venv/bin/python", "-u", "experiment.py", "--fast"]) == "experiment.py --fast"
    assert name(["/venv/bin/python", "/venv/bin/insthub", "view", "scope"]) == "insthub view scope"
    assert name(["python3", "-m", "insthub", "-a", "ipc:///run/x.sock", "view", "scope"]) == "insthub view scope"
    assert name(["python", "-m", "ipykernel_launcher", "-f", "kernel.json"]) == "Jupyter kernel"
    assert name(["/opt/vendor/bin/scopeapp"]) == "scopeapp"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux desktop launchers")
def test_launcher(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    (tmp_path / "Desktop").mkdir()
    monkeypatch.setattr(launcher, "desktop_dir", lambda: tmp_path / "Desktop")
    assert cli.main(["gui", "--install"]) == 0
    menu = tmp_path / "data" / "applications" / "insthub.desktop"
    shortcut = tmp_path / "Desktop" / "insthub.desktop"
    icon = tmp_path / "data" / "icons" / "hicolor" / "scalable" / "apps" / "insthub.svg"
    assert menu.is_file() and shortcut.is_file() and icon.read_bytes() == launcher.ICON.read_bytes()
    text = menu.read_text()
    assert f'Exec="{sys.executable}" "-m" "insthub" "gui"' in text and f"Icon={icon}" in text
    assert os.access(shortcut, os.X_OK)
    if shutil.which("desktop-file-validate"):
        result = subprocess.run(["desktop-file-validate", str(menu)], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
    assert "applications menu" in capsys.readouterr().out
    assert "StartupNotify=true" in text  # (the desktop shows it as starting until its window comes up)
    launcher.set_autostart(True)
    autostart = launcher.autostart_path()
    assert autostart == tmp_path / "config" / "autostart" / "insthub.desktop"
    assert "StartupNotify=false" in autostart.read_text()  # to the tray: no window comes up
    if shutil.which("desktop-file-validate"):
        result = subprocess.run(["desktop-file-validate", str(autostart)], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
    assert cli.main(["gui", "--uninstall"]) == 0
    assert not menu.exists() and not shortcut.exists() and not icon.exists() and not autostart.exists()


def _windows(monkeypatch) -> dict:
    """Windows, with a registry of its own (winreg as far as launcher.py uses it): {(key, name): value}."""
    values = {}

    def query(key, name):
        if (key, name) not in values:
            raise FileNotFoundError(2, "The system cannot find the file specified")
        return values[key, name], 1

    def delete(key, name):
        if values.pop((key, name), None) is None:
            raise FileNotFoundError(2, "The system cannot find the file specified")

    winreg = types.SimpleNamespace(
        HKEY_CURRENT_USER="HKCU", REG_SZ=1, KEY_SET_VALUE=2, QueryValueEx=query, DeleteValue=delete,
        OpenKey=lambda root, path, *access: contextlib.nullcontext((root, path)),
        CreateKey=lambda root, path: contextlib.nullcontext((root, path)),
        SetValueEx=lambda key, name, reserved, kind, value: values.__setitem__((key, name), value))
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    monkeypatch.setattr(sys, "platform", "win32")
    return values


def test_start_at_login_on_windows(window, monkeypatch, tmp_path):
    """A value of the Run key in the registry, which runs the window in the tray with pythonw.exe (no console
    window), quoted as Windows reads a command line. Turned off in Startup apps, it is off until it is turned on
    here. The tray menu and Settings offer it, as on Linux; Settings offers no file to open for its own
    settings, which Qt keeps in the registry there."""
    values = _windows(monkeypatch)
    run = (("HKCU", launcher.RUN_KEY), "insthub")
    python = tmp_path / "Program Files" / "Python" / "python.exe"
    python.parent.mkdir(parents=True)
    monkeypatch.setattr(sys, "executable", str(python))
    assert not launcher.autostart()
    launcher.set_autostart(True)
    assert launcher.autostart() and values[run] == f'"{python}" -m insthub gui --tray'   # (no pythonw.exe there)
    (python.parent / "pythonw.exe").touch()
    launcher.set_autostart(True)
    assert values[run] == f'"{python.parent / "pythonw.exe"}" -m insthub gui --tray'
    approved = (("HKCU", launcher.APPROVED_KEY), "insthub")
    values[approved] = b"\x03" + bytes(11)                                  # turned off in Startup apps
    assert not launcher.autostart() and run in values
    launcher.set_autostart(True)                                             # on again: Startup apps's choice goes
    assert launcher.autostart() and approved not in values
    launcher.set_autostart(False)
    launcher.set_autostart(False)                                            # (not set: nothing to remove)
    assert not launcher.autostart() and run not in values

    page, tray = pages.SettingsPage(window), systray._Tray(window)
    assert not page.login_row.isHidden() and page.menu_row.isHidden()      # (the applications menu: Linux's)
    settings = page.paths["settings"].parentWidget()
    assert not [b.text() for b in settings.findChildren(qt.QtWidgets.QPushButton) if not b.isHidden()]
    next(a for a in tray.menu.actions() if a.text() == "Start at login, in the tray").trigger()
    tray.hide()
    assert launcher.autostart()
    values[approved] = b"\x03" + bytes(11)
    assert launcher.uninstall() == [rf"HKEY_CURRENT_USER\{launcher.RUN_KEY}\insthub"]   # (also when turned off)
    assert values == {} and launcher.uninstall() == []


def test_start_at_login_that_cannot_be_changed_is_said(window, monkeypatch):
    """(A folder of another user's, as some installers leave ~/Library/LaunchAgents.) The switch on Settings
    and the tray's item show what is so; the window goes on."""
    said = []
    monkeypatch.setattr(window, "say", lambda text, ms=5000: said.append(text))
    monkeypatch.setattr(launcher, "autostart", lambda: False)
    monkeypatch.setattr(launcher, "set_autostart",
                        lambda on: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
    window.show_page("settings")
    page = window.settings_page
    page.login.click()
    assert not page.login.isChecked()
    assert said == ["Cannot change whether this window starts at login: [Errno 13] Permission denied"]
    tray = systray._Tray(window)
    next(a for a in tray.menu.actions() if a.text() == "Start at login, in the tray").trigger()
    tray.hide()
    assert len(said) == 2


def test_start_at_login_on_macos(window, monkeypatch, tmp_path):
    """A LaunchAgent in ~/Library/LaunchAgents, which runs the window in the tray with this Python."""
    monkeypatch.setattr(sys, "platform", "darwin")
    for home in ("HOME", "USERPROFILE"):                                     # (where ~ is, on POSIX and on Windows)
        monkeypatch.setenv(home, str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))             # (uninstall looks for Linux's launcher)
    monkeypatch.setattr(launcher, "desktop_dir", lambda: None)
    agent = tmp_path / "Library" / "LaunchAgents" / "io.github.tim4431.insthub.gui.plist"
    assert launcher.autostart_path() == agent and not launcher.autostart()
    page = pages.SettingsPage(window)
    assert not page.login_row.isHidden() and page.menu_row.isHidden()
    page.login.click()
    assert launcher.autostart() and plistlib.loads(agent.read_bytes()) == {
        "Label": "io.github.tim4431.insthub.gui", "RunAtLoad": True, "ProcessType": "Interactive",
        "ProgramArguments": [sys.executable, "-m", "insthub", "gui", "--tray"]}
    assert launcher.uninstall() == [agent] and not agent.exists() and not launcher.autostart()


def test_the_files_of_settings_are_those_of_this_computer(window, monkeypatch):
    """autostart.toml, which Edit makes (a list of no server) and opens; the folder of the background
    services only where there are systemd user services, as New server's choice of one."""
    window.show_page("settings")
    page = window.settings_page
    path = inventory.autostart_file()
    assert str(path) in page.paths["autostart"].text() and not path.exists()
    row = page.paths["autostart"].parentWidget()
    next(b for b in row.findChildren(qt.QtWidgets.QPushButton) if b.text() == "Edit").click()
    ed = editor_of(window, path)
    assert ed.code.toPlainText().startswith("# Servers the insthub window starts when it opens")
    assert inventory.autostart_servers() == {}
    services = page.paths["services"].parentWidget()
    for units, shown in ((list, True), (lambda: (_ for _ in ()).throw(service.BusError("no systemd")), False)):
        monkeypatch.setattr(service, "units", units)                         # (list: systemd, and no unit)
        assert spin(3, lambda shown=shown: window._systemd == shown)
        window.show_page("settings")
        assert services.isHidden() != shown
        dialog = forms.ServerDialog(window)
        assert (dialog.then.findData(dialog.SERVICE) >= 0) == shown
        dialog.close()


def test_the_log_of_a_server_without_a_journal_or_a_log_file(window, monkeypatch):
    """Also when the window started a server of that name before (its output stays where the temporary folder
    is not emptied at logout, as on Windows and macOS)."""
    inventory.server_log("t").write_text("--- 2026-01-01 09:00:00: what an earlier t wrote\n")
    with insthub.Server("t", [sim.Loopback()], tcp=0):                     # started by hand: not that output
        assert spin(5, lambda: word(window, "server", "local:t") == "running")
        logging.getLogger("insthub.loopback").warning("something to read in the window")
        window.open_server("local:t")
        page = window.server_page
        assert spin(3, lambda: not page.logs.isHidden())
        page.logs.click()
        dialog = window._logs["logs:" + window.servers["local:t"].address]
        assert spin(5, lambda: "WARNING insthub.loopback: something to read in the window" in dialog.text.toPlainText())
        dialog.hide()
    monkeypatch.setattr(insthub.server, "FEATURES", insthub.server.FEATURES - {"logs"})   # an older insthub
    with insthub.Server("old", [sim.Loopback()], tcp=0):
        assert spin(5, lambda: word(window, "server", "local:old") == "running")
        window.open_server("local:old")
        assert spin(3, lambda: window.server_page.server.probe is not None) and window.server_page.logs.isHidden()


def test_a_server_started_here_that_fails_says_why(window, monkeypatch):
    said = []
    monkeypatch.setattr(window, "say", lambda text, ms=5000: said.append(text))
    code = "import sys; print('error: [devices.psu] needs a driver'); sys.exit(1)"
    window.start_server([sys.executable, "-c", code], "broken")
    assert spin(10, lambda: any("broken ended with an error: error: [devices.psu] needs a driver" in t
                                for t in said)), said


def test_a_device_is_added_from_its_servers_page_and_tiles_say_where_they_are(window, monkeypatch, tmp_path):
    path = tmp_path / "rig.toml"
    path.write_text('# the rig\n[devices.echo]\ndriver = "insthub.sim:Loopback"\n')
    unit = {"name": "rig", "state": "inactive", "sub": "dead", "pid": None, "enabled": False, "unit": "u",
            "command": f'"python" "-m" "insthub" "serve" "{path}"'}
    monkeypatch.setattr(service, "units", lambda: [unit])
    started = []
    monkeypatch.setattr(service, "start", lambda name: started.append(name))
    opened = []
    monkeypatch.setattr(forms.ServerDialog, "exec", lambda self: opened.append(self))
    assert spin(5, lambda: "service:rig" in window.servers)
    window.open_server("service:rig")
    page = window.server_page
    assert not page.add_tile.isHidden() and "rig.toml" in page.add_tile.detail
    page.add_tile.clicked.emit()                                               # the tile ...
    dialog, = opened
    assert dialog.windowTitle() == "Add a device to rig.toml"
    assert [d.name for d in dialog.devices] == ["echo", "device1"] and dialog.current().name == "device1"
    dialog.driver.setCurrentText("insthub.sim:SimScope")
    assert dialog.dev_name.text() == "scope"                                   # a new device1 is named after it
    _type(dialog.dev_description, "the one on the optics table")
    dialog.create.click()
    doc = tomllib.loads(path.read_text())
    assert path.read_text().startswith("# the rig\n") and doc["devices"]["echo"] == {"driver": "insthub.sim:Loopback"}
    assert doc["devices"]["scope"] == {"driver": "insthub.sim:SimScope", "description": "the one on the optics table"}
    assert spin(3, lambda: started == ["rig"])                                 # ... then it starts
    window.add_device_dialog()                                                 # ... and the Add menu's item
    assert len(opened) == 2 and opened[1].current().was is None
    reopened = forms.ServerDialog(window, path)
    assert reopened.dev_description.text() == "" and reopened.devices[1].description == "the one on the optics table"


class Scpi:
    """SCPI class used to access an instrument over the network."""

    def __init__(self, host, port=5000):
        pass


def test_tiles_say_where_each_device_is_and_what_it_is(window):
    rp = insthub.wrap(Scpi, "rp", kwargs={"host": "10.0.0.5"})
    rp.description = "the one on the optics table"
    with insthub.Server("t", [rp, insthub.wrap(Scpi, "rp2", kwargs={"host": "10.0.0.6"})]):
        assert spin(5, lambda: "local:t" in window.servers and window.servers["local:t"].device("rp2"))
        s = window.servers["local:t"]
        view = pages.device_view(s, "rp")
        assert view.subtitle == "Scpi · 10.0.0.5 · t" and view.message == "the one on the optics table"
        assert pages.device_view(s, "rp", server_shown=False).subtitle == "Scpi · 10.0.0.5"   # on its server's page
        assert pages.device_view(s, "rp2").message == Scpi.__doc__                # no description: its docstring
        window.open_device("local:t", "rp")
        assert "10.0.0.5" in window.device_page.header.subtitle.text()
        window.show_page("devices")
        window.devices_page.search.setText("10.0.0.6")                           # found by its address
        tiles = window.devices_page.tiles
        assert spin(3, lambda: not tiles["local:t", "rp2"].isHidden() and tiles["local:t", "rp"].isHidden())


def test_the_dialog_warns_when_a_driver_has_a_python_of_its_own(window, monkeypatch, tmp_path):
    drv = tmp_path / "drv"
    (drv / ".venv" / "bin").mkdir(parents=True)
    (drv / ".venv" / "bin" / "python").write_text("")
    (drv / "box.py").write_text("class Box:\n    def __init__(self, port):\n        pass\n")
    path = tmp_path / "rig.toml"
    path.write_text('[devices.echo]\ndriver = "insthub.sim:Loopback"\n')
    monkeypatch.setattr(service, "units", lambda: [{"name": "rig", "state": "inactive", "sub": "dead", "pid": None,
                                                    "enabled": False, "unit": "u",
                                                    "command": f'"/srv/py/bin/python" "-m" "insthub" "serve" "{path}"'}])
    assert spin(5, lambda: "service:rig" in window.servers)
    dialog = forms.ServerDialog(window, path, server=window.servers["service:rig"], add=True)
    assert dialog.driver_note.isHidden()
    dialog.dev_folder.setText(str(drv))
    dialog.driver.setCurrentText("box:Box")
    assert not dialog.driver_note.isHidden() and str(drv / ".venv" / "bin" / "python") in dialog.driver_note.text()
    assert "/srv/py/bin/python" in dialog.driver_note.text() and "New server" in dialog.driver_note.text()


def test_a_driver_without_arguments_does_not_get_the_last_ones(window):
    dialog = forms.ServerDialog(window)                                       # New server: SimScope
    _type(dialog._arg_edits["points"], "2")
    dialog.driver.setCurrentText("insthub.sim:Loopback")                      # takes none: nothing of SimScope's
    assert dialog._arg_edits == {} and "takes no arguments" in dialog.args_note.text()
    assert "points" not in dialog.preview.toPlainText()


def test_the_preview_marks_the_right_line_with_unusual_characters(window, tmp_path):
    path = tmp_path / "odd.toml"
    path.write_text('# a no-break space and a line separator\n[devices.box]\ndriver = "insthub.sim:SimScope"\n'
                    'points = 100\n')
    dialog = forms.ServerDialog(window, path)
    _type(dialog._arg_edits["points"], "64")
    marks = dialog.preview.extraSelections()
    assert [m.cursor.block().text() for m in marks] == ["points = 64"]


def test_a_restarted_server_is_followed_under_a_new_key(window, monkeypatch):
    class S:
        def __init__(self, key, pid, unit=None, devices=("echo",)):
            self.key, self.name, self.pid, self.origin = key, key.split(":")[1], pid, key.split(":")[0]
            self.service, self.devices = ({"name": unit} if unit else None), list(devices)
            self.probe = self.error = None

        def device_names(self):
            return self.devices

    for page in (window.sidebar, window.devices_page, window.servers_page):
        monkeypatch.setattr(page, "sync", lambda *a, **kw: None)
    shown = []
    monkeypatch.setattr(window.server_page, "show_server", lambda s: shown.append(s.key))
    window.restarting["service:rig"] = {"key": "service:rig", "old": None, "proc": None, "unit": "rig"}
    window._detail = ("server", "service:rig")                               # Save and start of a stopped service
    window.pages.setCurrentWidget(window.server_page)
    monkeypatch.setattr(window, "servers", {"local:rig": S("local:rig", 99, unit="rig")})
    window.render()
    assert window._detail == ("server", "local:rig") and shown == ["local:rig"] and not window.restarting

    opened = []                                                               # from a device's page: back to it
    monkeypatch.setattr(window, "open_device", lambda key, name, ask=True: opened.append((key, name, ask)))
    window.restarting["local:rig"] = {"key": "local:rig", "old": 99, "proc": None, "unit": "rig"}
    window._detail = ("device", "local:rig", "echo")
    window.pages.setCurrentWidget(window.device_page)
    monkeypatch.setattr(window, "servers", {})
    window.render()
    assert window.pages.currentWidget() is window.devices_page and window._follow == ("local:rig", "echo")
    monkeypatch.setattr(window, "servers", {"local:rig": S("local:rig", 100, unit="rig")})
    window.render()
    assert opened == [("local:rig", "echo", False)] and window._follow is None  # (not asking)


STALE = "RestartSec=2, now 5; without StartLimitIntervalSec=300, StartLimitBurst=5"  #: what an old unit says


def _units(*extra, stale=STALE):
    """service.units() for a running service "t" (this process: the server of the test), and `extra`."""
    unit = {"enabled": True, "command": '"python" "-m" "insthub" "serve" "t.toml"', "unit": "u", "restarts": 0,
            "unchecked": None}
    return lambda: [{**unit, "name": "t", "state": "active", "sub": "running", "pid": os.getpid(), "stale": stale},
                    *({**unit, "pid": None, "stale": stale, **u} for u in extra)]


def test_update_on_a_service_s_page_and_card_runs_service_update(monkeypatch):
    """Its page says what is old about its unit, even while its code is current; Update (beside Restart,
    and in its card's menu) asks, then runs service.update on a worker, and says what came of it."""
    monkeypatch.setattr(service, "units", _units())
    updated = []

    def update(names, **kwargs):
        updated.append((names, threading.current_thread() is threading.main_thread()))  # (never the GUI thread)
        return [service.Update("t", "active", STALE, plan=["rewrite", "restart"], done=["rewrite", "restart"],
                               pid=4242)]

    monkeypatch.setattr(service, "update", update)
    qt.application()
    with insthub.Server("t", [sim.Loopback()]):
        window = manager.Manager(refresh_ms=150)
        asked, said = [], []
        monkeypatch.setattr(window, "confirm", lambda *a: asked.append(a) or True)
        monkeypatch.setattr(window, "say", lambda text, ms=5000: said.append(text))
        try:
            assert spin(5, lambda: "local:t" in window.servers and window.servers["local:t"].probe)
            window.open_server("local:t")
            page = window.server_page
            assert spin(3, lambda: not page.update_button.isHidden()) and not page.restart.isHidden()
            assert page.update_button.toolTip() == "Write its unit anew and restart it (it asks first)"
            assert f"Its unit is out of date: {STALE}." in page.unit.text() and "and restarts it." in page.unit.text()
            assert page.code.isHidden()                                       # (its code is current)
            assert pages.server_view(window.servers["local:t"]).badge == pages.OUTDATED
            shown = []
            monkeypatch.setattr(qt.QtWidgets.QMenu, "exec", lambda self, *a: shown.extend(a.text() for a in self.actions()))
            window.server_menu("local:t", None)
            assert "Update" in shown
            s = window.servers["local:t"]                                     # its code older too: one Update does
            page.show_server(dataclasses.replace(s, probe={**s.probe, "outdated": ["t.py changed since it started"]}))
            assert "<a href='update'>Update</a> loads the new code and writes its unit anew." in page.code.text()
            with pytest.MonkeyPatch.context() as mp:                          # both, with one restart
                mp.setattr(window, "update_servers", lambda servers: asked.append([x.name for x in servers]))
                page.code.linkActivated.emit("update")
            assert asked == [["t"]]
            asked.clear()
            page.show_server(s)
            page.update_button.click()
            question = (f"t: write its unit anew and restart it (its unit: {STALE})\n\nPrograms using a server that "
                        "restarts get an error for calls under way, then reconnect by themselves.")
            assert asked == [("Update t?", question, "Update")]
            assert spin(3, lambda: updated == [(["t"], False)] and any("insthub-t: wrote" in t for t in said))
            assert "insthub-t: wrote its unit anew and restarted it (pid 4242)" in said
            assert "local:t" in window.restarting                             # its page comes back after the restart
            page.update_button.click()                                        # meanwhile: not again
            assert len(asked) == 1
            del window.restarting["local:t"]
            warned = []
            monkeypatch.setattr(manager.QtWidgets.QMessageBox, "warning", lambda *a: warned.append(a[2]))
            monkeypatch.setattr(service, "update", lambda names, **kw: [service.Update(
                "t", "active", STALE, plan=["rewrite", "restart"], error="its Python, /old/python, is gone")])
            page.unit.linkActivated.emit("update")                            # the Unit row's link does the same
            assert spin(3, lambda: warned) and "t: its unit is out of date" in warned[0]
            assert "error: its Python, /old/python, is gone" in warned[0] and "local:t" not in window.restarting
        finally:
            window.close()
            spin(0.1)


def test_update_all_asks_once_and_says_what_restarts(monkeypatch):
    monkeypatch.setattr(service, "units", _units({"name": "lab", "state": "failed", "sub": "failed"},
                                                 {"name": "hand", "state": "inactive", "sub": "dead", "stale": None,
                                                  "unchecked": "insthub did not write it"}))
    updated = []
    monkeypatch.setattr(service, "update", lambda names, **kw: updated.append(names) or
                        [service.Update(n, plan=["rewrite"], done=["rewrite"]) for n in names])
    qt.application()
    with insthub.Server("t", [sim.Loopback()]):
        window = manager.Manager(refresh_ms=150)
        asked = []
        monkeypatch.setattr(window, "confirm", lambda *a: asked.append(a) or True)
        try:
            window.show_page("servers")
            update_all = window.servers_page.update_all
            assert spin(5, lambda: "service:lab" in window.servers and not update_all.isHidden())
            window.open_server("service:lab")                                 # stopped: written anew, not started
            assert "it does not run, so it is not started." in window.server_page.unit.text()
            window.open_server("service:hand")                                # not judged: it says so, no Update
            assert "Not checked: insthub did not write it, so Update leaves it as it is." in \
                window.server_page.unit.text() and window.server_page.update_button.isHidden()
            window.show_page("servers")
            update_all.click()
            question = (f"t: write its unit anew and restart it (its unit: {STALE})\nlab: write its unit anew (its "
                        f"unit: {STALE})\n\nPrograms using a server that restarts get an error for calls under way, "
                        "then reconnect by themselves.")
            assert asked == [("Update 2 servers?", question, "Update")]
            assert spin(3, lambda: updated == [["t", "lab"]])                 # one service.update for both
            monkeypatch.setattr(service, "units", _units(stale=None))         # all up to date
            assert spin(3, lambda: update_all.isHidden())
        finally:
            window.close()
            spin(0.1)


def test_update_restarts_a_server_the_window_started(window, monkeypatch, tmp_path):
    """A server started in a terminal keeps its sentence, and gets no Update."""
    (tmp_path / "upddev.py").write_text("import insthub\n\nclass Dev(insthub.Device):\n    pass\n")
    dev = config.load_object("upddev:Dev", str(tmp_path))
    with insthub.Server("u", [dev("box")]):
        assert spin(5, lambda: "local:u" in window.servers and window.servers["local:u"].probe)
        s = window.servers["local:u"]
        window.open_server("local:u")
        page = window.server_page
        st = (tmp_path / "upddev.py").stat()
        os.utime(tmp_path / "upddev.py", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        assert spin(5, lambda: "Restart it where you started it to load the new code." in page.code.text())
        assert page.update_button.isHidden() and window.update_plan(s) == []
        monkeypatch.setattr(window, "started_here", lambda s: True)
        assert spin(3, lambda: not page.update_button.isHidden()) and window.update_plan(s) == ["restart"]
        restarted, asked = [], []
        monkeypatch.setattr(window, "restart_server", lambda s, ask=False, **_: restarted.append((s.name, ask)))
        monkeypatch.setattr(window, "confirm", lambda *a: asked.append(a[1]) or True)
        page.update_button.click()
        question = ("u: restart it\n\nPrograms using a server that restarts get an error for calls under way, then "
                    "reconnect by themselves.")
        assert asked == [question] and restarted == [("u", False)]          # (asked once, above)


def test_the_window_says_when_it_runs_older_code_itself(window, monkeypatch):
    """Found out on a worker with each look, in the sidebar (a link to Settings) and on the Settings page."""
    assert spin(3, lambda: window._scanned) and window.outdated_here == []
    assert window.settings_page.outdated.isHidden()
    monkeypatch.setattr(extensions, "outdated_here", lambda: ["insthub/pages.py changed since it started"])
    assert spin(3, lambda: "This window runs older code" in window.sidebar.summary.text())
    notice = window.settings_page.outdated
    assert not notice.isHidden() and "This window runs older insthub code: insthub/pages.py changed since it " \
        "started." in notice.text() and "quit it (close it) and start it again" in notice.text()
    page = window.settings_page
    assert page.body.itemAt(0).widget() is page.outdated_card and not page.outdated_card.isHidden()  # first on it
    window.sidebar.summary.linkActivated.emit("settings")
    assert window.pages.currentWidget() is page and page.scroll.verticalScrollBar().value() == 0
    monkeypatch.setattr(extensions, "outdated_here", list)
    assert spin(3, lambda: notice.isHidden() and "older code" not in window.sidebar.summary.text())
    assert page.outdated_card.isHidden()


def test_quitting_waits_for_what_the_user_asked_for_but_not_for_a_read(window):
    """Python joins an executor's threads when the program ends: a read still waiting on a slow
    instrument kept the program alive after Quit.  The window's workers are daemons, and only what
    the user asked to change (act()) is waited for, by finish()."""
    reading, release, changed = threading.Event(), threading.Event(), []
    window.submit(window.probes, lambda: (reading.set(), release.wait(30)), lambda result: None)
    assert reading.wait(5)
    window.act("Changing it", lambda: (time.sleep(0.3), changed.append(True)), "changed")
    workers = [t for t in threading.enumerate() if t.name.startswith("insthub-gui-")]
    assert workers and all(t.daemon for t in workers)  # (nothing joins them at exit)
    window._shutdown()
    start = time.monotonic()
    window.finish()  # (what main() does once the event loop ends)
    assert changed == [True] and time.monotonic() - start < 5  # the change, not the read, was waited for
    with pytest.raises(RuntimeError):
        window.probes.submit(lambda: None)  # (no more jobs once it is shut down)
    release.set()


def test_quit_in_the_tray_menu_gives_back_the_desktops_activation_token(tray_window, monkeypatch):
    """Before GNOME's tray extension passes on a click in the tray menu, it hands the program an
    activation token and shows insthub as starting (a busy pointer, a dot in the dock) until a window
    uses it: for some 10 s after Quit, the program long gone.  Quit activates the window with it while
    it is still shown, and ends one turn of the event loop later, once that has been sent."""
    window = tray_window
    window.show()
    spin(0.2)
    handle, activated, ended = window.windowHandle(), [], []
    monkeypatch.setattr(handle, "requestActivate", lambda: activated.append(window.isVisible()))
    monkeypatch.setattr(qt.application(), "quit", lambda: ended.append(True))
    monkeypatch.setattr(systray, "_activation_token", lambda: "from-the-tray")
    window.quit()
    assert activated == [True] and not ended  # while the window was still shown; the end comes next
    assert spin(2, lambda: ended)
    monkeypatch.setattr(systray, "_activation_token", lambda: "")
    assert not window.use_activation_token()  # (none handed: nothing to give back)


def test_the_window_opens_no_other_window_of_its_own():
    """A widget shown before it is in a layout is a window of its own for a moment.  The first window
    shown takes the activation token insthub was started with (_activation_token): gone at once, it
    wastes it, and the desktop shows insthub as starting for 15 s.  Neither the window and its pages
    nor a device's page open one."""
    others = []

    class Spy(qt.QtCore.QObject):
        def eventFilter(self, obj, event):
            if event.type() == qt.QtCore.QEvent.Type.PlatformSurface and isinstance(obj, qt.QtGui.QWindow) and \
                    event.surfaceEventType() == qt.QtGui.QPlatformSurfaceEvent.SurfaceEventType.SurfaceCreated:
                owner = next((w for w in qt.QtWidgets.QApplication.topLevelWidgets() if w.windowHandle() is obj), None)
                if not isinstance(owner, manager.Manager):
                    others.append(type(owner).__name__)
            return False

    app, spy = qt.application(), Spy()
    app.installEventFilter(spy)
    window = manager.Manager(refresh_ms=150)
    try:
        window.show()
        with insthub.Server("t", [sim.SimSynth()], tcp=0):
            assert spin(5, lambda: word(window, "device", "local:t", "synth") == "connected")
            window.open_device("local:t", "synth")
            rows = lambda: window.device_page.props.rows.values()
            assert spin(3, lambda: any(row.settable for row in rows()))  # (each with its Set button)
            spin(0.2)
        assert others == []
    finally:
        app.removeEventFilter(spy)
        window.close()
        spin(0.1)


def test_quit_hidden_in_the_tray_gives_the_token_back_through_a_window_of_a_pixel(tray_window, monkeypatch):
    """Quit in the tray menu with the window hidden: no window of insthub's is shown to use the token
    the click came with, so one of a single transparent pixel is, just until it is active (or half a
    second); the end comes after.  As for a click on a choice of the menu that opens nothing."""
    window = tray_window  # (never shown)
    ended = []
    monkeypatch.setattr(qt.application(), "quit", lambda: ended.append(True))
    monkeypatch.setattr(systray, "_activation_token", lambda: "from-the-tray")
    blanks = lambda: [w for w in qt.QtWidgets.QApplication.topLevelWidgets()
                      if w.isVisible() and w.size() == qt.QtCore.QSize(1, 1)]
    window.quit()
    assert len(blanks()) == 1 and not ended
    assert spin(2, lambda: ended) and not blanks()
    handed = []
    monkeypatch.setattr(systray, "_hand_back_token", lambda: handed.append(True))
    actions = {action.text(): action for action in window.tray.menu.actions()}
    actions["Notify me when something breaks"].trigger()
    assert handed == [True]
