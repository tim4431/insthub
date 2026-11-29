"""What a TOML editor offers as you type (complete.toml_source), and the problems it marks
(complete.toml_problems): in a server file, devices.toml and the "more keys" of one device.  A
tolerant scanner reads the buffer a line at a time, also while it is half typed.  The items and
their ranking are complete.py's."""
from __future__ import annotations

import dataclasses
import re

from .complete import Item, Problem, TomlContext, _log, _offer, _problem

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
            return None if m is None else self.headers(pos, m.group(1), lines, n, explicit)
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

    def present(self, table: tuple, lines: list, skip: int, text: str) -> set[str]:
        """The keys a table has (as written: "kwargs.port" too, also for `kwargs = { port = 1 }`
        and a [...kwargs] table's port), but on line `skip`."""
        found = set()
        for i, line in enumerate(lines):
            if i == skip:
                continue
            if line.kind == "key" and line.table == table and line.key:
                found.update(".".join(line.key[:k]) for k in range(1, len(line.key) + 1))
                if line.key == ("kwargs",) and line.value >= 0:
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

    def headers(self, pos, typed, lines, n, explicit):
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

    def sub_keys(self, text, table, lines, present, skip: int) -> list[Item]:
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
