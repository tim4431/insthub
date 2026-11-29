"""What a recipe's editor offers as you type (complete.python_source): the devices and what each
has, insthub's API, what a loaded module holds, the names of the buffer.  The buffer is read, never
run, also while it is half typed.  The items, their ranking and a call's parameters are
complete.py's."""
from __future__ import annotations

import dataclasses
import keyword
import re
import sys
from functools import lru_cache

from .complete import (
    Item,
    PyContext,
    _by_position,
    _command_params,
    _first_line,
    _offer,
    _Param,
    _param_items,
    _parsed_signature,
    _split_arguments,
    _values,
)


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


def _member_item(name: str, kind: str, info: dict) -> Item:
    """An item for a name of a describe() (`kind`: "command", "property" or "value", as a stream's):
    a command's signature or a property's unit, limits and "read-only", its doc, the dangerous mark."""
    detail = info.get("signature", "") if kind == "command" else _property_detail(info) if kind == "property" else ""
    return Item(name, kind, detail, _first_line(info.get("doc")), danger=bool(info.get("dangerous")))


def _members(described: dict) -> list[Item]:
    """What `dev.` offers for a device (its describe(), {} if not known): its commands and
    properties, then what the proxy has (bus, and Bus's shortcuts the device does not shadow)."""
    from .client import Bus

    commands, props = described.get("commands") or {}, described.get("properties") or {}
    items = [_member_item(name, "command", c) for name, c in commands.items()]
    items += [_member_item(name, "property", p) for name, p in props.items()]
    items.append(Item("bus", "module", "Bus", "everything of the device that is not its own: streams, status, ..."))
    bus = {item.text: item for item in _bus()}
    items += [bus[name] for name in sorted(Bus.SHORTCUTS) if name not in commands and name not in props and name in bus]
    return items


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


# ---------------------------------------------------------------- Python: where the cursor is
_PY_MARK = re.compile(r"#|'''|\"\"\"|['\"]|[()\[\]{},]")
_PY_END = {q: re.compile(r"\\.|" + re.escape(q) + ("" if len(q) == 3 else r"|\n"), re.DOTALL) for q in ("'", '"', "'''", '"""')}
_STRING_PREFIX = frozenset("rRbBuUfFtT")
_TOP_STATEMENT = re.compile(r"\n(?:def|class|async|@)\b")
_REACH = 2000  #: characters read at most, before or after the cursor, for the rest of a call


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
    done backwards), within _REACH characters."""
    depth, i, low = 0, close, max(floor, close - _REACH)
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
    depth, i, end = 0, pos, min(len(text), pos + _REACH)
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
        return [*lines[:first - 1], _lead(text) + "pass", *[""] * (line - first),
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
            for head in ([*above, _lead(text) + "pass"], [*above, ""]):
                if _parsed("\n".join(head))[0] is not None:
                    out[begin:begin + at] = head
                    break
    return out


def _lead(text: str) -> str:
    """The indent a line starts with."""
    return text[:len(text) - len(text.lstrip())]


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


def _loaded(dotted: str):
    """What "a.b.c" names (`from a.b import c`), as Python takes it, if a.b is loaded: its attribute
    c, read with vars() (never getattr); else None."""
    module, _, name = dotted.rpartition(".")
    return vars(sys.modules[module]).get(name) if module in sys.modules else None


def _imported(module: str, name: str) -> Item | None:
    """What `from module import name` names, if that module is loaded: its attribute (as Python
    takes it: insthub.device is the function, not the module of that name), else a submodule."""
    loaded = sys.modules.get(module)
    if loaded is None:
        return None
    value = vars(loaded).get(name, sys.modules.get(f"{module}.{name}"))
    return None if value is None else _object_item(name, value)


# ---------------------------------------------------------------- Python: the source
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
        lead = _lead(typed)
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
            found = _loaded(name)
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
            return self.attribute(text, ws, word, floor, buffer, line, explicit)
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
        bound = {} if buffer.view is None else buffer.view.bindings(line)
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

    def attribute(self, text, ws, word, floor, buffer, line, explicit):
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
                value = _loaded(imported)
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
            items = [_member_item(n, kind, info) for n, info in described.items() if isinstance(info, dict)]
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
