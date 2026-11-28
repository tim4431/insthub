"""What the window's code editors (editor.py) offer as you type, and the problems they mark, from
what insthub knows itself: the describe() of the devices, insthub's API, the keys of a server
file.  Plain functions, without Qt; nothing is run, and no module is imported that the window
does not have already.

    a source:   source(text, pos, explicit) -> (start, items) | None
                the items (Item) for the cursor at `pos`, best first, each replacing text[start:pos];
                `explicit`: asked for (Ctrl+Space; Tab in a one-line field).  Else the source
                says itself whether to open, as VS Code does: after two letters of a name, after
                a "." whose left side it knows, after the quote of a device's name...; never in a
                comment or a string but such a name.  None or []: nothing to offer.
        python_source(PyContext(...))    a recipe: devices, their commands and properties
                                         (`synth.` after synth = insthub.device("synth")), the
                                         device names in insthub.device("..."), insthub's API,
                                         Bus, modules loaded already, keywords, names of the buffer
        toml_source(TomlContext(...))    a server file, the "more keys" of a device, devices.toml:
                                         tables, insthub's keys, the driver's arguments, values
        command_source(command)          the arguments of one command, as typed in the Commands
                                         tab (cli.split_arguments): name=, then its choices
    a checker:  checker(text) -> [Problem]
        python_problems(text)            what makes it not Python (compile's SyntaxError)
        toml_problems(text, kind)        what makes it not TOML, and what config says of a server
                                         file without importing a driver
    rank(prefix, items)                  VS Code's fuzzy order: 'fr' finds frequency, 'ma' not format

`import insthub` never imports this module: only the window's editors do.
"""
from __future__ import annotations

import dataclasses
import keyword
import logging
import re
import sys
from collections.abc import Callable
from functools import lru_cache, partial

_log = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class Item:
    """One completion.  `kind`: device, command, property, method, function, class, module, keyword,
    builtin, name, param, key, table, value or snippet (the popup's icon); `detail`: one short line
    (a signature, "10 to 24000 MHz", "read-only"); `doc`: what it is; `insert`: the text that
    replaces the typed prefix (default: `text`); `danger`: marked dangerous; `again`: once it is
    in, ask again (a TOML key goes in as "key = ", then its values are offered); `back`: the
    cursor goes that many characters before the end of what is put in (into the quotes of '""');
    `matched`: where in `text` the letters typed are, as rank() matched them (the popup draws them
    in bold; two items that differ only there are equal)."""

    text: str
    kind: str
    detail: str = ""
    doc: str = ""
    insert: str | None = None
    danger: bool = False
    again: bool = False
    back: int = 0
    matched: tuple[int, ...] = dataclasses.field(default=(), compare=False)


@dataclasses.dataclass(frozen=True)
class Problem:
    """What is wrong at line `line` (1-based) of a buffer, from column `col` (0-based) to `end_col`
    (None: the end of the line)."""

    line: int
    col: int
    end_col: int | None
    message: str
    severity: str = "error"  #: "error" or "warning"


@dataclasses.dataclass
class PyContext:
    """What a recipe's editor knows: the devices (name -> describe(), {} for one whose server does
    not answer), a few words on each for the popup (`where`: its server, "simulated"), the
    recipe's parameters, and the file the buffer is (`path`: then a device a recipes file beside
    it names is known too)."""

    devices: dict[str, dict] = dataclasses.field(default_factory=dict)
    where: dict[str, str] = dataclasses.field(default_factory=dict)
    params: tuple[str, ...] = ()
    path: str | None = None


@dataclasses.dataclass
class TomlContext:
    """What a TOML editor knows.  A whole server file (`kind` "server"): each [devices.NAME] says
    its driver, whose constructor's arguments `args_of(driver)` gives (None: not known yet, so it
    is asked again the next time; anything else is kept).  The keys of one device
    (ServerDialog's "more keys"): `table` ("devices.synth"), its `driver` and the `args` of its
    constructor; `skip`: keys not to offer (those the dialog has fields for).  devices.toml: `kind`
    "devices".  `args`: (name, default as text or None[, whether the default is text]), as
    forms.constructor_args gives them; `drivers`: ("module:Class", a few words) to offer for a
    driver; `devices`: describe() by device name, for the names in poll, dangerous and meta."""

    table: str | None = None
    driver: str = ""
    args: tuple = ()
    drivers: tuple[tuple[str, str], ...] = ()
    devices: dict[str, dict] = dataclasses.field(default_factory=dict)
    args_of: Callable | None = None
    kind: str = "server"
    skip: tuple[str, ...] = ()


Source = Callable[[str, int, bool], "tuple[int, list[Item]] | None"]


def _guarded(fn) -> Source:
    """The source of `fn(text, pos, explicit)`, `pos` brought within the text, that offers nothing
    if it fails, and says so in the log."""

    def source(text: str, pos: int, explicit: bool = False):
        try:
            return fn(text, max(0, min(pos, len(text))), explicit)
        except Exception:  # noqa: BLE001 - a completion that fails must never break the editor
            _log.exception("completion failed")
            return None

    return source


# ---------------------------------------------------------------- ranking
_DOMAIN = frozenset({"device", "command", "property", "param", "key", "table", "value", "snippet"})
#: Of two items of one text, the one of the kind that comes first here is kept.
_KINDS = {kind: n for n, kind in enumerate(("device", "command", "property", "param", "key", "table", "value",
                                             "snippet", "method", "function", "class", "module", "builtin",
                                             "keyword", "name"))}
_SEPARATORS = frozenset("_.-:/ =\"'[({<,")


def rank(prefix: str, items) -> list[Item]:
    """The items that match `prefix`, best first, as VS Code orders them: the prefix's first
    letter must start a word of the item (or its start), and runs of letters together, the
    same case and starts of words count; then the shorter.  What insthub knows of the devices
    (and keys, values) comes before Python's names, and of two that match as well, the buffer's
    before Python's own.  One item per text; dunder names only for a prefix that starts with "_".
    Each item says where the prefix's letters are in its text (`matched`)."""
    dunders = prefix.startswith("_")
    best: dict[str, tuple[int, tuple, Item]] = {}
    for item in items:
        text = item.text
        if not dunders and len(text) > 4 and text.startswith("__") and text.endswith("__"):
            continue
        found = _score(prefix, text)
        if found is None:
            continue
        kept = best.get(text)
        if kept is None or _KINDS.get(item.kind, 99) < _KINDS.get(kept[2].kind, 99):
            best[text] = (*found, item)
    if prefix:
        def order(entry):
            score, _, item = entry
            return _group(item.kind) > 0, -score, _group(item.kind), len(item.text), item.text.lower()
    else:  # (by name, a value after the names, as `channel=` before 'VPP')
        def order(entry):
            item = entry[2]
            return _group(item.kind), item.kind == "value", item.text.startswith("_"), item.text.lower().strip("'\"")
    return [dataclasses.replace(item, matched=matched) if matched else item
            for _, matched, item in sorted(best.values(), key=order)]


def _group(kind: str) -> int:
    """0: what insthub knows (devices, keys, values); 1: names of the buffer or of a module;
    2: Python's own (keywords, builtins), which come last of two that match as well."""
    return 0 if kind in _DOMAIN else 2 if kind in ("builtin", "keyword") else 1


@lru_cache(maxsize=8192)
def _starts(label: str) -> tuple[int, ...]:
    """Where the words of a label start: its start, after a separator, a capital after a small
    letter (SimSynth), a digit after a letter."""
    found = [0]
    for i in range(1, len(label)):
        a, b = label[i - 1], label[i]
        if (a in _SEPARATORS and b not in _SEPARATORS) or (b.isupper() and a.islower()) or \
                (b.isdigit() and not a.isdigit()):
            found.append(i)
    return tuple(found)


def _score(prefix: str, label: str) -> tuple[int, tuple[int, ...]] | None:
    """How well a label matches a prefix (higher is better), and where in the label the prefix's
    letters are; None if it does not match."""
    if not prefix:
        return 0, ()
    if len(prefix) > len(label):
        return None
    low, typed = label.lower(), prefix.lower()
    if typed[0] not in low:
        return None
    starts = _starts(label)
    best = None
    for first in starts:
        if low[first] != typed[0]:
            continue
        score, at, hits = (4 if first == 0 else 2) + 1 + (label[first] == prefix[0]), first, [first]
        for j in range(1, len(typed)):
            ch = typed[j]
            if at + 1 < len(low) and low[at + 1] == ch:  # the next letter: a run
                at, gain = at + 1, 3
            else:
                k = next((s for s in starts if s > at and low[s] == ch), None)  # the start of a word
                gain = 2
                if k is None:
                    k, gain = low.find(ch, at + 1), -1  # anywhere: a gap
                    if k < 0:
                        score = None
                        break
                at = k
            hits.append(at)
            score += gain + 1 + (label[at] == prefix[j])
        if score is not None and (best is None or score > best[0]):
            best = score, hits
    if best is None:
        return None
    return best[0] + 3 * (low == typed), tuple(best[1])


def _offer(start: int, prefix: str, items, explicit: bool):
    """(start, the items ranked), or None if there are none, or (unless asked) only the very word typed."""
    ranked = rank(prefix, items)
    if not ranked or (not explicit and all((i.insert if i.insert is not None else i.text) == prefix for i in ranked)):
        return None
    return start, ranked


def _first_line(text) -> str:
    return (text or "").strip().split("\n")[0].strip() if isinstance(text, str) else ""


# ---------------------------------------------------------------- what Python offers itself
@lru_cache(maxsize=1)
def _keywords() -> tuple[Item, ...]:
    words = [*keyword.kwlist, "match", "case"]
    return tuple(Item(w, "keyword") for w in words)


@lru_cache(maxsize=1)
def _builtins() -> tuple[Item, ...]:
    import builtins

    return tuple(_object_item(name, value, "builtin") for name, value in vars(builtins).items()
                 if not name.startswith("_"))


def _signature(obj, drop_first: bool = False) -> str:
    """Its signature as describe() shows one: "(stream: str) -> Frame | None", annotations made text
    by `from __future__ import annotations` without quotes."""
    import inspect

    from .device import _shown

    try:
        sig = inspect.signature(obj)
    except (TypeError, ValueError, RecursionError):
        return ""
    if drop_first:
        sig = sig.replace(parameters=list(sig.parameters.values())[1:])
    return _shown(sig)


def _kind_of(value) -> str:
    import types

    return "module" if isinstance(value, types.ModuleType) else "class" if isinstance(value, type) else \
        "function" if callable(value) else "name"


def _object_item(name: str, value, kind: str | None = None) -> Item:
    """An item for a Python object, as vars() of a module holds it (nothing is looked up on it but
    its signature and doc)."""
    import types

    kind = kind or _kind_of(value)
    detail = _signature(value) if callable(value) and not isinstance(value, types.ModuleType) else ""
    doc = getattr(value, "__doc__", None) if callable(value) or isinstance(value, types.ModuleType) else None
    return Item(name, kind, detail, _first_line(doc))


_MODULE_ITEMS: dict = {}  #: (module name, how many names it has) -> its items, without details


def _module_items(module) -> tuple[list[Item], dict]:
    """What `module.` offers (vars(), never getattr), and its names' values; the details (signatures,
    docs) are left to _detailed, for the few items shown."""
    values = dict(vars(module))
    key = (getattr(module, "__name__", ""), len(values))
    items = _MODULE_ITEMS.get(key)
    if items is None:
        if len(_MODULE_ITEMS) > 64:
            _MODULE_ITEMS.clear()
        items = _MODULE_ITEMS[key] = [Item(name, _kind_of(value)) for name, value in values.items()]
    return items, values


def _detailed(found, values: dict, shown: int = 30):
    """An _offer() with the first items given their signature and doc (from `values`)."""
    if found is None:
        return None
    start, items = found
    return start, [dataclasses.replace(_object_item(i.text, values[i.text], i.kind), matched=i.matched)
                   if n < shown and not i.detail and i.text in values else i for n, i in enumerate(items)]


@lru_cache(maxsize=1)
def _api() -> tuple[Item, ...]:
    """insthub's public API (insthub.__all__)."""
    import insthub

    return tuple(_object_item(name, vars(insthub)[name]) for name in insthub.__all__ if name in vars(insthub))


@lru_cache(maxsize=1)
def _bus() -> tuple[Item, ...]:
    """What `dev.bus` has."""
    from .client import Bus

    items = [Item(name, "method", _signature(value, True), _first_line(value.__doc__))
             for name, value in vars(Bus).items() if not name.startswith("_") and callable(value)]
    items += [Item("address", "name", "its server's address"), Item("name", "name", "the device's name"),
              Item("timeout", "name", "how long a blocking call waits (s), None: as long as it takes")]
    return tuple(items)


@lru_cache(maxsize=1)
def _remote_method() -> tuple[Item, ...]:
    """What a device's command has (`dev.sweep.future(...)`)."""
    from .client import RemoteMethod

    return tuple(Item(name, "method", "", _first_line(vars(RemoteMethod)[name].__doc__))
                 for name in ("future", "notify", "aio"))


def _property_detail(info: dict) -> str:
    from .client import meta_text

    parts = [meta_text(info["meta"])] if info.get("meta") else []
    if not info.get("settable", True):
        parts.append("read-only")
    return ", ".join(p for p in parts if p)


def _members(described: dict) -> list[Item]:
    """What `dev.` offers for a device (its describe(), {} if not known): its commands and
    properties, then what the proxy has (bus, and Bus's shortcuts the device does not shadow)."""
    from .client import Bus

    commands, props = described.get("commands") or {}, described.get("properties") or {}
    items = [Item(name, "command", c.get("signature", ""), _first_line(c.get("doc")), danger=bool(c.get("dangerous")))
             for name, c in commands.items()]
    items += [Item(name, "property", _property_detail(p), _first_line(p.get("doc")), danger=bool(p.get("dangerous")))
              for name, p in props.items()]
    items.append(Item("bus", "module", "Bus", "everything of the device that is not its own: streams, status, ..."))
    bus = {item.text: item for item in _bus()}
    items += [bus[name] for name in sorted(Bus.SHORTCUTS) if name not in commands and name not in props and name in bus]
    return items


# ---------------------------------------------------------------- signatures
@dataclasses.dataclass(frozen=True)
class _Param:
    name: str
    kind: str = "any"  #: "any" (by position or name), "positional" (only), "keyword" (only), "*", "**"
    default: str | None = None  #: as written
    annotation: str = ""


@lru_cache(maxsize=1024)
def _parsed_signature(signature: str) -> tuple[_Param, ...]:
    """The parameters of a signature as describe() writes it, "(on: bool = True) -> bool"."""
    import ast

    try:
        args = ast.parse(f"def _{signature}: pass").body[0].args
    except (SyntaxError, ValueError, IndexError, AttributeError, RecursionError):
        return _loose_signature(signature)

    def text(node) -> str | None:
        return None if node is None else ast.unparse(node)

    positional = [*args.posonlyargs, *args.args]
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    found = [_Param(a.arg, "positional" if i < len(args.posonlyargs) else "any", text(d), text(a.annotation) or "")
             for i, (a, d) in enumerate(zip(positional, defaults, strict=True))]
    if args.vararg:
        found.append(_Param(args.vararg.arg, "*"))
    found += [_Param(a.arg, "keyword", text(d), text(a.annotation) or "")
              for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True)]
    if args.kwarg:
        found.append(_Param(args.kwarg.arg, "**"))
    return tuple(found)


def _loose_signature(signature: str) -> tuple[_Param, ...]:
    """The names of a signature Python cannot read (a default written as <object at 0x...>)."""
    inner = signature.strip()
    inner = inner[1:inner.rfind(")")] if inner.startswith("(") and ")" in inner else inner
    found, kind = [], "any"
    for part in _split_arguments(inner):
        part = part.strip()
        if part == "/":
            found = [dataclasses.replace(p, kind="positional") for p in found]
            continue
        if part == "*":
            kind = "keyword"
            continue
        m = re.match(r"(\*{0,2})([^\W\d]\w*)\s*(?::\s*([^=]*))?(?:=\s*(.*))?$", part, re.DOTALL)
        if m:
            star, name, annotation, default = m.groups()
            if star:
                found.append(_Param(name, star))
                kind = "keyword"
            else:
                found.append(_Param(name, kind, default.strip() if default else None, (annotation or "").strip()))
    return tuple(found)


def _python_params(obj, drop_first: bool = False) -> tuple[_Param, ...] | None:
    import inspect

    try:
        sig = inspect.signature(obj)
    except (TypeError, ValueError, RecursionError):
        return None
    kinds = {inspect.Parameter.POSITIONAL_ONLY: "positional", inspect.Parameter.POSITIONAL_OR_KEYWORD: "any",
             inspect.Parameter.VAR_POSITIONAL: "*", inspect.Parameter.KEYWORD_ONLY: "keyword",
             inspect.Parameter.VAR_KEYWORD: "**"}
    params = list(sig.parameters.values())[1 if drop_first else 0:]

    def annotation(p) -> str:
        a = p.annotation
        return "" if a is p.empty else a if isinstance(a, str) else getattr(a, "__name__", None) or repr(a)

    return tuple(_Param(p.name, kinds[p.kind], None if p.default is p.empty else repr(p.default), annotation(p))
                 for p in params)


def _values(param: _Param, meta: dict | None) -> list:
    """The values a parameter takes, if it says (choices, Literal[...], or a bool)."""
    import ast

    choices = (meta or {}).get("choices")
    if isinstance(choices, list) and choices:
        return list(choices)
    m = re.fullmatch(r"(?:typing\.)?Literal\[(.*)\]", param.annotation.strip(), re.DOTALL)
    if m:
        try:
            found = ast.literal_eval(f"[{m.group(1)}]")
            if found:
                return found
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            pass
    if param.annotation.strip() in ("bool", "builtins.bool") or param.default in ("True", "False"):
        return [True, False]
    return []


def _param_detail(param: _Param, meta: dict | None) -> str:
    from .client import meta_text

    parts = [param.annotation] if param.annotation else []
    if param.default is not None:
        parts.append(f"default {param.default}")
    if meta:
        parts.append(meta_text(meta))
    return ", ".join(p for p in parts if p)


def _by_position(params) -> list[_Param]:
    """The parameters that may be given by position, in their order."""
    return [p for p in params if p.kind in ("positional", "any")]


def _param_items(params, meta: dict, positional: int, named: set, value_text: Callable) -> list[Item]:
    """What a call's next argument may be, `positional` arguments given by position and those
    `named` by name: each parameter not given yet, as `name=` (its values offered once it is in),
    then the values of the next one by position, as `value_text(value)` writes them."""
    by_position = _by_position(params)
    free = [p for p in params if p.kind in ("any", "keyword") and p.name not in named and p not in by_position[:positional]]
    items = [Item(f"{p.name}=", "param", _param_detail(p, meta.get(p.name)), "", again=bool(_values(p, meta.get(p.name))))
             for p in free]
    if positional < len(by_position) and by_position[positional].name not in named:
        nxt = by_position[positional]
        items += [Item(value_text(v), "value", nxt.name) for v in _values(nxt, meta.get(nxt.name))]
    return items


def _command_params(command: dict) -> tuple[tuple[_Param, ...], dict]:
    """The parameters of a command (its describe()), and their metadata (name -> meta)."""
    return _parsed_signature(command.get("signature") or "()"), command.get("params") or {}


# ---------------------------------------------------------------- Python: where the cursor is
_PY_MARK = re.compile(r"#|'''|\"\"\"|['\"]|[()\[\]{},]")
_PY_END = {q: re.compile(r"\\.|" + re.escape(q) + ("" if len(q) == 3 else r"|\n"), re.DOTALL) for q in ("'", '"', "'''", '"""')}
_STRING_PREFIX = frozenset("rRbBuUfFtT")
_TOP_STATEMENT = re.compile(r"\n(?:def|class|async|@)\b")


@dataclasses.dataclass
class _Spot:
    """Where a position of a Python buffer is: "code", "comment" or "string"; the brackets open
    there ([char, where, its last comma]; for a string, where it starts); for a string, where its
    quote and its text start, the quote and its prefix ("f", "rb"); for the code of an f-string's
    {...}, where that code starts (`floor`)."""

    kind: str
    stack: list
    start: int = 0
    body: int = 0
    quote: str = ""
    prefix: str = ""
    floor: int = 0


def _spot(text: str, pos: int, floor: int = 0) -> _Spot:
    if floor:  # (the code of an f-string's {...}: read from where it starts)
        stack, i, found = [], floor, None
    else:  # (read from the start of the cursor's line, with what is open there: see _at_line)
        i = text.rfind("\n", 0, pos) + 1
        stack, found = _at_line(text, i)
        if found is not None:  # (a string over lines)
            end = _string_end(text, i, found[0], pos)
            if end is not None:
                i, found = end, None
    if found is None:
        found = _scan(text, i, stack, pos, floor)
    if found is None:
        return _Spot("code", _fresh(text, stack, pos), floor=floor)
    if found == "#":
        return _Spot("comment", stack, floor=floor)
    quote, letters, at = found
    spot = _Spot("string", stack, letters, at + len(quote), quote, text[letters:at].lower(), floor)
    if "f" in spot.prefix or "t" in spot.prefix:
        field = _field(text, spot.body, pos)
        if field is not None:
            return _spot(text, pos, field)
    return spot


def _scan(text: str, i: int, stack: list, end: int, floor: int):
    """Read code from i to `end`, `stack` the brackets open at i (it is changed as they open and
    close): what `end` is in, None (code), "#" (a comment), or the string open there (its quote,
    where its prefix starts, where its quote starts)."""
    while True:
        m = _PY_MARK.search(text, i, end)
        if m is None:
            return None
        mark, at = m.group(), m.start()
        if mark == "#":
            close = text.find("\n", at, end)
            if close < 0:
                return "#"
            i = close + 1
        elif mark[0] in "'\"":
            close = _string_end(text, m.end(), mark, end)
            if close is None:
                letters = at
                while letters > floor and at - letters < 3 and text[letters - 1] in _STRING_PREFIX:
                    letters -= 1
                if letters > floor and (text[letters - 1].isalnum() or text[letters - 1] == "_"):
                    letters = at  # (the end of a name)
                return mark, letters, at
            i = close
        elif mark in "([{":
            stack.append([mark, at, -1])
            i = at + 1
        elif mark in ")]}":
            if stack:
                stack.pop()
            i = at + 1
        else:
            if stack:
                stack[-1][2] = at
            i = at + 1


#: (the text before a line, what _scan found open where it starts: the brackets, and the string or None)
_line_start: tuple = ("", [], None)


def _at_line(text: str, start: int) -> tuple[list, tuple | None]:
    """The brackets and the string (or None) open at `start`, where a line starts, as _scan reads
    them from the text's start.  They are kept for the last line asked about, by the text before
    it, which stays the same while that line is typed: a key then reads only its own line."""
    global _line_start
    before, stack, found = _line_start
    if len(before) != start or not text.startswith(before):
        stack = []
        found = _scan(text, 0, stack, start, 0)  # (never in a comment: it ends where its line does)
        _line_start = text[:start], stack, found
    return [list(b) for b in stack], found


def _fresh(text: str, stack: list, pos: int) -> list:
    """The brackets still open at pos, but those a def, class or decorator at the start of a line
    after them leaves behind (a bracket left open in a buffer being typed)."""
    if stack:
        last = None
        for last in _TOP_STATEMENT.finditer(text, stack[0][1], pos):  # (the last one)
            pass
        if last is not None:
            return [b for b in stack if b[1] > last.start()]
    return stack


def _string_end(text: str, body: int, quote: str, pos: int) -> int | None:
    """Where a string that starts at `body` ends (after its quote), or None if it is open at pos.
    One of one quote ends at its line's end at the latest (that is no Python, but it is typed)."""
    pattern, i = _PY_END[quote], body
    while True:
        m = pattern.search(text, i, pos)
        if m is None:
            return None
        if m.group()[0] == "\\":
            i = m.end()
        elif m.group() == "\n":
            return m.start()
        else:
            return m.end()


def _field(text: str, body: int, pos: int) -> int | None:
    """Where the code of the {...} of an f-string that pos is in starts (None: in its text)."""
    opens, i = [], body
    while i < pos:
        ch = text[i]
        if ch in "{}" and not opens and text.startswith(ch * 2, i) and i + 1 < pos:
            i += 2  # {{ and }}: a brace of the text
            continue
        if ch == "{":
            opens.append(i)
        elif ch == "}" and opens:
            opens.pop()
        i += 1
    return opens[0] + 1 if opens else None


def _is_name_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _word_start(text: str, pos: int, floor: int) -> int:
    i = pos
    while i > floor and _is_name_char(text[i - 1]):
        i -= 1
    return i


def _primary(text: str, end: int, floor: int) -> int:
    """Where the expression that ends at `end` starts: names, dots, calls and subscripts, as
    `insthub.device("synth").with_timeout(2)`."""
    i, steps = end, 0
    while i > floor and steps < 64:
        steps += 1
        ch = text[i - 1]
        if _is_name_char(ch):
            i = _word_start(text, i, floor)
            if i > floor and text[i - 1] == ".":
                i -= 1
                continue
            break
        if ch in ")]":
            opened = _opening(text, i - 1, floor)
            if opened is None:
                break
            i = opened
            continue
        break
    return i


def _opening(text: str, close: int, floor: int) -> int | None:
    """The bracket that the one at `close` closes (strings in between skipped, as well as can be
    done backwards), within 2000 characters."""
    depth, i, low = 0, close, max(floor, close - 2000)
    while i >= low:
        ch = text[i]
        if ch in ")]}":
            depth += 1
        elif ch in "([{":
            depth -= 1
            if depth == 0:
                return i
        elif ch in "'\"":
            j = text.rfind(ch, low, i)
            while j > low and text[j - 1] == "\\":
                j = text.rfind(ch, low, j)
            if j < 0:
                return None
            i = j
        i -= 1
    return None


def _split_arguments(segment: str) -> list[str]:
    """A call's arguments as written: split at its commas, but not inside brackets or strings."""
    parts, depth, quote, i, start = [], 0, None, 0, 0
    while i < len(segment):
        ch = segment[i]
        if quote:
            if ch == "\\":
                i += 1
            elif segment.startswith(quote, i):
                i += len(quote) - 1
                quote = None
        elif ch in "'\"":
            quote = ch * 3 if segment.startswith(ch * 3, i) else ch
            i += len(quote) - 1
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(segment[start:i])
            start = i + 1
        i += 1
    parts.append(segment[start:])
    return parts


_KEYWORD_ARG = re.compile(r"\s*([^\W\d]\w*)\s*=(?!=)")


def _given(arguments: list[str]) -> tuple[int, set[str]]:
    """(how many are given by position, the names given) of a call's arguments before the one typed."""
    positional, named, counting = 0, set(), True
    for arg in arguments:
        m = _KEYWORD_ARG.match(arg)
        if m:
            named.add(m.group(1))
        elif arg.lstrip().startswith("*"):
            counting = False  # (*args: how many is not known)
        elif arg.strip() and counting:
            positional += 1
    return positional, named


def _named_after(text: str, pos: int) -> set[str]:
    """The names given in the rest of a call, after the argument at pos."""
    depth, i, end = 0, pos, min(len(text), pos + 2000)
    while i < end:
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                break
        elif ch in "'\"":
            close = text.find(ch, i + 1, end)
            i = end if close < 0 else close
        i += 1
    return {m.group(1) for arg in _split_arguments(text[pos:i])[1:] if (m := _KEYWORD_ARG.match(arg))}


# ---------------------------------------------------------------- Python: what the buffer says
@dataclasses.dataclass
class _Buffer:
    """What a buffer says (with the line being typed cut, see _View): its _View (None: it cannot
    be read), its names, the modules its imports name (name -> module), and the attribute names
    it uses."""

    view: object
    names: list
    imports: dict
    attributes: set


class _View:
    """An editor's buffer of a recipes file, read as check() reads a file (recipes.Names: `names`,
    of its tree), once made into Python if it is half typed (_repaired); and its lines, for the
    function that holds a line."""

    def __init__(self, names, lines: list[str]):
        self.names, self.tree, self.lines = names, names.tree, lines

    @classmethod
    def of(cls, source: str, line: int, path=None) -> _View | None:
        """The buffer `source`, typed at line `line` (1-based), read as _repaired() says (None:
        nothing can be read).  `path`: the file it is, so that a device a recipes file beside it
        names is found too."""
        from . import recipes

        tree = _repaired(source, line)
        if tree is None:
            return None
        try:
            return cls(recipes.Names(tree, path), source.split("\n"))
        except Exception:  # noqa: BLE001 - code insthub cannot follow (as recipes' _parse): nothing to say
            return None

    def function(self, line: int):
        """The function that holds line `line`: a top-level one, or a method of a top-level class.
        An indented line after its end and before the next statement is its too (being typed, or
        cut by _repaired)."""
        import ast

        text = self.lines[line - 1] if 0 < line <= len(self.lines) else ""
        indented = not text.strip() or text[:1].isspace()
        node = _holder(self.tree.body, line, indented)
        if isinstance(node, ast.ClassDef):
            node = _holder(node.body, line, indented)
        return node if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else None

    def bindings(self, line: int) -> dict[str, str]:
        """The variables that are a device where line `line` is, as check() reads them: name -> the
        device's name, for the function that holds the line (its own, and the top level's it does
        not shadow), or the top level."""
        return self.names.bindings(self.function(line))

    def device_of(self, node, line: int) -> str | None:
        """The device an expression at line `line` is (insthub.device("synth"), a name bound to one,
        dev.with_timeout(1)), or None."""
        return self.names.device_of(node, self.function(line))


def _holder(body: list, line: int, indented: bool):
    """The statement of `body` that holds line `line`: the last that starts at or before it, if
    the line is in it, or (`indented`) after it and before the next statement."""
    found = None
    starts = [min([d.lineno for d in getattr(node, "decorator_list", ())] + [node.lineno]) for node in body]
    for node, start, after in zip(body, starts, [*starts[1:], float("inf")][:len(body)], strict=True):
        if start > line:
            break
        found = node if line <= node.end_lineno or (indented and line < after) else None
    return found


def _repaired(source: str, line: int):
    """The tree of `source`; else of it made into Python as an editor's half-typed buffer may need:
    line `line` cut (its statement made `pass`, so that its block stays one), and from the line
    above where a bracket it leaves open was opened; else without that line; else without every
    top-level statement that is still not Python.  Lines keep their numbers.  None: none parses."""
    tree, error = _parsed(source)
    lines = source.split("\n")
    if tree is not None or not 1 <= line <= len(lines):
        return tree

    def cut(first: int) -> list[str]:  # lines first..line as one `pass`
        text = lines[first - 1]
        return [*lines[:first - 1], text[:len(text) - len(text.lstrip())] + "pass", *[""] * (line - first),
                *lines[line:]]

    last = cut(line)
    tree, error = _parsed("\n".join(last))
    at = error.lineno if tree is None and error is not None and error.lineno else line
    if at < line and not any(map(_starts_statement, lines[at:line])):  # a call over several lines, say
        above = cut(at)
        tree, _ = _parsed("\n".join(above))
        last = last if tree is None else above
    if tree is None:
        tree, _ = _parsed("\n".join([*lines[:line - 1], "", *lines[line:]]))
    if tree is None:
        tree, _ = _parsed("\n".join(_python_only(last)))
    return tree


def _parsed(source: str):
    """(its tree, or why it is not Python: None if that is not a SyntaxError)."""
    import ast
    import warnings

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # (a SyntaxWarning, as for "\d", is for when it runs)
            return ast.parse(source), None
    except SyntaxError as e:
        return None, e
    except (ValueError, MemoryError, RecursionError):
        return None, None


def _python_only(lines: list[str]) -> list[str]:
    """The lines of a module, each top-level statement that is not Python alone made blank from
    the line where it stops being Python (its lines above stay, as far as they parse)."""
    starts = [i for i, text in enumerate(lines) if _starts_statement(text)]
    # (a decorator's line and its def are one statement)
    starts = [i for n, i in enumerate(starts) if n == 0 or not lines[starts[n - 1]].startswith("@")]
    out = list(lines)
    for begin, end in zip([0, *starts], [*starts, len(lines)], strict=True):
        tree, error = _parsed("\n".join(lines[begin:end]))
        if tree is not None:
            continue
        out[begin:end] = [""] * (end - begin)
        at = error.lineno if error is not None and error.lineno else 0  # (in the statement)
        if 1 < at <= end - begin:
            text = lines[begin + at - 1]
            above = lines[begin:begin + at - 1]
            for head in ([*above, text[:len(text) - len(text.lstrip())] + "pass"], [*above, ""]):
                if _parsed("\n".join(head))[0] is not None:
                    out[begin:begin + at] = head
                    break
    return out


def _starts_statement(text: str) -> bool:
    """Whether a line starts a top-level statement (a guess, for a buffer that is not Python)."""
    return text[:1] not in ("", " ", "\t", "#", ")", "]", "}") and \
        not text.startswith(("else", "elif", "except", "finally"))


#: The words of code (the group): strings and comments are matched, so that their words are not.
_WORD = re.compile(r"#[^\n]*|[rRbBuUfFtT]{0,2}(?:'''(?:[^\\]|\\.)*?(?:'''|$)|\"\"\"(?:[^\\]|\\.)*?(?:\"\"\"|$)"
                   r"|'(?:[^'\\\n]|\\.)*'?|\"(?:[^\"\\\n]|\\.)*\"?)|\d\w*|\.[ \t]*[^\W\d]\w*|([^\W\d]\w*)", re.DOTALL)
_ATTRIBUTE = re.compile(r"\.[ \t]*([^\W\d]\w*)")


def _read_buffer(text: str, line: int, path) -> _Buffer:
    """What a buffer says: the words in it (as VS Code offers them), each function and class it
    defines with its parameters and doc, what its imports name."""
    import ast

    view = _View.of(text, line, path)
    attributes = set(_ATTRIBUTE.findall(text))
    names, imports = {}, {}
    for node in [] if view is None else view.names.statements():
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names[node.name] = Item(node.name, "function", _parameters(node.args), _first_line(ast.get_docstring(node)))
        elif isinstance(node, ast.ClassDef):
            names[node.name] = Item(node.name, "class", "", _first_line(ast.get_docstring(node)))
        elif isinstance(node, ast.Import):
            for a in node.names:
                name = a.asname or a.name.split(".")[0]
                imports[name] = a.name if a.asname else a.name.split(".")[0]
                names[name] = Item(name, "module", imports[name] if a.asname else "")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for a in node.names:
                if a.name == "*":
                    continue
                name = a.asname or a.name
                imports[name] = f"{node.module}.{a.name}"
                found = _imported(node.module, a.name)
                names[name] = Item(name, found.kind, found.detail, found.doc) if found else Item(name, "name")
    for word in set(_WORD.findall(text)) - set(names) - {""}:  # (not attributes: `synth.power` is no name)
        if not keyword.iskeyword(word):
            names[word] = Item(word, "name")
    return _Buffer(view, list(names.values()), imports, attributes)


def _defines(buffer: _Buffer, name: str) -> bool:
    """Whether the buffer makes `name` its own (a def, a class, an import), so that a builtin or a
    module of that name is not what it is: a word used (`print('a')` on another line) is not."""
    return name in buffer.imports or any(i.text == name and i.kind != "name" for i in buffer.names)


def _parameters(args) -> str:
    """A def's parameters by name, as "(a, b, *, c)" (without defaults: ast.unparse is slow)."""
    names = [a.arg for a in [*args.posonlyargs, *args.args]]
    if args.vararg:
        names.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        names.append("*")
    names += [a.arg for a in args.kwonlyargs]
    if args.kwarg:
        names.append(f"**{args.kwarg.arg}")
    return f"({', '.join(names)})"


def _imported(module: str, name: str) -> Item | None:
    """What `from module import name` names, if that module is loaded: its attribute (as Python
    takes it: insthub.device is the function, not the module of that name), else a submodule."""
    loaded = sys.modules.get(module)
    if loaded is None:
        return None
    value = vars(loaded).get(name, sys.modules.get(f"{module}.{name}"))
    return None if value is None else _object_item(name, value)


# ---------------------------------------------------------------- Python: the source
def python_source(ctx: PyContext | None = None) -> Source:
    """The completions of a recipe's editor (see the module's docstring)."""
    return _guarded(_Python(ctx or PyContext()).complete)


_DEFINING = re.compile(r"[ \t]*(?:async[ \t]+)?(?:def|class)[ \t]+\w*$|.*\bas[ \t]+\w*$")
_FROM_MODULE = re.compile(r"[ \t]*from[ \t]+([\w.]*)$")
_IMPORT_MODULE = re.compile(r"[ \t]*import[ \t]+(?:[\w.]+(?:[ \t]+as[ \t]+\w+)?[ \t]*,[ \t]*)*([\w.]*)$")
_FROM_NAMES = re.compile(r"[ \t]*from[ \t]+([\w.]+)[ \t]+import[ \t]+\(?(?:[ \t]*\w+(?:[ \t]+as[ \t]+\w+)?[ \t]*,)*"
                         r"[ \t]*(\w*)$")
_NAME_TEXT = re.compile(r"[\w.\-:]*")  #: what the name of a device, command or stream is made of
_COMMENT_END = re.compile(r"#[^'\"]*$")  #: a comment at the end of a line (one with no quote in it)
_NEXT_CODE = re.compile(r"(?:[ \t]*\n)*([ \t]*)\S")  #: the indent of the next line that is not blank
#: dev.bus.<this>("..."), dev.<this>("..."): what the string names, and the parameter it is
_NAMED = {"call": ("commands", "command"), "future": ("commands", "command"), "get": ("properties", "prop"),
          "set": ("properties", "prop"), "subscribe": ("streams", "stream"), "latest": ("streams", "stream"),
          "task": ("tasks", "name")}
#: (a buffer, its line being typed cut; that line; its file) -> what it says (_Buffer): the last 4 read, for
#: every source, so that a source made again for the same buffer (a new PyContext) does not read it again
_BUFFERS: dict = {}


class _Python:
    def __init__(self, ctx: PyContext):
        self.ctx = ctx

    # ------------------------------------------------ the buffer
    def buffer(self, text: str, pos: int) -> tuple[_Buffer, int]:
        """What the buffer says, its line being typed cut (so that it is read once per line), and that line."""
        line = text.count("\n", 0, pos) + 1
        start = text.rfind("\n", 0, pos) + 1
        end = text.find("\n", pos)
        end = len(text) if end < 0 else end
        typed = text[start:end]
        # (a line that opens a block, as `for f in freqs:`, is cut to one that does too: with `pass`,
        # the block under it would make the buffer not Python, and it would be read the slow way)
        lead = typed[:len(typed) - len(typed.lstrip())]
        below = _NEXT_CODE.match(text, end + 1) if end < len(text) else None
        opens = _COMMENT_END.sub("", typed).rstrip().endswith(":") and below is not None \
            and len(below.group(1).expandtabs(8)) > len(lead.expandtabs(8))
        cut = text[:start] + lead + ("if 1:" if opens else "pass") + text[end:]
        key = (cut, line, self.ctx.path)
        found = _BUFFERS.get(key)
        if found is None:
            found = _read_buffer(cut, line, self.ctx.path)
            if len(_BUFFERS) >= 4:
                _BUFFERS.pop(next(iter(_BUFFERS)))
            _BUFFERS[key] = found
        return found, line

    def bindings(self, buffer: _Buffer, line: int) -> dict[str, str]:
        return {} if buffer.view is None else buffer.view.bindings(line)

    def device_of(self, node, buffer: _Buffer, line: int) -> str | None:
        """The device an expression is: insthub.device("synth"), a name bound to one, x.with_timeout(1)."""
        import ast

        if buffer.view is not None:
            found = buffer.view.device_of(node, line)
            if found:
                return found
        if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) and \
                isinstance(node.args[0].value, str) and self.is_device_function(node.func, buffer):
            return node.args[0].value  # (insthub.device("x"), the buffer read or not)
        return None

    def is_device_function(self, node, buffer: _Buffer) -> bool:
        """Whether `node` (what a call calls) is insthub's device(), as recipes.is_device_function()
        says: `insthub.device` is, also in a buffer that does not import insthub or cannot be read."""
        from . import recipes

        names = getattr(buffer.view, "names", None)
        return recipes.is_device_function(node, {"insthub", *(names.insthub if names else ())},
                                          names.device_funcs if names else ())

    def described(self, device: str) -> dict:
        return self.ctx.devices.get(device) or {}

    def device_names(self) -> list[Item]:
        items = []
        for name in sorted({*self.ctx.devices, *self.ctx.where}):
            d = self.described(name)
            detail = self.ctx.where.get(name) or " ".join(filter(None, [d.get("type", ""),
                                                                        "simulated" if d.get("simulated") else ""]))
            items.append(Item(name, "device", detail, _first_line(d.get("doc"))))
        return items

    def module_of(self, node, buffer: _Buffer):
        """The module (loaded already) an expression names: np, np.linalg, os.path."""
        import ast
        import types

        parts = []
        while isinstance(node, ast.Attribute):
            parts.insert(0, node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return None
        name = buffer.imports.get(node.id)
        if name is None and node.id in sys.modules and not _defines(buffer, node.id):
            name = node.id  # (typed before its import)
        if name and "." in name:  # from os import path: the attribute, as Python takes it (insthub.device: a function)
            parent, _, last = name.rpartition(".")
            found = vars(sys.modules[parent]).get(last) if parent in sys.modules else None
        else:
            found = sys.modules.get(name) if name else None
        for part in parts:
            if not isinstance(found, types.ModuleType):
                return None
            found = vars(found).get(part)  # (never getattr: nothing of the module runs)
        return found if isinstance(found, types.ModuleType) else None

    def target(self, node, buffer: _Buffer, line: int):
        """What the left side of a "." is: ("insthub",), ("device", name), ("bus", name),
        ("command", name, command), ("module", module), or None."""
        import ast

        names = getattr(buffer.view, "names", None)
        if isinstance(node, ast.Name) and node.id in {"insthub", *(names.insthub if names else ())} and \
                buffer.imports.get(node.id, "insthub") == "insthub":
            return ("insthub",)
        device = self.device_of(node, buffer, line)
        if device:
            return "device", device
        if isinstance(node, ast.Attribute):
            owner = self.device_of(node.value, buffer, line)
            if owner and node.attr == "bus":
                return "bus", owner
            if owner and node.attr in (self.described(owner).get("commands") or {}):
                return "command", owner, node.attr
        found = self.module_of(node, buffer)
        return None if found is None else ("module", found)

    # ------------------------------------------------ completing
    def complete(self, text: str, pos: int, explicit: bool):
        spot = _spot(text, pos)
        if spot.kind == "comment":
            return None
        buffer, line = self.buffer(text, pos)
        if spot.kind == "string":
            return self.in_string(text, pos, spot, buffer, line, explicit)
        floor = spot.floor
        ws = _word_start(text, pos, floor)
        word = text[ws:pos]
        if word[:1].isdigit():
            return None  # a number
        head = text[max(text.rfind("\n", 0, ws) + 1, floor):pos]
        if floor == 0:
            found = self.imports(head, pos, word, explicit)
            if found is not False:
                return found
            if _DEFINING.match(head):
                return None  # naming a new function, class or alias
        if ws > floor and text[ws - 1] == ".":
            return self.attribute(text, pos, ws, word, floor, buffer, line, explicit)
        if spot.stack and spot.stack[-1][0] == "(":
            found = self.in_call(text, pos, ws, word, spot, buffer, line, explicit)
            if found is not False:
                return found
        if not explicit and len(word) < 2:
            return None
        return _offer(ws, word, self.names(buffer, line), explicit)

    def names(self, buffer: _Buffer, line: int) -> list[Item]:
        """The names a word may be: the buffer's (a device's as a device), the recipe's parameters,
        keywords, builtins."""
        bound = self.bindings(buffer, line)
        items = [Item(name, "device", f"device {device}") for name, device in bound.items()]
        items += [Item(name, "name", "a parameter of the recipe") for name in self.ctx.params]
        return [*items, *buffer.names, *_keywords(), *_builtins()]

    def imports(self, head: str, pos: int, word: str, explicit: bool):
        """In an import statement: modules, or the names of one (False: not in one)."""
        m = _FROM_NAMES.match(head)
        if m:
            module = sys.modules.get(m.group(1))
            if module is None:
                return None
            if m.group(1) == "insthub":
                return _offer(pos - len(word), word, _api(), explicit)
            items, values = _module_items(module)
            items = [i for i in items if not i.text.startswith("_") or word.startswith("_")]
            return _detailed(_offer(pos - len(word), word, items, explicit), values)
        m = _FROM_MODULE.match(head) or _IMPORT_MODULE.match(head)
        if not m:
            return False
        path = m.group(1)
        parent, dot, typed = path.rpartition(".")
        if not explicit and not dot and len(typed) < 2:
            return None
        if dot:
            names = {n[len(parent) + 1:].split(".")[0] for n in list(sys.modules) if n.startswith(parent + ".")}
        else:
            names = {n.split(".")[0] for n in list(sys.modules)} | set(sys.stdlib_module_names) | {"insthub"}
        items = [Item(n, "module") for n in names if n.isidentifier() and (not n.startswith("_") or typed[:1] == "_")]
        return _offer(pos - len(typed), typed, items, explicit)

    def attribute(self, text, pos, ws, word, floor, buffer, line, explicit):
        """After a "." (`synth.fr`)."""
        import ast

        dot = ws - 1
        start = _primary(text, dot, floor)
        left = text[start:dot].strip()
        if not left or left[0].isdigit() or text[dot - 1:dot] == ".":
            return None  # (1.5, a "." alone, ...)
        try:
            node = ast.parse(left, mode="eval").body
        except (SyntaxError, ValueError, MemoryError, RecursionError):
            node = None
        target = None if node is None else self.target(node, buffer, line)
        hidden = not word.startswith("_")
        if target is None:  # an object of which nothing is known: the attribute names the buffer uses
            if not explicit and not word:
                return None
            items = [Item(a, "name") for a in buffer.attributes if a != word]
        elif target[0] == "insthub":
            items = list(_api())
        elif target[0] == "device":
            items = _members(self.described(target[1]))
        elif target[0] == "bus":
            items = list(_bus())
        elif target[0] == "command":
            items = list(_remote_method())
        else:
            items, values = _module_items(target[1])
            items = [i for i in items if not (hidden and i.text.startswith("_"))]
            return _detailed(_offer(ws, word, items, explicit), values)
        return _offer(ws, word, items, explicit)

    def callee(self, text: str, opened: int, floor: int, buffer: _Buffer, line: int):
        """What is called at the bracket at `opened`: (its parameters (None: they cannot be read),
        their metadata (name -> meta), what it is) or None."""
        import ast
        import builtins
        import types

        from .client import Bus, RemoteMethod

        start = _primary(text, opened, floor)
        left = text[start:opened].strip()
        if not left or left[0].isdigit() or _defining(text, opened, floor):
            return None
        try:
            node = ast.parse(left, mode="eval").body
        except (SyntaxError, ValueError, MemoryError, RecursionError):
            return None
        if self.is_device_function(node, buffer):
            import insthub

            return _python_params(insthub.device), {}, ("device function",)
        if isinstance(node, ast.Attribute):
            owner = self.device_of(node.value, buffer, line)
            target = None if owner else self.target(node.value, buffer, line)
            if owner:
                commands = self.described(owner).get("commands") or {}
                props = self.described(owner).get("properties") or {}
                if node.attr in commands:
                    return *_command_params(commands[node.attr]), ("command", owner)
                if node.attr in Bus.SHORTCUTS and node.attr not in props:
                    return _python_params(vars(Bus)[node.attr], True), {}, ("bus", owner, node.attr)
                return None
            if target and target[0] == "bus" and callable(vars(Bus).get(node.attr)):
                return _python_params(vars(Bus)[node.attr], True), {}, ("bus", target[1], node.attr)
            if target and target[0] == "command" and node.attr in vars(RemoteMethod):
                command = self.described(target[1]).get("commands", {}).get(target[2], {})
                return *_command_params(command), ("command", target[1])
            if target and target[0] in ("insthub", "module"):
                where = vars(sys.modules["insthub"]) if target[0] == "insthub" else vars(target[1])
                value = where.get(node.attr)
                if callable(value) and not isinstance(value, types.ModuleType):
                    return _decorator(node.attr) or (_python_params(value), {}, ("function",))
            if node.attr == "recipe":
                return _decorator("recipe")
            return None
        if isinstance(node, ast.Name):
            if node.id == "recipe" and buffer.imports.get("recipe", "insthub.recipes.recipe") == \
                    "insthub.recipes.recipe":
                return _decorator("recipe")
            defined = None if buffer.view is None else \
                next((n for n in buffer.view.names.statements()
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == node.id), None)
            if defined is not None:
                return _parsed_signature(f"({ast.unparse(defined.args)})"), {}, ("function",)
            if node.id in vars(builtins) and not _defines(buffer, node.id):
                return _python_params(vars(builtins)[node.id]), {}, ("function",)
            imported = buffer.imports.get(node.id)
            if imported and "." in imported:
                module, _, name = imported.rpartition(".")
                value = vars(sys.modules[module]).get(name) if module in sys.modules else None
                if callable(value) and not isinstance(value, types.ModuleType):
                    return _python_params(value), {}, ("function",)
        return None

    def in_call(self, text, pos, ws, word, spot, buffer, line, explicit):
        """In the brackets of a call (False: not one known, or not where a parameter goes)."""
        opened = spot.stack[-1][1]
        begin = max(opened, spot.stack[-1][2]) + 1
        if _defining(text, opened, spot.floor):  # a def's parameters: a name being made, but in a default
            return False if re.search(r"[=:]", text[begin:pos]) else None
        found = self.callee(text, opened, spot.floor, buffer, line)
        if found is None or found[0] is None:
            return False
        params, meta, _ = found
        arg = text[begin:pos]
        m = re.fullmatch(r"\s*([^\W\d]\w*)\s*=(?!=)\s*(.*)", arg, re.DOTALL)
        if m:  # name=|: its values
            param = next((p for p in params if p.name == m.group(1)), None)
            values = [] if param is None else _values(param, meta.get(param.name))
            if not values or (m.group(2) and m.group(2) != word):
                return False
            items = [Item(repr(v), "value", "", "") for v in values]
            if word:  # (a name typed: a variable may be the value)
                items += self.names(buffer, line)
            return _offer(ws, word, items, explicit)
        if arg.strip() != word:
            return False  # (an expression: its names)
        if not explicit and len(word) < 2:
            return None
        positional, named = _given(_split_arguments(text[opened + 1:begin]))
        named |= _named_after(text, pos)
        items = _param_items(params, meta, positional, named, repr)
        return _offer(ws, word, [*items, *self.names(buffer, line)], explicit)

    def in_string(self, text, pos, spot, buffer, line, explicit):
        """In a string: the name of a device, command, property, stream, or a choice of a
        parameter, as the call it is given to says; else nothing."""
        if len(spot.quote) == 3 or {"b", "f", "t"} & set(spot.prefix) or not spot.stack or spot.stack[-1][0] != "(":
            return None
        typed = text[spot.body:pos]
        if not _NAME_TEXT.fullmatch(typed):
            return None
        opened = spot.stack[-1][1]
        begin = max(opened, spot.stack[-1][2]) + 1
        m = re.fullmatch(r"\s*(?:([^\W\d]\w*)\s*=\s*)?", text[begin:spot.start])
        if m is None:
            return None  # (not the start of an argument)
        name = m.group(1)
        positional, _ = _given(_split_arguments(text[opened + 1:begin]))
        found = self.callee(text, opened, spot.floor, buffer, line)
        if found is None or found[0] is None:
            return None
        params, meta, what = found
        by_position = _by_position(params)
        param = next((p for p in params if p.name == name), None) if name else \
            by_position[positional] if positional < len(by_position) else None
        if param is None:
            return None
        if what[0] == "device function" and param.name == "name":
            items = self.device_names()
        elif what[0] == "bus" and what[2] in _NAMED and param.name == _NAMED[what[2]][1]:
            key = _NAMED[what[2]][0]
            described = self.described(what[1]).get(key) or {}
            kind = {"commands": "command", "properties": "property"}.get(key, "value")
            items = [Item(n, kind, info.get("signature", "") if key == "commands" else
                          _property_detail(info) if key == "properties" else "",
                          _first_line(info.get("doc")), danger=bool(info.get("dangerous")))
                     for n, info in described.items() if isinstance(info, dict)]
        elif what[0] == "command":
            items = [Item(v, "value") for v in _values(param, meta.get(param.name)) if isinstance(v, str)]
        else:
            return None
        return _offer(spot.body, typed, items, explicit)


def _defining(text: str, opened: int, floor: int) -> bool:
    """Whether the bracket at `opened` holds the parameters of a def (`def name(`)."""
    return re.search(r"\bdef[ \t]+[^\W\d]\w*[ \t]*$", text[max(floor, opened - 80):opened]) is not None


def _decorator(name: str):
    """@recipe(...): its keys (recipes._DECORATOR_KEYS)."""
    if name != "recipe":
        return None
    from . import recipes

    return tuple(_Param(k, "keyword") for k in recipes._DECORATOR_KEYS), {}, ("decorator",)


# ---------------------------------------------------------------- Python: problems
def python_problems(text: str) -> list[Problem]:
    """What makes `text` not Python, as compile() finds it: one Problem, at its line and column,
    with Python's own words ("'(' was never closed"); none if it is Python."""
    import warnings

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # (a SyntaxWarning, as for "\d", is not what is marked)
            compile(text, "<recipe>", "exec", dont_inherit=True)
    except SyntaxError as e:
        line, col = e.lineno, (e.offset or 1) - 1
        if line is None and "\0" in text:  # (null bytes: no line said)
            at = text.index("\0")
            line, col = text.count("\n", 0, at) + 1, at - text.rfind("\n", 0, at) - 1
        end = e.end_offset - 1 if e.end_lineno == e.lineno and e.end_offset and e.end_offset > (e.offset or 0) else None
        return [_problem(text, line or 1, col, end, e.msg or str(e))]
    except (ValueError, MemoryError, RecursionError) as e:
        return [Problem(1, 0, None, str(e) or type(e).__name__)]
    except Exception:  # noqa: BLE001 - never break the editor
        _log.exception("checking failed")
    return []


def _problem(text: str, line: int, col: int, end: int | None, message: str, severity: str = "error") -> Problem:
    """A Problem at a place made one of the text: a line it has, a column on it (one past its end
    goes back to its last character, so that something is marked)."""
    lines = text.split("\n")
    line = max(1, min(line, len(lines)))
    while line > 1 and not lines[line - 1].strip() and col >= len(lines[line - 1]):  # (at the end: the last line)
        line -= 1
        col = len(lines[line - 1])
    length = len(lines[line - 1])
    col = max(0, col)
    if col >= length:
        col, end = max(0, length - 1), None
    if end is not None and end <= col:
        end = col + 1
    return Problem(line, col, None if end is None else min(end, max(length, col + 1)), message, severity)


# ---------------------------------------------------------------- TOML: where the cursor is
_KEY_PART = re.compile(r"[ \t]*(?:([A-Za-z0-9_-]+)|\"((?:[^\"\\\n]|\\.)*)\"|'([^'\n]*)')[ \t]*")


def _toml_key(text: str, i: int, end: int) -> tuple[tuple, int]:
    """A dotted key from text[i:]: (its parts, where it ends), as far as it is one."""
    parts = []
    while i < end:
        m = _KEY_PART.match(text, i, end)
        if not m:
            break
        parts.append(next(g for g in m.groups() if g is not None))
        i = m.end()
        if i < end and text[i] == ".":
            i += 1
            continue
        break
    return tuple(parts), i


@dataclasses.dataclass
class _TomlLine:
    """A line of a TOML buffer, as a tolerant scanner reads it: what it is ("blank", "comment",
    "header", "key", "more": in a value of a line above, `owner`), the table it is in (a header:
    its own), its key and where its value starts (after the "="; -1 if there is no "=")."""

    start: int
    end: int
    kind: str
    table: tuple = ()
    key: tuple = ()
    value: int = -1
    owner: int = -1


def _toml_lines(text: str) -> list[_TomlLine]:
    lines, table, open_value = [], (), None  # open_value: (owner, depth, open quote) of a value over lines
    start = 0
    while start <= len(text):
        end = text.find("\n", start)
        end = len(text) if end < 0 else end
        if open_value is not None:
            owner, depth, quote = open_value
            depth, quote = _toml_value_scan(text, start, end, depth, quote)
            lines.append(_TomlLine(start, end, "more", table, lines[owner].key, owner=owner))
            open_value = (owner, depth, quote) if depth > 0 or quote else None
        else:
            body = text[start:end].strip()
            if not body:
                lines.append(_TomlLine(start, end, "blank", table))
            elif body.startswith("#"):
                lines.append(_TomlLine(start, end, "comment", table))
            elif body.startswith("["):
                i = text.index("[", start)
                i += 2 if text.startswith("[[", i) else 1
                table, _ = _toml_key(text, i, end)
                lines.append(_TomlLine(start, end, "header", table))
            else:
                key, i = _toml_key(text, start, end)
                equals = i if i < end and text[i] == "=" else -1
                line = _TomlLine(start, end, "key", table, key, equals + 1 if equals >= 0 else -1)
                lines.append(line)
                if equals >= 0:
                    depth, quote = _toml_value_scan(text, equals + 1, end, 0, None)
                    if depth > 0 or quote:
                        open_value = (len(lines) - 1, depth, quote)
        start = end + 1
    return lines


def _toml_value_scan(text: str, i: int, end: int, depth: int, quote: str | None):
    """Read a value from i to end (within a line), `depth` brackets and the string of `quote`
    open at i: (the bracket depth, the quote of a string still open) at the end, or where a
    comment starts."""
    while i < end:
        if quote:
            i, quote = _toml_string_end(text, i, end, quote)
            continue
        ch = text[i]
        if ch == "#":
            return depth, None
        if ch in "\"'":
            quote = ch * 3 if text.startswith(ch * 3, i) else ch
            i += len(quote)
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth = max(0, depth - 1)
        i += 1
    if quote and len(quote) == 1:
        quote = None  # (a string of one quote ends with its line)
    return depth, quote


def _toml_string_end(text: str, i: int, end: int, quote: str) -> tuple[int, str | None]:
    """Read the text of a string of `quote` from i: (where it ends, after its quote, and None),
    else (where the reading stopped, `quote`) if it is still open at `end`.  A string of one
    quote ends at a line's end."""
    while i < end:
        if quote[0] == '"' and text[i] == "\\":
            i += 2
        elif text.startswith(quote, i):
            return i + len(quote), None
        elif text[i] == "\n" and len(quote) == 1:
            return i + 1, None
        else:
            i += 1
    return i, quote


@dataclasses.dataclass
class _Inline:
    """Where the cursor is in a value being typed: in a string (`quote`, and where its text starts),
    the brackets open ([char, the key of the inline table it is in (or None)]), and whether a
    key of an inline table goes there."""

    quote: str | None
    body: int
    stack: list
    at_key: bool


def _inline(text: str, i: int, pos: int) -> _Inline:
    """Read a value from i to pos (within a line, or a value over lines)."""
    from . import tomlfile

    quote, body, stack, at_key, key = None, 0, [], False, None
    while i < pos:
        if quote:
            i, quote = _toml_string_end(text, i, pos, quote)
            continue
        ch = text[i]
        if ch == "#":
            nl = text.find("\n", i, pos)
            if nl < 0:
                return _Inline("#", 0, stack, False)
            i = nl + 1
            continue
        if ch in "\"'":
            quote = ch * 3 if text.startswith(ch * 3, i) else ch
            i += len(quote)
            body = i
            continue
        if ch in "[{":
            stack.append([ch, key])
            at_key = ch == "{"
            key = None
        elif ch in "]}":
            if stack:
                stack.pop()
            at_key = False
        elif ch == "," and stack:
            at_key = stack[-1][0] == "{"
        elif ch == "=" and stack and stack[-1][0] == "{":
            at_key = False
        elif at_key and (ch.isalnum() or ch in "_-"):
            m = tomlfile._BARE.match(text, i, pos)
            key = m.group()
            if m.end() >= pos:
                break
            i = m.end()
            continue
        i += 1
    return _Inline(quote, body, stack, at_key)


# ---------------------------------------------------------------- TOML: the source
#: What each of insthub's own keys of a [devices.NAME] table does (config.py's docstring).
_KEY_DOCS = {
    "driver": "the class of the device: a Device subclass, or any other class, which insthub wraps",
    "path": "the folder of the driver's module (a relative one counts from this file's)",
    "args": "positional arguments of the constructor",
    "kwargs": "arguments of the constructor, by name (for one named like one of insthub's keys)",
    "include": "the methods of the class to offer as commands (wrapped drivers)",
    "exclude": "the methods of the class not to offer (wrapped drivers)",
    "attrs": "instance attributes to offer as properties (wrapped drivers)",
    "close": "the name of the method that closes the instrument (wrapped drivers)",
    "accessors": "get_X / set_X pairs become properties (wrapped drivers)",
    "lazy": "open the instrument on first use, not when the server starts",
    "reconnect_interval": "seconds between tries to open the instrument again",
    "link_errors": "exception classes that mean the connection broke",
    "extension": "the extension the device belongs to",
    "extension_version": "the version of the extension's code",
    "simulated": "it talks to a simulator, not an instrument",
    "meta": "units, limits and choices of its properties and parameters",
    "poll": "properties (or commands without arguments) to read every so many seconds",
    "dangerous": "commands and properties that can harm the instrument, the sample or a person (or true: all)",
    "description": "what this one is, in a few words",
}
_SERVER_DOCS = {"name": ("text in quotes", "how clients find the server (default: the file's name)"),
                "tcp": ('a port, or "0.0.0.0:8765"', "also listen on TCP (0.0.0.0: for other computers)"),
                "ipc": ("true or false", "listen on this computer's socket (default true)")}


def toml_source(ctx: TomlContext | None = None) -> Source:
    """The completions of a TOML editor (see the module's docstring and TomlContext)."""
    return _guarded(_Toml(ctx or TomlContext()).complete)


class _Toml:
    def __init__(self, ctx: TomlContext):
        self.ctx = ctx
        self._args: dict = {}

    def fixed(self) -> tuple | None:
        """The table of a buffer of one table's keys (ctx.table), as a key path."""
        table = self.ctx.table
        if table is None:
            return None
        first, dot, rest = table.partition(".")
        return (first, rest) if dot else (first,)

    def args(self, driver: str) -> list[tuple]:
        """The constructor's arguments of a driver: (name, default text or None, whether it is text or None)."""
        if self.fixed() is not None:
            found = self.ctx.args
        elif driver in self._args:
            found = self._args[driver]
        else:
            found = ()
            if driver and self.ctx.args_of is not None:
                try:
                    found = self.ctx.args_of(driver)
                except Exception:  # noqa: BLE001 - what reads a driver's source may fail in any way
                    _log.debug("constructor arguments of %s", driver, exc_info=True)
                    found = ()
                if found is None:  # (not known yet, as when a worker reads them: asked again next time)
                    return []
                found = tuple(found)
            if len(self._args) > 64:
                self._args.clear()
            self._args[driver] = found
        return [(a[0], a[1] if len(a) > 1 else None, a[2] if len(a) > 2 else None) for a in found
                if isinstance(a, (tuple, list)) and a and isinstance(a[0], str)]

    def complete(self, text: str, pos: int, explicit: bool):
        lines = _toml_lines(text)
        fixed = self.fixed()
        if fixed is not None:  # (the keys of one table: their lines are in it)
            lines = [dataclasses.replace(line, table=(*fixed, *line.table)) for line in lines]
        n = next(i for i, line in enumerate(lines) if line.start <= pos <= line.end)
        line = lines[n]
        table = line.table
        before = text[line.start:pos]
        if line.kind == "more":
            owner = lines[line.owner]
            return self.value(text, pos, owner.value, owner.key, table, lines, explicit)
        if line.kind == "comment":
            return None
        if line.kind == "header":
            if fixed is not None:
                return None
            m = re.fullmatch(r"\s*\[\[?\s*([^\]#\"']*)", before)
            return None if m is None else self.headers(text, pos, m.group(1), lines, n, explicit)
        if line.kind == "key" and line.value >= 0 and pos >= line.value:
            return self.value(text, pos, line.value, line.key, table, lines, explicit)
        m = re.fullmatch(r"\s*([A-Za-z0-9_.\-]*)", before)
        if m is None:
            return None
        typed = m.group(1)
        if not explicit and not typed:
            return None
        keys = _without_equals(self.keys(text, table, lines, n, typed), text, pos)
        return _offer(pos - len(typed), typed, keys, explicit)

    def device_name(self, table: tuple) -> str | None:
        return table[1] if len(table) >= 2 and table[0] == "devices" else None

    def describe(self, table: tuple) -> dict:
        name = self.device_name(table)
        return (self.ctx.devices.get(name) or {}) if name else {}

    def present(self, table: tuple, lines: list, skip: int, text: str = "") -> set[str]:
        """The keys a table has (as written: "kwargs.port" too, also for `kwargs = { port = 1 }`
        and a [...kwargs] table's port), but on line `skip`."""
        found = set()
        for i, line in enumerate(lines):
            if i == skip:
                continue
            if line.kind == "key" and line.table == table and line.key:
                found.update(".".join(line.key[:k]) for k in range(1, len(line.key) + 1))
                if line.key == ("kwargs",) and line.value >= 0 and text:
                    found.update(f"kwargs.{k}" for k in _inline_keys(text[line.value:line.end]))
            elif line.kind == "key" and line.table == (*table, "kwargs") and line.key:
                found.add(f"kwargs.{line.key[0]}")
            elif line.kind == "header" and line.table[:len(table)] == table and len(line.table) > len(table):
                found.add(line.table[len(table)])
        return found

    def driver(self, table: tuple, text: str, lines: list) -> str:
        if self.fixed() is not None:
            return self.ctx.driver
        for line in lines:
            if line.kind == "key" and line.table == table and line.key == ("driver",) and line.value >= 0:
                m = re.match(r"\s*(?:\"([^\"]*)\"|'([^']*)')", text[line.value:line.end])
                if m:
                    return m.group(1) if m.group(1) is not None else m.group(2)
        return ""

    def headers(self, text, pos, typed, lines, n, explicit):
        """After `[` on line `n`: the tables the file may have (not that line's own, half typed)."""
        from . import tomlfile

        tables = {line.table for i, line in enumerate(lines) if line.kind == "header" and i != n}
        if self.ctx.kind == "devices":
            items = [Item(t, "table", "", doc) for t, doc in (("devices", "devices on other computers: name = address"),
                                                             ("servers", "servers on other computers: name = address"))
                     if (t,) not in tables]
        else:
            items = [] if ("server",) in tables else [Item("server", "table", "", "the server's name and addresses")]
            items.append(Item("devices.", "table", "a device", "[devices.NAME]: a device of the server, by its name",
                              again=True))
            for table in sorted(t for t in tables if len(t) == 2 and t[0] == "devices"):  # (its keys in a table)
                items += [Item(f"devices.{tomlfile.key(table[1])}.{part}", "table", "", _KEY_DOCS.get(part, ""))
                          for part in ("kwargs", "meta", "poll") if (*table, part) not in tables]
        typed = typed.strip()
        return _offer(pos - len(typed), typed, items, explicit)

    def keys(self, text: str, table: tuple, lines: list, skip: int, typed: str) -> list[Item]:
        """The keys a table may have that it does not yet (line `skip` is the one typed)."""
        from . import config

        present = self.present(table, lines, skip, text)
        if self.ctx.kind == "devices":
            if table != ("devices",):
                return []
            return [_key_item(name) for name in self.ctx.devices if name not in present]
        if table in (("devices",), ("servers",)):  # (a server file's devices are [devices.NAME] tables)
            return []
        if table == ("server",):
            return [_key_item(k, what, doc) for k, (what, doc) in _SERVER_DOCS.items()
                    if k in config._SERVER_KEYS and k not in present]
        if len(table) == 2 and table[0] == "devices":
            return self.device_keys(text, table, lines, present, typed)
        if len(table) == 3 and table[0] == "devices":
            return self.sub_keys(text, table, lines, present, skip)
        return []

    def device_keys(self, text, table, lines, present, typed) -> list[Item]:
        """The keys of a [devices.NAME]: insthub's own, then its constructor's arguments."""
        from . import config, tomlfile

        skip = set(self.ctx.skip)
        items = [_key_item(k, rule.kind.what, _KEY_DOCS.get(k, "") + (" (for a class insthub wraps, not a Device "
                                                                        "subclass)" if rule.wrap else ""))
                 for k, rule in config._RESERVED.items() if k not in present and k not in skip]
        driver = self.driver(table, text, lines)
        cls = driver.rpartition(":")[2] or "the driver"
        for name, default, _ in self.args(driver):
            what = _default_text(default)
            doc = f"an argument of {cls}"
            under = f"kwargs.{tomlfile.key(name)}"
            if {name, f"kwargs.{name}"} & present:  # (given, either way)
                continue
            if name not in config._RESERVED and name not in skip:
                items.append(_key_item(name, what, doc))
            if (name in config._RESERVED or typed.startswith("kwargs.")) and under not in skip:
                items.append(_key_item(under, what, doc + " (under kwargs: one of insthub's keys is named so)"
                                       if name in config._RESERVED else doc, written=under))
        return items

    def sub_keys(self, text, table, lines, present, skip: int = -1) -> list[Item]:
        """The keys of [devices.NAME.kwargs], .meta, .poll (line `skip` is the one typed)."""
        part = table[2]
        if part == "kwargs":
            driver = self.driver(table[:2], text, lines)
            given = self.present(table[:2], lines, skip, text)  # (by the device's own table: given already)
            return [_key_item(name, _default_text(default)) for name, default, _ in self.args(driver)
                    if name not in present and not {name, f"kwargs.{name}"} & given]
        if part in ("meta", "poll"):
            return [_key_item(name, kind=kind, again=part == "meta")
                    for name, kind in self.names(table[:2]) if name not in present]
        return []

    def names(self, table: tuple) -> list[tuple[str, str]]:
        """(name, "command" or "property") of the device of a table, as its describe() says."""
        d = self.describe(table)
        return [*((n, "property") for n in d.get("properties") or {}), *((n, "command") for n in d.get("commands") or {})]

    def value(self, text, pos, start, key, table, lines, explicit):
        """After `key =`: what its value may be."""
        state = _inline(text, start, pos)
        if state.quote == "#":
            return None
        if key and table and len(table) == 3 and table[0] == "devices":  # [devices.NAME.meta] etc.
            key, table = (table[2], *key), table[:2]
        device_table = len(table) == 2 and table[0] == "devices" or self.fixed() is not None
        if state.quote is not None:  # in a string: a driver, a name in dangerous
            if len(state.quote) == 3:
                return None
            typed = text[state.body:pos]
            if device_table and key == ("driver",) and not state.stack:
                items = [Item(d, "value", "", doc) for d, doc in self.ctx.drivers]
            elif device_table and key == ("dangerous",) and state.stack and state.stack[-1][0] == "[":
                items = [Item(n, kind) for n, kind in self.names(table)]
            else:
                return None
            return _offer(state.body, typed, items, explicit)
        m = re.search(r"[\w.\-:]*$", text[start:pos])
        typed = m.group() if m else ""
        first = not state.stack and not text[start:pos - len(typed)].strip()  # (the value's start)
        items = []
        if self.ctx.kind == "devices":  # (devices.toml: name = address; a server file's [devices] is no such table)
            items = [Item('"tcp://"', "snippet", "an address", "tcp://host:port", back=1)] if first else []
        elif table == ("server",):
            if first and key == ("ipc",):
                items = _bools()
            elif first and key == ("name",):
                items = [_quotes()]
        elif device_table:
            items = self.device_value(text, key, table, state, first, lines)
        if state.at_key:  # (a key of an inline table: `poll = { me| = 1 }`)
            items = _without_equals(items, text, pos)
        if not items:
            return None
        return _offer(pos - len(typed), typed, items, explicit)

    def device_value(self, text, key, table, state, first, lines) -> list[Item]:
        """What the value of a key of a [devices.NAME] may be, at the value's start (`first`) or in
        its brackets (`state`)."""
        from . import config, tomlfile
        from .device import META_KEYS

        rule = config._RESERVED.get(key[0]) if len(key) == 1 else None
        if first:
            if key == ("driver",):
                return [Item(d, "value", "", doc, insert=tomlfile.value(d)) for d, doc in self.ctx.drivers]
            if rule is not None and rule.kind is config._BOOL:
                return _bools()
            if rule is not None and rule.kind is config._TEXT:
                return [_quotes()]
            if key == ("dangerous",):
                return [Item("true", "value", "every command and property"),
                        Item("[]", "snippet", "a list of names", back=1)]
            if rule is None:  # a constructor's argument: its default
                name = key[1] if len(key) == 2 and key[0] == "kwargs" else key[0] if len(key) == 1 else None
                driver = self.driver(table, text, lines)
                arg = next((a for a in self.args(driver) if a[0] == name), None) if name else None
                if arg is not None and arg[1] is not None:
                    default = _toml_default(arg[1], arg[2])
                    if default in ("true", "false"):
                        return _bools()
                    return [Item(default, "value", "its default")] if default else []
            return []
        top = state.stack[-1] if state.stack else None
        if key == ("dangerous",) and top and top[0] == "[" and len(state.stack) == 1:
            return [Item(tomlfile.value(n), kind) for n, kind in self.names(table)]
        if top and top[0] == "{" and state.at_key:
            depth = len(state.stack) + (len(key) - 1)
            if key[0] in ("poll", "meta") and depth == 1:
                return [_key_item(n, kind=kind, again=key[0] == "meta") for n, kind in self.names(table)]
            if key[0] == "meta" and depth == 2:
                return [_key_item(k, again=False) for k in META_KEYS]
            if key[0] == "kwargs" and depth == 1:
                driver = self.driver(table, text, lines)
                return [_key_item(name, _default_text(d), again=False) for name, d, _ in self.args(driver)]
        return []


def _bools() -> list[Item]:
    return [Item("true", "value"), Item("false", "value")]


def _key_item(name: str, detail: str = "", doc: str = "", kind: str = "key", again: bool = True,
              written: str | None = None) -> Item:
    """A key to offer: it goes in as "key = " (`written`: the key as it is written, by default
    `name`, in quotes if it must be), then (`again`) its values are offered."""
    from . import tomlfile

    return Item(name, kind, detail, doc, insert=f"{tomlfile.key(name) if written is None else written} = ",
                again=again)


def _default_text(default: str | None) -> str:
    """The detail of a constructor's argument: its default (None: it has none)."""
    return "required" if default is None else f"default {default}"


_HAS_EQUALS = re.compile(r"[\w.\-]*[ \t]*=")
_INLINE_KEY = re.compile(r"[{,]" + _KEY_PART.pattern + "=")


def _inline_keys(value: str) -> list[str]:
    """The keys of an inline table as written after a key's "=" (`{ port = 1, baud = 9600 }`)."""
    return [next(g for g in m.groups() if g is not None) for m in _INLINE_KEY.finditer(value)]


def _without_equals(items: list, text: str, pos: int) -> list:
    """Keys offered where the line has its "=" after the cursor already (a key being renamed, as
    `pionts = 100` to `points`): each goes in alone, not as "key = " (`points =  = 100`)."""
    if not _HAS_EQUALS.match(text, pos):
        return items
    return [dataclasses.replace(i, insert=i.insert.removesuffix(" = "), again=False)
            if i.insert is not None and i.insert.endswith(" = ") else i for i in items]


def _quotes() -> Item:
    return Item('""', "snippet", "text in quotes", back=1)  # (the cursor between them, to type the text)


def _toml_default(default: str, is_text: bool | None) -> str:
    """A constructor argument's default (as forms.constructor_args writes it) as a TOML value ("" if
    it cannot be one)."""
    import json

    from . import tomlfile

    if is_text:
        return tomlfile.value(default)
    try:
        value = json.loads(default)
    except ValueError:
        return "" if is_text is False else tomlfile.value(default)
    if value is None:
        return ""
    try:
        return tomlfile.value(value)
    except (ValueError, TypeError):
        return ""


# ---------------------------------------------------------------- TOML: problems
_AT = re.compile(r" \(at line (\d+), column (\d+)\)$")
_AT_END = " (at end of document)"


def toml_problems(text: str, kind: str = "server") -> list[Problem]:
    """What makes `text` not TOML: tomllib's error, at its line and column.  Then, as config says it
    without importing any driver: for a server file (`kind` "server"), [server] keys it does not
    know, device names that cannot be one, a device without a driver, insthub's keys with a value
    not of their kind; for the keys of one device ("keys": the "more keys" of the New server
    dialog), those; for devices.toml ("devices"), its names and addresses; for any other TOML
    file ("toml"), nothing more."""
    try:
        return _toml_problems(text, kind)
    except Exception:  # noqa: BLE001 - never break the editor
        _log.exception("checking failed")
        return []


def _toml_problems(text: str, kind: str) -> list[Problem]:
    import tomllib

    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return [_toml_error(text, e)]
    lines = _toml_lines(text)
    problems: list[Problem] = []

    def say(table: tuple, key: str | None, message: str, severity: str = "error") -> None:
        line, col = _place(text, lines, table, key)
        problems.append(Problem(line, col, None, message, severity))

    if kind == "keys":
        _device_problems(say, (), "", doc, keys=True)
    elif kind == "devices":
        _devices_file_problems(say, doc)
    elif kind != "toml":
        _server_problems(say, doc)
    return sorted(problems, key=lambda p: (p.line, p.col))


def _toml_error(text: str, e) -> Problem:
    """A Problem of a TOMLDecodeError: its position is in its message before Python 3.14
    ("(at line 3, column 8)"), in `lineno` and `colno` from 3.14 on."""
    message = str(e)
    line, col = getattr(e, "lineno", None), getattr(e, "colno", None)
    m = _AT.search(message)
    if m:
        message, line, col = message[:m.start()], line or int(m.group(1)), col or int(m.group(2))
    elif message.endswith(_AT_END):
        message = message[:-len(_AT_END)]
    message = getattr(e, "msg", None) or message
    if line is None or col is None:  # (at the end)
        lines = text.split("\n")
        line, col = len(lines), len(lines[-1]) + 1
    return _problem(text, line, col - 1, None, message)


def _place(text: str, lines: list, table: tuple, key: str | None) -> tuple[int, int]:
    """(line, column) of a key of a table (where it is written first), else of the table."""
    for path in ([(*table, key)] if key is not None else []) + [table]:
        for n, line in enumerate(lines):
            here = (*line.table, *line.key) if line.kind == "key" else line.table if line.kind == "header" else None
            if here is not None and here[:len(path)] == path and (path or line.kind == "key"):
                written = text[line.start:line.end]
                return n + 1, len(written) - len(written.lstrip())
    return 1, 0


def _server_problems(say, doc: dict) -> None:
    from . import config, registry
    from .errors import did_you_mean

    tables = {}
    for key in ("server", "devices"):
        table = doc.get(key, {})
        if not isinstance(table, dict):
            say((), key, f"{key}: should be a table, as [{key}{'.NAME' if key == 'devices' else ''}], "
                         f"not {config._shown(table)}")
            table = {}
        tables[key] = table
    for key in tables["server"]:
        if key not in config._SERVER_KEYS:
            say(("server",), key, f"[server] {key}: not one of {', '.join(config._SERVER_KEYS)}" +
                did_you_mean(key, config._SERVER_KEYS))
    for name, spec in tables["devices"].items():
        try:
            registry.check_name(name, "device name")
        except ValueError as e:
            say(("devices",), name, str(e))
        if not isinstance(spec, dict):
            say(("devices",), name, f'[devices] {name}: should be a table, as [devices.{name}] with its driver = '
                                    f'"module:Class", not {config._shown(spec)}')
            continue
        _device_problems(say, ("devices", name), name, spec)


def _device_problems(say, table: tuple, name: str, spec: dict, keys: bool = False) -> None:
    """What config says of a [devices.NAME] table without its driver (validate's first look, and
    what its own keys name: the words of `meta`); `keys`: only some keys of one (no name)."""
    from . import config

    def said(message: str) -> str:
        return message.removeprefix("[devices.] ") if keys else message

    wrong = config._wrong_kinds(name, spec)
    for key, message in wrong.items():
        say(table, key, said(message))
    if "driver" not in spec and not keys:
        say(table, None, f"[devices.{name}] needs a driver = 'module:Class'")
    for key, value in spec.items():
        for message in config._loaded_problems(f"[devices.{name}]", {key: value}, wrong, imports=False):
            say(table, key, said(message))


def _devices_file_problems(say, doc: dict) -> None:
    """devices.toml (registry.py): [devices] name = "address", [servers] name = "address"."""
    from . import registry

    for key, table in doc.items():
        if key not in ("devices", "servers"):
            say((), key, f"{key}: devices.toml has only [devices] and [servers], so insthub does not read it", "warning")
            continue
        if not isinstance(table, dict):
            say((), key, f"{key}: should be a table, as [{key}]")
            continue
        for name, address in table.items():
            if key == "devices":
                try:
                    registry.check_name(name, "device name")
                except ValueError as e:
                    say((key,), name, str(e))
            if not isinstance(address, str):
                say((key,), name, f'{name}: should be an address in quotes, as "tcp://192.168.1.20:8701"')
            elif "://" not in address:
                say((key,), name, f"{name}: address {address!r} should look like tcp://host:port")


# ---------------------------------------------------------------- a command's arguments
def command_source(command: dict) -> Source:
    """The completions of a command's arguments as the Commands tab reads them (cli.split_arguments
    and cli.parse_params: "VPP channel=2", each value JSON if it can be read so): the parameters
    not given yet, as `name=`, then the values of one (its choices, true or false), written as
    they are typed there.  `command`: describe()["commands"][its name]."""
    params, meta = _command_params(command if isinstance(command, dict) else {})
    return _guarded(partial(_command, params, meta))


def _command(params: tuple, meta: dict, text: str, pos: int, explicit: bool):
    from . import cli

    words, start, depth, quote, escaped = [], None, 0, None, False  # (as cli.split_arguments reads it)
    for i in range(pos):
        ch = text[i]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote, start = ch, i if start is None else start
        elif ch.isspace() and depth == 0:
            if start is not None:
                words.append(text[start:i])
            start = None
        else:
            start = i if start is None else start
            depth = max(0, depth + (ch in "[{(") - (ch in "]})"))
    if quote or depth:
        return None  # (in a string, or a list)
    current = "" if start is None else text[start:pos]
    begin = pos if start is None else start
    rest = text[pos:]
    if rest[:1] and not rest[:1].isspace():  # (the end of the word typed)
        rest = rest[len(rest.split(None, 1)[0]):]
    try:
        later = cli.split_arguments(rest)
    except ValueError:
        later = []

    def named(word: str) -> str | None:
        key, eq, _ = word.partition("=")
        return key if eq and key.isidentifier() else None

    key, eq, typed = current.partition("=")
    if eq and key.isidentifier():  # name=|: its values
        param = next((p for p in params if p.name == key), None)
        items = [Item(_cli_text(v), "value") for v in ([] if param is None else _values(param, meta.get(key)))]
        return _offer(begin + len(key) + 1, typed, items, explicit) if items else None
    if not explicit and not (current[:1].isalpha() or current[:1] == "_"):
        return None
    given = {named(w) for w in [*words, *later]} - {None}
    positional = sum(1 for w in words if named(w) is None)
    return _offer(begin, current, _param_items(params, meta, positional, given, _cli_text), explicit)


def _cli_text(value) -> str:
    """A value as it is typed in the Commands tab, so that cli.parse_params reads it back as it:
    text as it is where it would not be read as JSON or split, else in double quotes."""
    import json

    if isinstance(value, str):
        if value and not any(ch.isspace() or ch in "\"'[]{}()=\\" for ch in value):
            try:
                json.loads(value)
            except ValueError:
                return value
        return json.dumps(value, ensure_ascii=False)
    try:
        return json.dumps(value)
    except (TypeError, ValueError):
        return repr(value)
