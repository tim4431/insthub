"""What the window's code editors (editor.py) offer as you type, and the problems they mark, from
what insthub knows itself: the describe() of the devices, insthub's API, the keys of a server
file.  Plain functions, without Qt; nothing is run, and no module is imported that the window
does not have already.  This module holds what the languages share (Item, Problem, the ranking,
a call's parameters) and a command's arguments; complete_python.py reads Python and
complete_toml.py TOML, each imported when its first source or checker is made.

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
import logging
import re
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


# ---------------------------------------------------------------- the sources and checkers
def python_source(ctx: PyContext | None = None) -> Source:
    """The completions of a recipe's editor (see the module's docstring; complete_python.py)."""
    from .complete_python import _Python

    return _guarded(_Python(ctx or PyContext()).complete)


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


def toml_source(ctx: TomlContext | None = None) -> Source:
    """The completions of a TOML editor (see the module's docstring, TomlContext and complete_toml.py)."""
    from .complete_toml import _Toml

    return _guarded(_Toml(ctx or TomlContext()).complete)


def toml_problems(text: str, kind: str = "server") -> list[Problem]:
    """What makes `text` not TOML: tomllib's error, at its line and column.  Then, as config says it
    without importing any driver: for a server file (`kind` "server"), [server] keys it does not
    know, device names that cannot be one, a device without a driver, insthub's keys with a value
    not of their kind; for the keys of one device ("keys": the "more keys" of the New server
    dialog), those; for devices.toml ("devices"), its names and addresses; for any other TOML
    file ("toml"), nothing more."""
    from .complete_toml import _toml_problems

    try:
        return _toml_problems(text, kind)
    except Exception:  # noqa: BLE001 - never break the editor
        _log.exception("checking failed")
        return []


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
