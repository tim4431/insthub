"""The desktop launcher of the manager window: `insthub gui --install`.

Writes a freedesktop.org launcher, so that insthub appears in the
applications menu (Activities on GNOME, from where it can be pinned to the
dock) and, if there is a desktop folder, as an icon on the desktop:

    ~/.local/share/applications/insthub.desktop       the menu entry
    ~/.local/share/icons/hicolor/scalable/apps/insthub.svg
    ~/Desktop/insthub.desktop                          the desktop icon

The launcher runs `python -m insthub gui` with the Python interpreter that
installed it, like `insthub service install` does.  Linux desktops only.

"Start at login", in the tray menu and on the Settings page, starts
`insthub gui --tray` with this Python when you log in, on every OS:

    Linux      ~/.config/autostart/insthub.desktop (also other freedesktop.org desktops)
    Windows    the value "insthub" of HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Run,
               which Startup apps lists (and can turn off); it runs pythonw.exe, so there is no
               console window
    macOS      the LaunchAgent ~/Library/LaunchAgents/io.github.tim4431.insthub.gui.plist
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from .errors import BusError

APP_ID = "insthub"  #: the .desktop file name; the manager window carries it too, so the dock matches them up
ICON = Path(__file__).with_name("insthub.svg")


def data_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def _menu_entry() -> Path:
    return data_dir() / "applications" / f"{APP_ID}.desktop"


def _icon() -> Path:
    return data_dir() / "icons" / "hicolor" / "scalable" / "apps" / f"{APP_ID}.svg"


def desktop_dir() -> Path | None:
    """The user's desktop folder (its name depends on the language), or None if there is none."""
    path = None
    if shutil.which("xdg-user-dir"):
        try:
            out = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        if out.strip() and Path(out.strip()) != Path.home():  # it answers $HOME when there is no desktop folder
            path = Path(out.strip())
    path = path or Path.home() / "Desktop"
    return path if path.is_dir() else None


def _quote(arg: str) -> str:
    """One argument of an Exec= line (the desktop entry specification's quoting)."""
    for ch in ("\\", '"', "`", "$"):
        arg = arg.replace(ch, "\\" + ch)
    return '"' + arg.replace("%", "%%") + '"'


def entry_text(icon: str | Path, args: tuple = ()) -> str:
    command = " ".join(_quote(part) for part in (sys.executable, "-m", "insthub", "gui", *args))
    return f"""[Desktop Entry]
Type=Application
Version=1.5
Name=insthub
GenericName=Instrument manager
Comment=See the instrument servers on this computer and how each device is connected
Exec={command}
Icon={icon}
Terminal=false
Categories=Science;Engineering;
Keywords=instrument;lab;device;server;oscilloscope;
StartupNotify={str("--tray" not in args).lower()}
StartupWMClass={APP_ID}
"""  # (StartupNotify: the desktop shows it as starting until a window comes up: started to the tray, none does)


def install(desktop: bool = True) -> list[Path]:
    """Write the launcher (and the desktop icon); returns the files written.  Again to update them."""
    if not sys.platform.startswith("linux"):
        raise BusError("`insthub gui --install` writes a Linux desktop launcher; elsewhere, make a shortcut to "
                       f"`{sys.executable} -m insthub gui` by hand")
    icon = _icon()
    icon.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ICON, icon)
    text = entry_text(icon)
    menu = _menu_entry()
    menu.parent.mkdir(parents=True, exist_ok=True)
    menu.write_text(text)
    written = [menu, icon]
    folder = desktop_dir() if desktop else None
    if folder is not None:
        shortcut = folder / f"{APP_ID}.desktop"
        shortcut.write_text(text)
        shortcut.chmod(0o755)  # GNOME only launches desktop files that are executable ...
        if shutil.which("gio"):  # ... and marked as trusted
            subprocess.run(["gio", "set", str(shortcut), "metadata::trusted", "true"], capture_output=True)
        written.append(shortcut)
    return written


#: The key of HKEY_CURRENT_USER whose values Windows starts at your login (Startup apps lists them)
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
#: Where Startup apps (or the Task Manager) keeps which of them it turned off: a value of the same
#: name, whose first byte is odd while it is off
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
AGENT_LABEL = "io.github.tim4431.insthub.gui"  #: the macOS LaunchAgent's label, after insthub's home page


def autostart_path() -> Path:
    """The file that starts the window at login: a desktop entry, or on macOS a LaunchAgent.  (Windows
    keeps a value in the registry instead: RUN_KEY.)"""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart" / f"{APP_ID}.desktop"


def _windows_command() -> str:
    """The command line Windows runs at login: the window in the tray, with the pythonw.exe next to
    this Python (it opens no console window), if there is one."""
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    python = str(pythonw) if pythonw.is_file() else sys.executable
    return subprocess.list2cmdline([python, "-m", "insthub", "gui", "--tray"])


def _windows_value(key: str):
    """(Windows) The value "insthub" of a key of HKEY_CURRENT_USER, None if there is none."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return winreg.QueryValueEx(k, APP_ID)[0]
    except FileNotFoundError:
        return None


def autostart() -> bool:
    """Whether the window starts (in the tray) when you log in."""
    if sys.platform == "win32":  # (unless Startup apps turned it off)
        approved = _windows_value(APPROVED_KEY)
        return _windows_value(RUN_KEY) is not None and not (approved and approved[0] & 1)
    return autostart_path().is_file()


def set_autostart(on: bool) -> None:
    """Start the window in the tray when you log in, or no longer."""
    if sys.platform == "win32":
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            if on:
                winreg.SetValueEx(key, APP_ID, 0, winreg.REG_SZ, _windows_command())
            elif _windows_value(RUN_KEY) is not None:
                winreg.DeleteValue(key, APP_ID)
        if _windows_value(APPROVED_KEY) is not None:  # what Startup apps chose: this choice is newer
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, APP_ID)
        return
    path = autostart_path()
    if not on:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        import plistlib

        path.write_bytes(plistlib.dumps({"Label": AGENT_LABEL, "RunAtLoad": True,
                                         "ProgramArguments": [sys.executable, "-m", "insthub", "gui", "--tray"],
                                         "ProcessType": "Interactive"}))  # (an app: launchd does not slow it)
    else:
        path.write_text(entry_text(ICON, args=("--tray",)) + "X-GNOME-Autostart-enabled=true\n")


def uninstall() -> list[Path | str]:
    """Remove what `install()` and `set_autostart()` wrote; returns the files removed (on Windows, the
    registry value)."""
    if sys.platform == "win32":
        removed = [rf"HKEY_CURRENT_USER\{RUN_KEY}\{APP_ID}"] if _windows_value(RUN_KEY) is not None else []
        set_autostart(False)
        return removed
    removed = []
    folder = desktop_dir()
    for path in (autostart_path(), _menu_entry(), _icon(),
                 *([folder / f"{APP_ID}.desktop"] if folder else [])):
        if path.exists():
            path.unlink()
            removed.append(path)
    return removed
