import json
import logging
import os
import subprocess
import sys
import threading
import time

import pytest

import insthub
from insthub import registry, sim

# Before any test module imports Qt (this file is read first): no window on a real screen, and none needed
# (a test module run alone, without a display, would abort the run).
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# What the tests of the window share (tests/qt_helpers.py): its asserts say what they found, as a test's do.
pytest.register_assert_rewrite("qt_helpers")


@pytest.fixture(autouse=True)
def _isolated_bus(tmp_path_factory, monkeypatch):
    """Each test gets its own runtime directory: no interference with real servers.  Of the
    extensions, only insthub's own: not those this computer's user, services and servers have.
    Your recipes folder and your autostart.toml (the servers the window starts when it opens): the
    test's own, which do not exist until a test writes them."""
    path = tmp_path_factory.mktemp("bus")
    monkeypatch.setenv("INSTHUB_DIR", str(path))
    monkeypatch.setenv("INSTHUB_DEVICES", str(path / "devices.toml"))
    monkeypatch.setenv("INSTHUB_EXTENSIONS", "none")
    monkeypatch.setenv("INSTHUB_AUTOSTART", str(path / "autostart.toml"))
    monkeypatch.setenv("INSTHUB_RECIPES", str(path / "recipes"))
    insthub.registry._remote_seen[0] = float("-inf")  # what servers on other computers said: asked again
    yield
    insthub.close_all()
    for server in insthub.server.local_servers():
        server.stop()


@pytest.fixture(autouse=True)
def _process_wide_logging(monkeypatch):
    """What a test that runs `insthub serve` or `insthub sim` in this process changes for the
    whole process (server.keep_logs(everything=True)) is put back: the hooks for exceptions that
    nothing caught (PyQt hands an exception raised in a slot to a hook that is not Python's own,
    instead of failing the test), and where the log is kept from.  (Its basicConfig() does nothing
    here: pytest's own handlers are on the root logger.)"""
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    root, ours, recent = logging.getLogger(), logging.getLogger("insthub"), insthub.server._RECENT
    on_root, ours_before, level = recent in root.handlers, list(ours.handlers), root.level
    yield
    if not on_root:
        root.removeHandler(recent)
    for handler in [h for h in ours.handlers if h not in ours_before]:
        ours.removeHandler(handler)
    for handler in ours_before:
        ours.addHandler(handler)  # (no-op for one still there)
    root.setLevel(level)


@pytest.fixture
def server():
    with insthub.Server("t", [*sim.devices(), sim.Loopback()], tcp=0) as srv:
        yield srv


@pytest.fixture(params=["inproc", "ipc", "tcp"])
def client(request, server):
    address = {"inproc": "inproc://t", "ipc": server.addresses[0], "tcp": server.addresses[1]}[request.param]
    with insthub.connect(address) as c:
        c.kind = request.param
        yield c


class Spawned:
    """A server in another process (`python -m insthub sim`)."""

    def __init__(self, name="child", *extra):
        self.name, self.extra, self.proc = name, extra, None

    def start(self):
        self.proc = subprocess.Popen([sys.executable, "-m", "insthub", "sim", "--name", self.name, *self.extra],
                                     env=os.environ.copy(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if any(s["server"] == self.name for s in registry.servers()):
                return self
            if self.proc.poll() is not None:
                raise RuntimeError(self.proc.stderr.read().decode())
            time.sleep(0.02)
        raise TimeoutError("server did not come up")

    def stop(self, kill=False):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill() if kill else self.proc.terminate()
            self.proc.wait(10)
        if self.proc is not None and self.proc.stderr:
            self.proc.stderr.close()
        self.proc = None


@pytest.fixture
def spawned():
    child = Spawned()
    yield child
    child.stop()


@pytest.fixture
def far(tmp_path):
    """A server "on another computer" (`python -m insthub sim --name far`): it announces itself in a
    folder this test's programs do not look in, so it is reached only through its TCP address, which
    the fixture gives."""
    elsewhere = tmp_path / "elsewhere"
    proc = subprocess.Popen([sys.executable, "-m", "insthub", "sim", "--name", "far", "--tcp", "0"],
                            env={**os.environ, "INSTHUB_DIR": str(elsewhere)}, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)

    def address():
        try:
            entry = json.loads((elsewhere / "far.json").read_text())
        except (OSError, ValueError):
            return None
        return next((a for a in entry["addresses"] if a.startswith("tcp://")), None)

    end = time.monotonic() + 10
    try:
        while address() is None:
            assert time.monotonic() < end and proc.poll() is None, "the far server did not come up"
            time.sleep(0.02)
        yield address()
    finally:
        proc.terminate()
        proc.wait(10)


# ---------------------------------------------------------------- the window's tests (they import Qt)
# A test module without Qt never asks for these, so each imports what it needs only when it runs.
@pytest.fixture
def qt_app():
    """The Qt application, in the light theme (and again after the test), with Qt's notes on what the
    offscreen platform lacks ("does not support raise()") kept out of the output."""
    from insthub import qt
    from insthub import widgets as ui

    application = qt.application()

    def note(mode, context, message):
        if "This plugin does not support" not in message:
            sys.stderr.write(message + "\n")

    before = qt.QtCore.qInstallMessageHandler(note)
    ui.use(ui.LIGHT)
    yield application
    qt.QtCore.qInstallMessageHandler(before)
    ui.use(ui.LIGHT)


@pytest.fixture
def qt_settings(tmp_path, monkeypatch):
    """Qt settings (theme, tray choices) in a temporary folder, not the user's: an .ini file there on
    every OS (QSettings("insthub", "gui") keeps them in the registry on Windows and in ~/Library on
    macOS, which no path set moves)."""
    from insthub import qt

    settings, paths = qt.QtCore.QSettings, qt.QtCore.QStandardPaths
    ini, user = settings.Format.IniFormat, settings.Scope.UserScope

    class Kept(settings):
        def __init__(self, organization, application):
            super().__init__(ini, user, organization, application)

    settings.setPath(ini, user, str(tmp_path / "settings"))
    monkeypatch.setattr(qt.QtCore, "QSettings", Kept)
    yield
    settings.setPath(ini, user, str(paths.writableLocation(paths.StandardLocation.ConfigLocation)))


@pytest.fixture
def no_real_services(monkeypatch):
    """Not the services installed on this computer: a test that needs some gives its own."""
    from insthub import service

    monkeypatch.setattr(service, "units", list)


@pytest.fixture
def window(qt_settings, no_real_services):
    """The window (manager.Manager), closed after the test."""
    from qt_helpers import spin

    from insthub import editor, manager, qt

    qt.application()
    w = manager.Manager(refresh_ms=150)
    yield w
    for box in [*w.unsaved(), *w.findChildren(editor.CodeEdit)]:  # (left by a test that failed midway, in a
        box.revert()                                               # form too: no question to wait for)
    w.close()
    spin(0.1)
