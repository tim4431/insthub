"""Take the README's screenshot, ui-demo.png, from the window itself.

    python docs/images/screenshots.py               # into this folder
    python docs/images/screenshots.py --out /tmp/x  # somewhere else, to look before you replace it

Run it with a Python that has insthub's `gui` extra (the checkout's .venv), on a computer whose
servers you want to show, after you change the window. It opens `insthub gui` in this process (on
Qt's offscreen platform unless you set QT_QPA_PLATFORM) and saves its Devices page, with the
servers of this computer and of your devices.toml, at SIZE, in the light theme. That page shows
only what the servers already know: it opens no instrument and runs no command. Your window's own
settings (its theme) are left as they are.

With Pillow installed (matplotlib brings it), the picture is cut to 256 colours, which looks the
same and takes a third of the space.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]  # the checkout: its insthub, not one installed elsewhere, is the one shown
SIZE = (1280, 800)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=HERE, help="where ui-demo.png goes (default: next to this file)")
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ["QT_SCALE_FACTOR"] = "1"
    sys.path.insert(0, str(ROOT))
    from insthub import manager, qt

    settings = qt.QtCore.QSettings
    settings.setPath(settings.Format.NativeFormat, settings.Scope.UserScope, tempfile.mkdtemp())  # not yours
    app = qt.application()
    app.setStyle("Fusion")  # as `insthub gui` does
    w = manager.Manager(refresh_ms=300, style_app=True)
    w.settings.setValue("theme", "light")
    w.apply_theme()
    w.resize(*SIZE)
    w.show()

    def spin(seconds, until=lambda: False):
        end = time.monotonic() + seconds
        while time.monotonic() < end and not until():
            app.processEvents()
            time.sleep(0.01)
        return until()

    if not spin(30, lambda: w.servers and all(s.probe for s in w.servers.values())):
        raise SystemExit("no server answered in 30 s (insthub list says what runs here)")
    spin(3)  # the previews fill
    w.show_page("devices")
    spin(1.5)
    path = args.out / "ui-demo.png"
    if not w.grab().save(str(path)):
        raise SystemExit(f"could not save {path}")
    _fewer_colours(path)
    print(path, f"{path.stat().st_size // 1024} KB")
    w.close()
    spin(0.2)
    return 0


def _fewer_colours(path: Path) -> None:
    """The picture in 256 colours, if Pillow is there: a window has few, so it looks the same."""
    try:
        from PIL import Image
    except ImportError:
        return
    with Image.open(path) as image:
        fewer = image.convert("RGB").quantize(256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    fewer.save(path, optimize=True)


if __name__ == "__main__":
    sys.exit(main())
