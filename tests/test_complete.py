"""What the window's code editors offer as you type and mark as wrong (insthub.complete), without Qt:
for recipes, from the describe() of insthub's simulated instruments; for server files, devices.toml
and the "more keys" of a device; for a command's arguments in the Commands tab."""
import json
import logging
import statistics
import subprocess
import sys
import textwrap
import time
import types
from pathlib import Path

import pytest

import insthub
from insthub import cli, complete, sim
from insthub.complete import Item, Problem, PyContext, TomlContext

HERE = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def described(tmp_path_factory):
    """The describe() of each simulated instrument; the synth's rf and power marked dangerous."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("INSTHUB_DIR", str(tmp_path_factory.mktemp("bus")))
        synth = sim.SimSynth()
        synth.dangerous = ("rf", "power")
        devices = [sim.SimScope(), synth, sim.SimCamera(), sim.SimAnalyzer(source=synth), sim.Loopback()]
        with insthub.Server("described", devices, ipc=False):
            client = insthub.connect("inproc://described")
            end = time.monotonic() + 5
            while True:  # (the scope's "state" stream is listed once it is first published: just after it starts)
                found = {name: client.device(name).bus.describe() for name in client.devices()}
                if "state" in found["scope"]["streams"] or time.monotonic() > end:
                    return found
                time.sleep(0.02)


@pytest.fixture(autouse=True)
def _no_failure_logged(caplog):
    """A source or a checker that fails says so in the log (and offers nothing): never in these tests."""
    with caplog.at_level(logging.ERROR, logger="insthub.complete"):
        yield
    assert not [r for r in caplog.records if r.name == "insthub.complete"]


def _asked(source, marked: str, explicit: bool):
    """(the text, the cursor's place, what `source` offers there), for the cursor at "|" of `marked`."""
    pos = marked.index("|")
    text = marked[:pos] + marked[pos + 1:]
    return text, pos, source(text, pos, explicit)


def at(source, text: str, explicit: bool = False):
    """(the prefix the items replace, their texts), for the cursor at "|" of `text`; None: no popup."""
    text, pos, found = _asked(source, text, explicit)
    if found is None:
        return None
    start, items = found
    assert 0 <= start <= pos and all(isinstance(i, Item) for i in items)
    return text[start:pos], [i.text for i in items]


def items(source, text: str, explicit: bool = False) -> dict[str, Item]:
    found = _asked(source, text, explicit)[2]
    return {} if found is None else {i.text: i for i in found[1]}


HEAD = "import insthub\nfrom insthub import device as d\nimport numpy as np\n\n\ndef f(x):\n"


# ---------------------------------------------------------------- ranking
def test_ranking_is_vs_code_s_the_first_letter_starts_a_word_runs_and_case_count():
    def names(prefix, *texts, kind="name"):
        return [i.text for i in complete.rank(prefix, [Item(t, kind) for t in texts])]

    assert names("ma", "format", "max", "map", "some_max", "MAX_LEN") == ["map", "max", "MAX_LEN", "some_max"]
    assert names("fr", "frozenset", "from", "frequency", "offer") == ["from", "frequency", "frozenset"]
    assert names("sf", "self", "set_frequency", "surf") == ["set_frequency", "self", "surf"]  # (word starts)
    assert names("SS", "SimSynth", "sims", "is_set") == ["SimSynth", "sims"]  # (capitals start words too)
    assert names("VP", "vpp", "VPP") == ["VPP", "vpp"]  # (the same case first)
    assert names("", "b", "_a", "a") == ["a", "b", "_a"]
    assert names("in", "__init__", "init") == ["init"] and names("__in", "__init__") == ["__init__"]
    mixed = [Item("from", "keyword"), Item("frozenset", "builtin"), Item("frame", "name"), Item("frequency", "property")]
    assert [i.text for i in complete.rank("fr", mixed)] == ["frequency", "frame", "from", "frozenset"]
    kept = complete.rank("pr", [Item("print", "name"), Item("print", "builtin"), Item("probe", "device")])
    assert [(i.text, i.kind) for i in kept] == [("probe", "device"), ("print", "builtin")]  # (one per text)


def test_each_item_ranked_says_where_the_letters_typed_are():
    def matched(prefix, text):
        return complete.rank(prefix, [Item(text, "name")])[0].matched

    assert matched("fs", "fast_scan") == (0, 5)  # (the start of a word, not the "s" of fast)
    assert matched("ab", "a_ab") == (2, 3)  # (where it matches best: a run)
    assert matched("SS", "SimSynth") == (0, 3) and matched("fr", "set_frequency") == (4, 5)
    assert matched("", "x") == ()
    assert Item("x", "name", matched=(0,)) == Item("x", "name")  # (no part of what an item is)
    found = items(complete.python_source(), HEAD + "    np.lins|")["linspace"]
    assert found.detail and found.matched == (0, 1, 2, 3)  # (kept when its signature is added)


# ---------------------------------------------------------------- Python
def test_device_names_are_offered_in_insthub_device_and_its_aliases(described):
    where = {"synth": "lab, simulated"}
    src = complete.python_source(PyContext(devices=described, where=where))
    assert at(src, HEAD + '    insthub.device("|') == ("", ["camera", "loopback", "sa", "scope", "synth"])
    assert at(src, HEAD + '    insthub.device("sy|') == ("sy", ["synth"])
    assert at(src, HEAD + "    insthub.device('s|") == ("s", ["sa", "scope", "synth"])
    assert at(src, HEAD + '    insthub.device(name="ca|') == ("ca", ["camera"])
    assert at(src, HEAD + '    d("sc|') == ("sc", ["scope"])  # from insthub import device as d
    assert at(src, 'import insthub as ih\nih.device("lo|') == ("lo", ["loopback"])
    found = items(src, HEAD + '    insthub.device("|')
    assert found["synth"].detail == "lab, simulated" and found["scope"].detail == "SimScope simulated"
    assert found["scope"].kind == "device" and found["scope"].doc.startswith("Two-channel oscilloscope")
    assert at(src, HEAD + '    insthub.device("synth|') is None  # (all typed: nothing to add)
    assert at(src, HEAD + '    insthub.device("synth|', explicit=True) == ("synth", ["synth"])
    assert at(src, HEAD + '    insthub.device("x", "|') is None  # (its address)
    assert at(src, HEAD + '    print("|') is None and at(src, HEAD + '    insthub.device(f"|') is None
    assert at(src, HEAD + '    x = "synth.fr|') is None  # (a string)


def test_a_device_s_commands_and_properties_follow_its_name(described):
    src = complete.python_source(PyContext(devices=described))
    synth = HEAD + '    synth = insthub.device("synth")\n    synth.'
    prefix, names = at(src, synth + "|")
    assert prefix == "" and names[:6] == ["frequency", "locked", "power", "rf", "sweep", "temperature"]
    assert names[6:] == ["bus", "call", "describe", "help", "latest", "release", "reopen", "state", "status",
                         "subscribe", "task", "with_timeout"]  # (then the proxy's own; no stream: no attribute)
    found = items(src, synth + "|")
    assert (found["frequency"].kind, found["frequency"].detail, found["frequency"].doc) == \
        ("property", "10 to 24000 MHz", "Output frequency in MHz.")
    assert found["locked"].detail == "read-only" and found["power"].detail == "dBm, in steps of 0.5"
    assert found["power"].danger and found["rf"].danger and not found["sweep"].danger
    assert (found["sweep"].kind, found["sweep"].detail) == \
        ("command", "(start_mhz: float, stop_mhz: float, steps: int, dwell: float = 0.0) -> int")
    assert found["sweep"].doc == 'Step the frequency from start to stop; publishes each point on "sweep".'
    assert found["with_timeout"].kind == "method" and found["with_timeout"].detail == "(timeout: float | None) -> " \
        "DeviceProxy"  # (an annotation that `from __future__ import annotations` made text: without its quotes)
    assert at(src, synth + "fr|") == ("fr", ["frequency"])
    assert at(src, synth + "po|") == ("po", ["power"])
    assert at(src, synth + "sw|") == ("sw", ["sweep"])
    shadowing = {**described["loopback"], "commands": {**described["loopback"]["commands"], "status": {
        "signature": "() -> str", "doc": "Its own."}}}
    found = items(complete.python_source(PyContext(devices={"box": shadowing})),
                  'import insthub\nbox = insthub.device("box")\nbox.st|')
    assert found["status"].kind == "command" and "state" in found  # (its own status, not Bus's)


def test_a_device_is_followed_through_its_name_aliases_with_timeout_and_the_top_level(described, tmp_path):
    src = complete.python_source(PyContext(devices=described))
    cases = {
        HEAD + '    s = insthub.device("synth").with_timeout(2)\n    s.fr|': "frequency",
        HEAD + '    s = insthub.device("synth")\n    t = s.with_timeout(1)\n    t.fr|': "frequency",
        HEAD + '    s = insthub.device("sa").bus.with_timeout(1)\n    s.sp|': "span",
        HEAD + '    insthub.device("scope").ide|': "identify",
        HEAD + '    insthub.device("scope").with_timeout(5).ide|': "identify",
        HEAD + '    d("camera").gr|': "grab",
        'import insthub\nsa = insthub.device("sa")\n\n\ndef f():\n    sa.rb|': "rbw",
        'import insthub as ih\n\nscope = ih.device("scope")\nscope.me|': "measure",
    }
    for text, first in cases.items():
        assert at(src, text)[1][:1] == [first], text
    shadowed = 'import insthub\nsa = insthub.device("sa")\n\n\ndef f(sa):\n    sa.rb|'  # (its parameter: not the device)
    assert at(src, shadowed) is None
    later = HEAD + "    s = insthub.device(x)\n    s.fr|"  # (named only when it runs)
    assert at(src, later) is None
    beside = tmp_path / "devices.py"
    beside.write_text('import insthub\nlaser = insthub.device("synth")\n')
    text = "import devices\nfrom devices import laser\n\n\ndef f():\n    laser.fr|"
    assert at(src, text) is None  # (a buffer that is no file: nothing beside it)
    src = complete.python_source(PyContext(devices=described, path=str(tmp_path / "lab.py")))
    assert at(src, text) == ("fr", ["frequency"])


def test_bus_insthub_and_a_command_s_own_methods(described):
    src = complete.python_source(PyContext(devices=described))
    scope = HEAD + '    scope = insthub.device("scope")\n    scope.'
    found = items(src, scope + "bus.|")
    assert {"call", "describe", "future", "get", "help", "latest", "pause", "release", "reopen", "resume", "set",
            "state", "status", "subscribe", "task", "with_timeout", "address"} <= set(found)
    assert found["subscribe"].detail.startswith("(stream: str, callback=None, *, queue: int = 0")  # (no quotes)
    assert at(src, scope + "bus.sub|") == ("sub", ["subscribe"])
    assert at(src, scope + "live.|") == ("", ["aio", "future", "notify"])
    assert at(src, scope + 'bus.call("me|') == ("me", ["measure"])
    assert at(src, scope + 'bus.future("se|') == ("se", ["set_signal", "set_timebase"])
    assert at(src, scope + 'call("id|') == ("id", ["identify"])
    assert at(src, scope + 'subscribe("|') == ("", ["ch1", "ch2", "state"])  # (its state is a stream too)
    assert at(src, scope + 'bus.latest(stream="c|') == ("c", ["ch1", "ch2"])
    synth = HEAD + '    synth = insthub.device("synth")\n    synth.'
    assert at(src, synth + 'bus.set("|') == ("", ["frequency", "locked", "power"])
    assert items(src, synth + 'bus.get("|')["locked"].detail == "read-only"
    assert items(src, synth + 'bus.set("|')["power"].danger
    api = items(src, HEAD + "    insthub.|")
    assert set(insthub.__all__) <= set(api) and api["device"].kind == "function" and api["Device"].kind == "class"
    assert api["device"].detail.startswith("(name: str, address: str | None = None")
    assert at(src, HEAD + "    insthub.dev|")[1][:2] == ["device", "Device"]


def test_the_parameters_of_a_device_s_command_and_their_values(described):
    src = complete.python_source(PyContext(devices=described))
    scope = HEAD + '    scope = insthub.device("scope")\n    scope.'
    assert at(src, scope + "measure(it|")[1][0] == "item="
    found = items(src, scope + "measure(it|")
    assert found["item="].kind == "param" and found["item="].again
    assert found["item="].detail == "Literal['VPP', 'VRMS', 'FREQ'], default 'VPP', one of 'VPP', 'VRMS', 'FREQ'"
    assert at(src, scope + "measure(ch|")[1][0] == "channel="
    assert "item=" not in at(src, scope + 'measure("VPP", it|')[1]  # (given by position)
    assert "channel=" not in at(src, scope + "measure(it|, channel=2)")[1]  # (given after it)
    assert "item=" not in at(src, scope + "measure(item='VPP', it|")[1]
    assert at(src, scope + "measure(item=|") == ("", ["'FREQ'", "'VPP'", "'VRMS'"])
    assert at(src, scope + "measure(item=|", explicit=True) == ("", ["'FREQ'", "'VPP'", "'VRMS'"])
    assert at(src, scope + "measure(item=sc|")[1][0] == "scope"  # (a name typed: a variable)
    assert at(src, scope + "measure(channel=|") == ("", ["1", "2"])
    assert at(src, scope + 'measure(item="V|') == ("V", ["VPP", "VRMS"])
    assert at(src, scope + 'measure("F|') == ("F", ["FREQ"])
    assert at(src, scope + "measure(|") is None and at(src, scope + "measure(|", explicit=True)[1][:2] == \
        ["channel=", "item="]
    synth = HEAD + '    synth = insthub.device("synth")\n    synth.'
    assert at(src, synth + "rf(on=|") == ("", ["False", "True"])
    assert at(src, synth + "sweep(1, 2, st|")[1][0] == "steps="  # (start and stop given)
    assert at(src, synth + "sweep(\n        1,\n        2,\n        st|")[1][0] == "steps="  # (over lines)
    assert at(src, synth + "sweep.future(st|")[1][:3] == ["steps=", "stop_mhz=", "start_mhz="]  # (the shorter first)
    assert at(src, HEAD + '    insthub.device("synth", ti|')[1][0] == "timeout="


def test_a_recipe_s_decorator_buffer_functions_and_loaded_modules():
    src = complete.python_source()
    assert at(src, "from insthub.recipes import recipe\n\n\n@recipe(|", explicit=True)[1][:2] == ["dangerous=", "params="]
    assert at(src, "from insthub.recipes import recipe\n\n\n@recipe(da|")[1][0] == "dangerous="
    assert at(src, "def setup(label, start=4e3):\n    pass\n\n\nsetup(sta|")[1][0] == "start="
    assert at(src, "def setup(label, st|") is None  # (its own parameters, being written)
    assert at(src, HEAD + "    np.lins|")[1][0] == "linspace"
    assert items(src, HEAD + "    np.lins|")["linspace"].detail.startswith("(start, stop, num=50")
    assert at(src, "import numpy.linalg as la\nla.no|")[1][0] == "norm"
    assert at(src, "from os import path\npath.jo|") == ("jo", ["join"])
    assert at(src, "import os\nos.path.jo|") == ("jo", ["join"])
    assert at(src, "import os\nos.|", explicit=True) and "_exit" not in at(src, "import os\nos.|", explicit=True)[1]
    assert "_exit" in at(src, "import os\nos._|")[1]
    assert at(src, "from insthub import device as d\nd.|") is None  # (the function, not the module of that name)
    assert at(src, "from insthub import |")[1][:3] == ["BusError", "CallFuture", "Client"]
    assert at(src, "from insthub.rec|") == ("rec", ["recipes"])
    assert at(src, "import nu|")[1][0] == "numpy" and at(src, "import n|") is None
    assert at(src, "import numpy as n|") is None and at(src, "def fr|") is None and at(src, "class Fr|") is None


def test_a_module_s_names_are_read_never_asked_for():
    asked = []
    lazy = types.ModuleType("lazy_vendor")
    lazy.connect, lazy._private, lazy.VERSION = lambda port: None, 1, "1.0"
    lazy.__getattr__ = lambda name: asked.append(name)  # (a module that loads on demand)
    sys.modules["lazy_vendor"] = lazy
    try:
        src = complete.python_source()
        assert at(src, "import lazy_vendor\nlazy_vendor.|", explicit=True) == ("", ["connect", "VERSION"])
        assert at(src, "import lazy_vendor\nlazy_vendor.co|") == ("co", ["connect"])
        assert at(src, "import lazy_vendor\nlazy_vendor.co|")  # (twice: from its cache)
        assert at(src, "import lazy_vendor as lv\nlv.sub.|") is None
        assert asked == []
    finally:
        del sys.modules["lazy_vendor"]


def test_names_keywords_and_builtins_and_when_the_popup_opens(described):
    src = complete.python_source(PyContext(devices=described, params=("dbm_wanted",)))
    body = HEAD + '    synth = insthub.device("synth")\n    level = 3\n    '
    assert at(src, body + "ret|")[1][0] == "return"
    assert at(src, body + "pri|")[1][0] == "print"
    assert at(src, body + "lev|")[1][0] == "level"
    assert at(src, body + "dbm|") == ("dbm", ["dbm_wanted"])
    found = items(src, body + "sy|")
    assert (found["synth"].kind, found["synth"].detail) == ("device", "device synth")
    assert at(src, body + "l|") is None and at(src, body + "l|", explicit=True)[1][:2] == ["level", "len"]
    assert at(src, body + "|") is None and "synth" in at(src, body + "|", explicit=True)[1]
    assert at(src, body + "synth.|") and at(src, body + "level.|") is None  # (right after "." only if known)
    assert at(src, body + "synth.bus.|") and at(src, body + "np.|")
    assert at(src, body + "level.re|", explicit=False) is None  # (no attribute of it is known)
    assert at(src, body + "x = 1.|") is None and at(src, body + "x = 1.5|") is None and at(src, body + "1e|") is None
    assert at(src, body + "# synth.fr|") is None and at(src, body + "x = 1  # pri|") is None
    assert at(src, body + '"synth.fr|"') is None and at(src, body + '"""\n    synth.fr|') is None
    assert at(src, body + "# synth.|", explicit=True) is None
    assert at(src, body + 'print(f"{synth.fr|}")') == ("fr", ["frequency"])  # (the code of an f-string)
    assert at(src, body + 'print(f"{{synth.fr|}}")') is None  # (its text)
    assert at(src, body + "return|") is None  # (all typed: nothing to add)
    assert at(src, body + "x = '''\nsynth.fr|\n'''") is None


def test_a_half_typed_buffer_still_completes(described):
    src = complete.python_source(PyContext(devices=described))
    broken = HEAD + '    synth = insthub.device("synth")\n    x = foo(1,\n\n\ndef g():\n    sa = d("sa")\n    sa.sp|'
    assert at(src, broken) == ("sp", ["span"])  # (a call left open in another function)
    open_call = HEAD + '    synth = insthub.device("synth")\n    y = synth.sweep(\n        start_mhz=1,\n        st|'
    assert at(src, open_call)[1][:2] == ["steps=", "stop_mhz="]  # (start_mhz given)
    string = HEAD + '    synth = insthub.device("synth")\n    s = "never closed\n    synth.fr|'
    assert at(src, string) == ("fr", ["frequency"])
    nothing = "def (((\n  synth = insthub.device('synth')\n  syn|"
    assert at(src, nothing)[1][0] == "synth"  # (nothing parses: the buffer's words)
    for text in ("", "|", ".", "(", '"', "'''", "f'{", "x.", "1.", "@", "import", "from . import ", "def f(:"):
        for pos in range(len(text) + 1):
            for explicit in (False, True):
                complete.python_source(PyContext(devices=described))(text, pos, explicit)  # (never raises)


def devices_at(text: str, line: int, path: str | None = None) -> dict[str, str]:
    """The variables offered as devices (name -> device), the cursor at the start of line `line`."""
    pos = sum(len(row) + 1 for row in text.split("\n")[:line - 1])
    found = complete.python_source(PyContext(path=path))(text, pos, True)
    offered = found[1] if found else []
    return {i.text: i.detail.removeprefix("device ") for i in offered if i.kind == "device"}


def test_the_devices_of_a_half_typed_buffer_are_found_where_its_lines_are(tmp_path):
    source = textwrap.dedent('''\
        import insthub
        from insthub import device as d
        lab = insthub.device("sa")

        def f(x):
            synth = insthub.device("synth").with_timeout(2)
            h = synth
            sc = d("scope")
            fast = lab.bus.with_timeout(1)
            synth.fr
            y = synth.sweep(
                start_mhz=1,
                st

        def g(lab):
            q = insthub.device("q")
            q.
        ''')
    whole = {"synth": "synth", "h": "synth", "sc": "scope", "fast": "sa", "lab": "sa"}
    assert devices_at(source, 3) == {}  # (its own line, cut: not yet bound)
    assert devices_at(source, 4) == {"lab": "sa"}
    assert devices_at(source, 10) == whole  # (the call left open below it: cut there)
    assert devices_at(source, 13) == whole  # (in that call: cut from where it opens)
    assert devices_at(source, 17) == {"q": "q"}  # (g's own lab is not the device)
    assert devices_at("x = (\n", 1) == {} and devices_at("", 1) == {}
    assert devices_at("def f(:\n", 1) == {}
    assert devices_at('import insthub\nx = insthub.device(name)\ny = insthub.device("y")\n', 4) == {"y": "y"}
    (tmp_path / "devices.py").write_text('import insthub\nlaser = insthub.device("synth")\n')
    buffer = "import devices\nfrom devices import laser as l2\n\ndef f():\n    devices.laser\n"
    assert devices_at(buffer, 5) == {}  # (a buffer that is no file has nothing beside it)
    assert devices_at(buffer, 5, str(tmp_path / "lab.py")) == {"l2": "synth"}


def test_every_position_of_a_recipes_file_can_be_completed(described):
    text = (HERE / "examples" / "sim_recipes.py").read_text()
    src = complete.python_source(PyContext(devices=described))
    opened = 0
    for pos in range(len(text) + 1):
        found = src(text, pos, False)
        opened += found is not None
        assert src(text, pos, True) is None or src(text, pos, True)[0] <= pos
    assert opened > 50


def _recipe300() -> str:
    """A recipe file of 300 lines: sim_recipes.py, then functions like its own."""
    text = (HERE / "examples" / "sim_recipes.py").read_text()
    n = 0
    while text.count("\n") < 300:
        text += textwrap.dedent(f'''

            def sweep_{n}(start: float = 1000, stop: float = 1100, steps: int = 11):
                """Step the synth; read the analyzer at each step."""
                synth = insthub.device("synth")
                sa = insthub.device("sa")
                levels = np.empty(steps)
                for i, mhz in enumerate(np.linspace(start, stop, steps)):
                    synth.frequency = mhz  # (each step)
                    levels[i] = sa.peak()["level_dBm"]
                return levels
            ''')
        n += 1
    return text


def test_a_300_line_recipe_completes_in_well_under_5_ms(described, capsys):
    base = _recipe300()
    cases = {"device name": '    insthub.device("sy', "member": '    synth = insthub.device("synth")\n    synth.fr',
             "parameter": '    scope = insthub.device("scope")\n    scope.measure(it', "np.": "    np.lins",
             "name": "    lev", "insthub.": "    insthub.d"}
    said = []
    for label, tail in cases.items():
        src = complete.python_source(PyContext(devices=described))
        text = base + "\n\ndef probe():\n" + tail
        assert src(text, len(text), False), label
        same, new = [], []
        for i in range(15):
            start = time.perf_counter()
            src(text, len(text), False)  # (a key on the same line)
            same.append(time.perf_counter() - start)
            changed = text.replace("def probe(", f"def probe{i}(")  # (a key on another line: the buffer read again)
            start = time.perf_counter()
            src(changed, len(changed), False)
            new.append(time.perf_counter() - start)
        same, new = statistics.median(same) * 1e3, statistics.median(new) * 1e3
        said.append(f"{label}: {same:.2f} ms, {new:.2f} ms on a new line")
        assert same < 5 and new < 15, said[-1]  # (loose: a slow machine; see the numbers printed)
    with capsys.disabled():
        print(f"\n{base.count(chr(10))}-line recipe: " + "; ".join(said))


# ---------------------------------------------------------------- Python: problems
def test_python_problems_are_what_compile_says_where_it_says_it():
    assert complete.python_problems("def f(x):\n    return x\n") == []
    assert complete.python_problems("def f(:\n    pass\n") == [Problem(1, 6, 7, "invalid syntax")]
    assert complete.python_problems("x = 1\ny = (1,\n") == [Problem(2, 4, None, "'(' was never closed")]
    assert complete.python_problems("if x\n    y = 1\n") == [Problem(1, 3, None, "expected ':'")]  # (at its end: its last)
    assert complete.python_problems("x = 1\n  y = 2\n") == [Problem(2, 1, None, "unexpected indent")]
    assert complete.python_problems("return 1\n") == [Problem(1, 0, 8, "'return' outside function")]
    assert complete.python_problems("x = '\\d'\n") == []  # (a warning, for when it runs)
    assert complete.python_problems("x = 1\ny = 'a\x00b'\n") == [
        Problem(2, 6, None, "source code string cannot contain null bytes")]
    assert complete.python_problems("def f():\n") == [
        Problem(1, 7, None, "expected an indented block after function definition on line 1")]


# ---------------------------------------------------------------- TOML
SCOPE_ARGS = (("points", "1000", False), ("latency", "0.0", False), ("port", None), ("simulated", "false"))
DRIVERS = (("insthub.sim:SimScope", "an oscilloscope"), ("insthub.sim:SimSynth", "a synth"))
FILE = '[server]\nname = "lab"\n\n[devices.scope]\ndriver = "insthub.sim:SimScope"\nlazy = true\n'


@pytest.fixture
def toml(described):
    asked = []

    def args_of(driver):
        asked.append(driver)
        return SCOPE_ARGS if driver == "insthub.sim:SimScope" else ()

    inner = complete.toml_source(TomlContext(drivers=DRIVERS, devices=described, args_of=args_of))

    def src(text, pos, explicit=False):
        return inner(text, pos, explicit)

    src.asked = asked
    return src


def test_a_server_file_s_tables_and_keys(toml):
    from insthub import config

    assert at(toml, "[|") == ("", ["devices.", "server"])
    assert at(toml, FILE + "[|") == ("", ["devices.", "devices.scope.kwargs", "devices.scope.meta", "devices.scope.poll"])
    assert at(toml, FILE + "[dev|")[1][0] == "devices."
    assert at(toml, "[server]\n|", explicit=True) == ("", ["ipc", "name", "tcp"])
    assert at(toml, '[server]\nname = "lab"\n|', explicit=True) == ("", ["ipc", "tcp"])  # (not twice)
    assert at(toml, '[server]\n|\nname = "lab"\n', explicit=True) == ("", ["ipc", "tcp"])
    found = items(toml, "[server]\nt|")
    assert (found["tcp"].insert, found["tcp"].again, found["tcp"].kind) == ("tcp = ", True, "key")
    keys = items(toml, FILE + "|", explicit=True)
    assert {*config._RESERVED} - {"driver", "lazy"} <= set(keys) and "driver" not in keys and "lazy" not in keys
    assert (keys["dangerous"].detail, keys["dangerous"].insert) == ('true, or a list of names, as ["fire", "power"]',
                                                                    "dangerous = ")
    assert keys["include"].doc.endswith("(for a class insthub wraps, not a Device subclass)")
    assert (keys["points"].detail, keys["points"].doc) == ("default 1000", "an argument of SimScope")
    assert keys["port"].detail == "required" and "kwargs.port" not in keys
    assert "simulated" in keys and keys["simulated"].kind == "key" and keys["simulated"].detail == "true or false"
    assert keys["kwargs.simulated"].insert == "kwargs.simulated = "  # (named like one of insthub's: only there)
    assert at(toml, FILE + "po|") == ("po", ["poll", "port", "points"])
    assert at(toml, FILE + "kwargs.p|") == ("kwargs.p", ["kwargs.port", "kwargs.points"])
    assert at(toml, FILE + "points = 3\nkwargs.port = 1\np|") == ("p", ["path", "poll"])
    assert at(toml, FILE + "|") is None and at(toml, FILE + "x = 1  # po|") is None
    assert toml.asked == ["insthub.sim:SimScope"]  # (asked once)


def test_a_server_file_s_values(toml):
    assert at(toml, "[devices.x]\ndriver = |") == ("", ["insthub.sim:SimScope", "insthub.sim:SimSynth"])
    assert items(toml, "[devices.x]\ndriver = |")["insthub.sim:SimSynth"].insert == '"insthub.sim:SimSynth"'
    assert items(toml, "[devices.x]\ndriver = |")["insthub.sim:SimSynth"].doc == "a synth"
    assert at(toml, '[devices.x]\ndriver = "insthub.sim:SimS|') == ("insthub.sim:SimS", ["insthub.sim:SimScope",
                                                                                        "insthub.sim:SimSynth"])
    assert items(toml, '[devices.x]\ndriver = "insthub.sim:SimS|')["insthub.sim:SimSynth"].insert is None
    assert at(toml, FILE + "simulated = |") == ("", ["false", "true"])
    assert at(toml, FILE.replace("lazy = true", "lazy = t|")) == ("t", ["true"])
    assert at(toml, FILE + "description = |") == ("", ['""'])
    assert items(toml, FILE + "description = |")['""'].kind == "snippet"
    assert at(toml, FILE + "points = |") == ("", ["1000"]) and at(toml, FILE + "port = |") is None
    assert at(toml, FILE + "kwargs.points = |") == ("", ["1000"])
    assert at(toml, FILE + "dangerous = |") == ("", ["[]", "true"])
    assert at(toml, FILE + "dangerous = [|")[1][:3] == ['"get_waveform"', '"identify"', '"live"']
    assert at(toml, FILE + 'dangerous = ["live", "me|') == ("me", ["measure"])
    assert at(toml, FILE + 'dangerous = [\n    "live",\n    "se|') == ("se", ["set_signal", "set_timebase"])
    assert at(toml, FILE + "poll = { |")[1][:2] == ["get_waveform", "identify"]
    assert items(toml, FILE + "poll = { me|")["measure"].insert == "measure = "
    assert at(toml, FILE + "meta = { measure = { |") == ("", ["choices", "max", "min", "step", "unit"])
    assert at(toml, FILE + "meta.measure = { u|") == ("u", ["unit"])
    assert at(toml, FILE + "[devices.scope.meta]\nlive = { m|") == ("m", ["max", "min"])
    assert at(toml, FILE + "[devices.scope.poll]\nide|") == ("ide", ["identify"])
    assert at(toml, FILE + "[devices.scope.kwargs]\npo|") == ("po", ["port", "points"])
    assert at(toml, FILE + "kwargs = { po|") == ("po", ["port", "points"])
    assert at(toml, FILE + 'description = "po|') is None and at(toml, FILE + "description = '''|") is None
    assert at(toml, FILE + "lazy = true  # t|") is None and at(toml, FILE + "reconnect_interval = |") is None
    assert at(toml, '[server]\nipc = |') == ("", ["false", "true"])


def test_what_is_typed_is_never_taken_for_what_the_file_has(toml):
    found = at(toml, FILE + "\n[devices.laser|]")                            # a new device's own header: not
    assert found is None or not [t for t in found[1] if t.startswith("devices.laser.")]  # one of its tables yet
    assert set(at(toml, FILE + "\n[devices.s|]")[1][:3]) == {"devices.scope.kwargs", "devices.scope.meta",
                                                             "devices.scope.poll"}
    for line, key in (("na| = \"lab\"", "name"), ("t| = 1", "tcp")):        # a key renamed in place: alone,
        item = items(toml, f"[server]\n{line}")[key]                          # its "=" is there
        assert (item.insert, item.again) == (key, False)
    assert items(toml, FILE + "po| = 100")["points"].insert == "points"
    assert items(toml, FILE + "poll = { me| = 1 }")["measure"].insert == "measure"
    assert items(toml, FILE + "po|")["points"].insert == "points = "        # (else as before)
    assert at(toml, "[devices]\n|", explicit=True) is None                   # [devices] of a server file: not
    assert at(toml, "[devices]\nscope = |", explicit=True) is None           # devices.toml's name = address
    assert at(toml, "[devices]\nscope.lazy = |", explicit=True) is None
    given = FILE + "kwargs = { points = 1, 'port' = 2 }\n"                   # an argument given in kwargs, or
    assert at(toml, given + "po|") == ("po", ["poll"])                       # its table: not offered again
    assert at(toml, FILE + "[devices.scope.kwargs]\nport = 1\n\n[devices.scope]\npo|") == ("po", ["poll", "points"])
    assert at(toml, FILE + "port = 1\n[devices.scope.kwargs]\npo|") == ("po", ["points"])
    for text in ('[server]\nname = |', FILE + "description = |", FILE + "dangerous = |"):  # (the cursor goes in
        assert all(i.back == 1 for i in items(toml, text).values() if i.kind == "snippet")  # their quotes)
    devices = complete.toml_source(TomlContext(kind="devices", devices={"awg": {}}))
    assert items(devices, "[devices]\nawg = |")['"tcp://"'].back == 1


def test_a_builtin_s_parameters_are_offered_though_it_is_used_elsewhere():
    src = complete.python_source(PyContext())
    assert at(src, "def f():\n    print('a')\n    print(se|")[1][0] == "sep="  # (a word used: it is still print)
    assert "reverse=" in at(src, "x = sorted([3])\ny = sorted([1], rev|")[1]
    assert "sep=" not in (at(src, "def print(*a):\n    pass\n\n\ndef f():\n    print(se|") or ("", []))[1]
    assert "sep=" not in (at(src, "from mine import print\n\nprint(se|") or ("", []))[1]


def test_a_line_that_opens_a_block_is_read_the_fast_way(monkeypatch):
    body = "".join(f"\n        x{i} = {i}" for i in range(40))
    text = "import insthub\n\n\ndef f():" + "".join(f"\n    for i in range({i}):{body}" for i in range(10))
    parsed = []
    real = complete._parsed
    monkeypatch.setattr(complete, "_parsed", lambda source: parsed.append(1) or real(source))
    src = complete.python_source(PyContext())
    pos = text.index("range(5):") + len("range(5):")
    src(text, pos, True)  # (the cursor at the end of a `for ...:` line: its block under it)
    assert len(parsed) <= 2, len(parsed)  # (not every top-level chunk, one at a time)
    parsed.clear()
    assert at(src, text + "\n    for j in r:|", explicit=True)  # (a header with no block yet: `pass`, as before)
    assert len(parsed) <= 2, len(parsed)


def test_a_key_typed_reads_only_its_own_line_and_a_new_context_reads_nothing_again(described, monkeypatch):
    scanned, read = [], []
    scan, read_buffer = complete._scan, complete._read_buffer
    monkeypatch.setattr(complete, "_scan", lambda text, i, *rest: scanned.append(i) or scan(text, i, *rest))
    monkeypatch.setattr(complete, "_read_buffer", lambda *args: read.append(1) or read_buffer(*args))
    body = HEAD + '    synth = insthub.device("synth")\n    s = (1,\n         2)\n    t = """\n    """\n    '
    for typed in ("sy", "syn", "synt"):  # (keys on one line: what the lines above leave open is read once)
        assert at(complete.python_source(PyContext(devices=described)), body + typed + "|")[1][0] == "synth"
    assert scanned.count(0) == 1 and len(read) == 1, (scanned, read)  # (a new PyContext each time, as each probe)
    opened = HEAD + '    synth = insthub.device("synth")\n    s = """\n    synth.fr|'
    closed = HEAD + '    synth = insthub.device("synth")\n    s = ""#\n    synth.fr|'  # (the line above, as long)
    src = complete.python_source(PyContext(devices=described))
    assert at(src, opened) is None and at(src, closed) == ("fr", ["frequency"])  # (read again: it changed)
    assert at(src, HEAD + "    s = 'a\\\n    synth.fr|") is None  # (a string of one quote, its line continued)


def test_the_toml_scanner_takes_half_typed_lines(toml):
    half = ['[devices.scope]\ndriver = "insthub.sim:SimScope', "[devices.", "[", "lazy", "lazy =", "= 1", '"a b" = ',
            "x = [1,\n2,", 'x = """\nab', "[[a]]\nb", "a.b.c = {", "a = 1 # [", "'q", "[devices.x]\nmeta = { a = { u",
            "\n\n\n", "[devices.\"x y\"]\n", "a = '''", "a = [\n  # c\n  "]
    for text in half:
        for pos in range(len(text) + 1):
            for explicit in (False, True):
                toml(text, pos, explicit)  # (never raises)
                toml(text + "\n" + FILE, pos, explicit)
    after = FILE + 'x = [1,\n  "two",\n  3\n]\npo|'
    assert at(toml, after) == ("po", ["poll", "port", "points"])  # (an array over lines, then a key)
    assert at(toml, FILE + 'x = """\npo|\n"""') is None  # (in a string over lines)
    assert at(toml, '[devices."my scope"]\ndriver = "insthub.sim:SimScope"\npoi|') == ("poi", ["points"])


def test_the_keys_of_one_device_as_the_new_server_dialog_has_them(described):
    src = complete.toml_source(TomlContext(table="devices.scope", driver="insthub.sim:SimScope", args=SCOPE_ARGS,
                                           devices=described, skip=("driver", "path", "lazy", "description", "points")))
    keys = at(src, "|", explicit=True)[1]
    assert "driver" not in keys and "points" not in keys and "latency" in keys and "dangerous" in keys
    assert at(src, "dangerous = true\nreconnect_interval = 1\nre|") is None  # (given)
    assert at(src, "re|") == ("re", ["reconnect_interval"])
    assert at(src, "lazy = true\n[|") is None  # (no tables here)
    assert at(src, "dangerous = [|")[1][0] == '"get_waveform"'
    assert at(src, "latency = |") == ("", ["0.0"])
    devices = complete.toml_source(TomlContext(kind="devices", devices={"awg": {}, "psu": {}}))
    assert at(devices, "[|") == ("", ["devices", "servers"])
    assert at(devices, '[devices]\npsu = "tcp://a:1"\n|', explicit=True) == ("", ["awg"])
    assert at(devices, "[devices]\nawg = |") == ("", ['"tcp://"'])
    assert at(devices, "[servers]\nlab = |") == ("", ['"tcp://"'])


def test_toml_problems_are_where_tomllib_and_config_say(described):
    assert complete.toml_problems(FILE) == []
    assert complete.toml_problems("[x\n") == [Problem(1, 1, None, "Expected ']' at the end of a table declaration")]
    assert complete.toml_problems('a = "x\n') == [Problem(1, 5, None, "Illegal character '\\n'")]
    assert complete.toml_problems("a = 1\nb = \n") == [Problem(2, 3, None, "Invalid value")]
    assert complete.toml_problems("a = 1\nb = [1,\n\n") == [Problem(2, 6, None, "Invalid value")]  # (at the end)
    text = ('[server]\nnme = "x"\n\n[devices.scope]\ndriver = 3\nlazy = "yes"\n'
            '[devices."bad name"]\ndriver = "a:B"\n[devices.c]\nport = 1\n[devices.d]\ndriver = "a:B"\n'
            'meta = { power = { units = "dBm" } }\n')
    assert complete.toml_problems(text) == [
        Problem(2, 0, None, "[server] nme: not one of name, tcp, ipc; did you mean 'name'?"),
        Problem(5, 0, None, '[devices.scope] driver: should be text as "module:Class", not 3'),
        Problem(6, 0, None, '[devices.scope] lazy: should be true or false, not "yes"'),
        Problem(7, 0, None, "bad device name 'bad name': use letters, digits, '_', '-', '.' and start with a letter "
                            "or digit"),
        Problem(9, 0, None, "[devices.c] needs a driver = 'module:Class'"),
        Problem(13, 0, None, "[devices.d] meta: power: 'units' is not one of unit, min, max, step, choices; "
                             "did you mean 'unit'?")]
    assert complete.toml_problems("devices = 3\n") == [Problem(1, 0, None, "devices: should be a table, as "
                                                                             "[devices.NAME], not 3")]
    assert complete.toml_problems('[devices.a]\ndriver = "a:B"\n[devices.a.meta]\np = { units = 1 }\n')[0].line == 3
    assert complete.toml_problems("lazy = 3\nkwargs.port = 1\npoll = { t = -1 }\n", "keys") == [
        Problem(1, 0, None, "lazy: should be true or false, not 3"),
        Problem(3, 0, None, "poll: should be a table of seconds, as { temperature = 1.0 }, not { t = -1 }")]
    assert complete.toml_problems("lazy = \n", "keys") == [Problem(1, 6, None, "Invalid value")]
    assert complete.toml_problems('[devices]\nawg = "tcp://a:1"\nlab = "192.168.1.1"\nbad = 3\n"a b" = "tcp://x:1"\n'
                                  '[servers]\nx = "tcp://b:2"\n[other]\n', "devices") == [
        Problem(3, 0, None, "lab: address '192.168.1.1' should look like tcp://host:port"),
        Problem(4, 0, None, 'bad: should be an address in quotes, as "tcp://192.168.1.20:8701"'),
        Problem(5, 0, None, "bad device name 'a b': use letters, digits, '_', '-', '.' and start with a letter or digit"),
        Problem(8, 0, None, "other: devices.toml has only [devices] and [servers], so insthub does not read it",
                "warning")]


def test_a_toml_error_s_place_is_read_from_python_3_14_s_attributes_too():
    class Error(Exception):  # (as tomllib's of 3.14: msg, lineno, colno)
        msg, lineno, colno = "Invalid value", 2, 5

    assert complete._toml_error("a = 1\nb = x\n", Error("Invalid value (at line 2, column 5)")) == \
        Problem(2, 4, None, "Invalid value")


# ---------------------------------------------------------------- a command's arguments
def test_a_command_s_arguments_as_the_commands_tab_reads_them(described):
    measure = complete.command_source(described["scope"]["commands"]["measure"])
    assert at(measure, "|") is None
    assert at(measure, "|", explicit=True) == ("", ["channel=", "item=", "FREQ", "VPP", "VRMS"])
    assert at(measure, "V|") == ("V", ["VPP", "VRMS"])  # (its first parameter's choices)
    assert at(measure, "VPP c|") == ("c", ["channel="])  # (item given by position)
    assert at(measure, "VPP channel=|") == ("", ["1", "2"])
    assert at(measure, "item=|") == ("", ["FREQ", "VPP", "VRMS"])
    assert at(measure, "it|  channel=2", explicit=True) == ("it", ["item="])  # (channel given after it)
    assert at(measure, "item='V|") is None and at(measure, "x=[1, |") is None
    found = items(measure, "ch|")
    assert found["channel="].again and found["channel="].detail == "int, default 1, one of 1, 2"
    rf = complete.command_source(described["synth"]["commands"]["rf"])
    assert at(rf, "on=|") == ("", ["false", "true"])  # (JSON: True would be the text "True")
    sweep = complete.command_source(described["synth"]["commands"]["sweep"])
    assert at(sweep, "1 2 |", explicit=True) == ("", ["dwell=", "steps="])
    assert at(sweep, "1 2 3 4 |", explicit=True) is None
    assert at(complete.command_source({"signature": "(<object object at 0x7f>, x=1)"}), "x|") == ("x", ["x="])
    assert at(complete.command_source({}), "|", explicit=True) is None
    texts = complete.command_source({"signature": "(mode: str = 'a')", "params": {"mode": {"choices": [
        "VPP", "1", "two words", "true", 'say "hi"', 2.5, None, False]}}})
    typed = at(texts, "mode=|")[1]
    for value, text in zip(["VPP", "1", "two words", "true", 'say "hi"', 2.5, None, False],
                           ["VPP", '"1"', '"two words"', '"true"', '"say \\"hi\\""', "2.5", "null", "false"], strict=True):
        assert text in typed
        assert cli.parse_params(cli.split_arguments(f"mode={text}")) == ([], {"mode": value})  # (read back as it)


# ---------------------------------------------------------------- the module itself
def test_complete_imports_no_qt_and_nothing_heavy():
    """Over what `import insthub` loads: only itself, and a few modules of the standard library;
    config, recipes and the rest when a source or a checker first needs them."""
    snippet = ("import json, sys, time; sys.path.insert(0, sys.argv[1]); import insthub; before = set(sys.modules); "
               "t = time.perf_counter(); import insthub.complete; "
               "print(json.dumps([time.perf_counter() - t, sorted(set(sys.modules) - before)]))")
    out = subprocess.run([sys.executable, "-I", "-c", snippet, str(HERE)], capture_output=True, text=True, timeout=60,
                         check=True).stdout
    seconds, added = json.loads(out)
    assert [m for m in added if m.split(".")[0] not in sys.stdlib_module_names] == ["insthub.complete"], added
    assert seconds < 0.5
