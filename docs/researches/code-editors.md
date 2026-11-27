# Code and TOML editors

insthub's window shows Python and TOML in several places. These include a
recipe's code, the example on the empty Recipes page, and the server
dialog's "more keys" box and file preview. When this was studied they were
plain Qt text boxes, and recipe files and server files were edited in an
outside text editor. The owner asked for all code and TOML editing in insthub to be
"properly rendered and easily editable with syntax highlighting and tab
autocompletion, like vscode". He also asked which tool is best for that.

This note compares the tools. Unlike the other notes in this folder, it
studies libraries, not lab-control projects. It is for people and AI agents
who change insthub's window. The decision is not here: it is in [the
design](../design.md#code-and-toml-editors), which also says what was
built. This page gives the evidence.

## How it was studied

- **Four studies.** One agent studied each option and built a prototype:
  - (A) QScintilla;
  - (B) an editor of insthub's own, built on `QPlainTextEdit` with Pygments;
  - (C) a web editor (Monaco or CodeMirror 6) in Qt WebEngine;
  - (D) the engines that decide what the completion list offers and which
    errors get underlined. D is a layer under any of A, B and C.
- **A check of each.** A second agent, *the check*, opened the sources again,
  re-ran the experiments, ran its own, and argued against each
  recommendation. Where the two disagree, this note follows the check. The
  writer of this note checked two more points, marked *synthesis* below.
- **When and where.** November 2026. Experiments ran in throwaway virtual
  environments on one Linux desktop (Ubuntu 26.04.1, AMD Ryzen 9 9950X3D2,
  Python 3.12.15, some also on 3.14.4 and 3.15.0). They used Qt's
  `offscreen` platform, as insthub's tests do, with PyQt6 6.12.1 and
  PySide6 6.12.0. insthub's code was read and never changed. Nothing was
  installed into its environment or added to the repository. The scripts
  and screenshots stayed in a temporary folder and are not kept.
- **Timings.** All come from that fast desktop. Lab PCs may be two to three
  times slower; that is a guess, not a measurement. Nothing was tried on
  Windows, on a real Wayland or X11 session, or with PyQt5 or PySide2.
- **Evidence.** Each fact links to the page the study or the check opened.
  A fact with no link comes from the experiments.

| Word | Meaning |
|---|---|
| **Lexer** | Code that cuts text into tokens (keyword, string, number, comment) so that they can be coloured. |
| **Highlighter** | Qt's `QSyntaxHighlighter`. It colours a document one line (a *block*) at a time and keeps an integer *block state*, so a string that spans lines stays a string. It never changes the text. |
| **Popup, completer** | The list of suggestions under the cursor. Qt's `QCompleter` can show one. VS Code calls it IntelliSense. |
| **Gutter** | The strip at the left that shows line numbers. |
| **Extra selection** | Qt's way to tint a range or a whole line (the current line, a diff mark, a matched bracket) without changing the text. |
| **Domain engine** | Completion only insthub can give: device names, a device's commands and properties, server-file keys. |
| **jedi** | A Python library that completes Python by reading code, without running it. |
| **Language server (LSP)** | A separate program that an editor asks for completions and errors, over the Language Server Protocol. VS Code works this way. |
| **Scintilla, Lexilla, QScintilla** | Scintilla is a C++ editing component, and Lexilla holds its lexers. QScintilla is Riverbank's Qt port, with Python bindings for PyQt only. |
| **Qt WebEngine** | Chromium inside Qt. Monaco (VS Code's editor), CodeMirror 6 and Ace are editors that run in it. |
| **sip ABI** | The binary interface between PyQt and the modules built on it. A module built for one ABI does not load with another. |
| **Dirty** | Said of a buffer with edits that are not saved yet. |

## What insthub had

At commit `8e93761`, before the editors were built:

| Where | Language | Then | What the request needs |
|---|---|---|---|
| `pages._code_box`, used for a recipe's code (`_Recipes.code`, on a device page and on the Recipes page) | Python | Read-only `QPlainTextEdit`, re-read when the file's mtime changes. It shows only the function's lines (`Recipe.source()`). | Colours, the file's real line numbers, editing with Save, completion |
| "Open file" on a recipe, its tile and its file heading | Python | Hands the file to the desktop's editor | An editor in the window, with the outside one kept as a second choice |
| The example on the empty Recipes page | Python | Read-only box | Colours |
| `forms.ServerDialog.extra`, the "more keys" box | TOML | Editable `QPlainTextEdit`, 70 px high. Tab inserts a tab character. | Colours, key and value completion, error marks |
| `forms.ServerDialog.preview` | TOML | Read-only. Changed lines are tinted with extra selections. | Colours and line numbers, with the diff marks kept |
| "Open its config file" in the server menu; devices.toml under Settings | TOML | Outside editor | An editor in the window, with checks and Save |
| `controls.Commands.args` | command line | `QLineEdit`. Enter runs the command. | Completion of `name=` and of choices |
| Output, log and result boxes | text, JSON, tracebacks | Read-only, plain | At most, colours that never change the text |

Two facts shape every option:

- `insthub/qt.py` uses whichever of PyQt6, PySide6, PyQt5 or PySide2 is
  importable, so code in the window must work with any of them.
- [Rule 3](../design.md#the-three-rules) keeps heavy things in extras,
  imported only where they are used. `tests/test_footprint.py` checks that
  `import insthub` loads no Qt and no third-party module beyond numpy and
  msgpack.

## The options

| Option | What it is | Prototype |
|---|---|---|
| A. QScintilla | `QsciScintilla`, a C++ widget, from the PyQt6-QScintilla package | 243 lines: a Python lexer fix, a TOML lexer, theming, a jedi source |
| B. insthub's own editor | A `QPlainTextEdit` subclass with a highlighter fed by Pygments, a painted gutter and a `QCompleter` popup | 460 lines of code |
| C. A web editor | Monaco or CodeMirror 6 in a `QWebEngineView`, joined to Python by `QWebChannel`. The check added Ace. | Test pages for each |
| D. Completion engines | insthub's own sources, jedi, language servers, linters, TOML tools | A domain engine with no dependency, and a Qt popup pipeline |

### The three widgets

The last row is the check's score out of 10, with the study's first score
in brackets.

| | A. QScintilla | B. insthub's own editor | C. Web editor in Qt WebEngine |
|---|---|---|---|
| **Feels like VS Code** | Line numbers, folding, brace matching, call tips and a popup are built in. About a dozen default keys mean something else than in VS Code: Ctrl+D duplicates, Ctrl+/ moves by word part, Ctrl+L cuts a line, Ctrl+Shift+L deletes one. Brackets do not close by themselves. On Linux, Ctrl+click makes a column selection and adds no caret. | Line numbers, the current line, bracket matching, auto-indent, closing brackets and quotes, Ctrl+/, a find bar and a popup, all in the prototype. No multiple cursors and no folding. | Monaco *is* VS Code's editor: its keys, multiple cursors, command palette, minimap and diff view. CodeMirror 6 and Ace come close, without the palette or minimap. |
| **Python colours** | Scintilla 3.10.1's lexer (2019). Its keyword list is Python 2's. Adding `match`, `case` and `type` marks `type(x)` and `re.match` as keywords. Python 3.12 f-strings with nested quotes are mis-read. `rb''` and 3.14 t-strings get no colour. | Pygments' `PythonLexer`, run line by line with its state carried between lines. `match`/`case`, `async` and f-strings come out right. Docstrings need one mapping fix. | Monaco's own grammar; CodeMirror's Lezer parser. Both rendered correctly. |
| **TOML colours** | None in QScintilla. Lexilla has had one [since 5.4.0](https://www.scintilla.org/LexillaHistory.html) (August 2024), but QScintilla does not include it. The 36-line custom lexer mis-coloured ordinary keys. | Pygments' `TOMLLexer`. Run line by line, it needs a one-line fix for arrays that span lines. | Monaco has none, so insthub would keep its own grammar. CodeMirror's [legacy TOML mode](https://raw.githubusercontent.com/codemirror/legacy-modes/main/mode/toml.js) skips inline tables and most number and date forms. Ace has a TOML mode. |
| **Completion popup** | Built in. Tab and Enter accept ([source](https://www.riverbankcomputing.com/static/Downloads/QScintilla/2.14.1/QScintilla_src-2.14.1.tar.gz), `ScintillaBase.cpp`). Static word lists are prepared in a thread; a Python source is called in the GUI thread. | `QCompleter` with insthub's own ranking. Tab or Enter accepts, Esc closes. About 0.3 ms per key. | Built-in suggestion widgets, fed from Python over `QWebChannel` in 4 to 5 ms. Text comes back asynchronously. |
| **Qt bindings** | PyQt6 and PyQt5 only. There is [no PySide binding](https://www.riverbankcomputing.com/software/qscintilla/intro) (PySide6-QScintilla does not exist on PyPI). | Any binding `insthub.qt` supports. Tested on PyQt6 and PySide6. | [PyQt6-WebEngine](https://pypi.org/pypi/PyQt6-WebEngine/6.140.1/json) needs PyQt6 6.12 or newer. [PySide6-WebEngine](https://pypi.org/pypi/PySide6-WebEngine/6.12.0.140/json) is a separate wheel. PyQt5's WebEngine has had no Windows wheel [since 2021](https://pypi.org/pypi/PyQtWebEngine-Qt5/json). |
| **Weight** | A 2 to 4 MB wheel, about 11 MB installed, under 1.2 ms to import | One pure-Python wheel of 1.25 MB, 9.4 MB installed. About 17 ms when the first editor opens. | 117 MB (Linux) to 133 MB (Windows) of download, 277 MB installed, about 350 MB of memory and 4 extra Chromium processes for the first view. CodeMirror and Monaco also need an npm build step. |
| **Offline** | Yes | Yes | Yes, once the editor bundle ships inside the wheel. Only `file://` and `qrc://` requests were seen. |
| **Theming** | All through the API: about 41 lines, plus about 15 per lexer. Stylesheets do not reach the text area. | Formats built from insthub's theme tokens. A theme switch takes 4 ms for 150 lines. | A theme passed as JSON |
| **Tests offscreen** | 23 tests in 0.12 s. Tests must wait for the threaded word list. | 36 of 36 checks on both bindings, though the check found four bugs outside them | 3 tests in 1.9 s. Needs a set-up order rule, waits for every answer, and Chromium processes. |
| **License** | GPLv3 or commercial, the same as PyQt6 | Pygments is BSD-2-Clause | Monaco and CodeMirror are MIT, Ace is BSD-3-Clause. PyQt6-WebEngine is GPLv3 or commercial. Qt WebEngine is LGPLv3 with [Chromium inside](https://doc.qt.io/qt-6/qtwebengine-licensing.html). |
| **Maintenance** | [Last release](https://pypi.org/pypi/PyQt6-QScintilla/json) 2.14.1 in June 2023. One maintainer. Its core dates from 2019. | Pygments is active (2.21.0 in August 2026). The widget would be insthub's own code. | Qt WebEngine now has [its own release every three months](https://www.qt.io/blog/new-release-cadence-for-qt-webengine-and-qt-pdf). Monaco reorganised its files in 0.56. |
| **Score** | 6.0 (6.5) | 6.5 (8) | 4.5 (5) |

### The engines behind completion and checks

"Sees devices" means: after `synth = insthub.device("synth")`, does `synth.`
offer the synthesizer's commands?

| Engine | Sees devices | First, then warm completion | Memory | Size | License | Note |
|---|---|---|---|---|---|---|
| insthub domain engine (prototype) | yes, from `describe()` | 0.005 to 0.7 ms | nothing extra | none | | Also gives TOML keys, in under 0.03 ms |
| [jedi](https://pypi.org/pypi/jedi/json) 0.20.1 | no: 24 dunder names | 250 to 370 ms, then 2 to 16 ms | about 54 MB | 4.9 MB wheel, 29 MB installed | MIT | [One main maintainer](https://github.com/davidhalter/jedi), whose README now points to his successor, Zuban |
| [jedi-language-server](https://github.com/pappasam/jedi-language-server) 0.47.0 | no | 1,111 ms, then 12 ms | 253 MB, 2 processes | jedi plus 1.5 MB | MIT | In maintenance mode |
| [python-lsp-server](https://pypi.org/pypi/python-lsp-server/json) 1.15.0 | no | 1,216 ms, then 6 ms | 181 MB, 2 processes | jedi plus about 8 MB | MIT | Requires black |
| [basedpyright](https://pypi.org/pypi/basedpyright/json) 1.40.2 | no: nothing | 937 ms, then 174 to 409 ms | 718 MB | 73 MB plus 200 MB of node | | 94 warnings and errors on a valid recipe |
| [ty](https://github.com/astral-sh/ty) 0.0.112 | no | 135 ms, then 15 ms | 126 MB | 18 MB wheel | MIT | Beta. 35 false "Module is not callable" errors |
| pyrefly 1.5.0 | no | 190 ms, then 50 to 60 ms | 160 MB | 17.4 MB wheel | MIT | Stable. Types `insthub.device` correctly |
| [Zuban](https://github.com/zubanls/zuban) 0.11.0 | not tried | | | 32 MB wheel | AGPL-3.0 | |
| [ruff](https://docs.astral.sh/ruff/editors/features/) 0.17.6 | no completion | a check in under 10 ms | 14 to 19 MB | 10.6 MB wheel | MIT | Errors only |
| pyflakes 4.1.0 | no completion | a check in 3.2 ms (307 lines) | | 340 KB | MIT | Errors only |
| `ast`, `tomllib` (standard library) | | 10 ms and 4.3 ms per 2,000 lines | | | | [Before 3.14](https://docs.python.org/3/library/tomllib.html), `tomllib` gives the error position only inside its message |
| [taplo](https://pypi.org/pypi/taplo/json) 0.9.3 | | | | 4 to 4.5 MB | MIT | The PyPI build has no language server |
| [tombi](https://pypi.org/pypi/tombi/json) 1.11.3 | | | about 16 MB | 9.7 MB wheel | MIT | A language server, and a lint against a schema that works offline |

## Measured numbers

Unless a line says otherwise: PyQt6 6.12.1, offscreen, Python 3.12.15, a
2,000-line Python file taken from `insthub/pages.py`.

### Colouring and typing

| What | A. QScintilla | B. Own editor (Pygments) | Others |
|---|---|---|---|
| Colour a Python file | 1.6 ms for 3,200 lines | 88 to 90 ms to load and colour | tree-sitter parse: 7.0 ms. superqt: 102 ms. Pyzo's editor: 50 ms. |
| One keystroke at line 1,000 | | 3.0 to 3.5 ms in all. Colouring is 0.1 ms; the gutter and marks 1.45 ms; scanning the document's words 1.4 ms. | A naive tree-sitter highlighter: 20 ms. Pyzo's editor: 2.4 ms. |
| Type `"""` at line 1, so the rest turns into a string | | 13 to 14 ms; undoing it, 94 to 96 ms | |
| TOML, 2,000 lines | 4.0 ms for 1,600 lines (custom lexer); 3.3 ms per keystroke | 15 to 17 ms to load; 1.4 ms per key | |
| A 150-line recipe | | 32.8 ms for the first editor (including compiling the lexer's patterns), then 7.4 to 7.6 ms | |
| Theme switch, 150 lines | | 4.1 to 4.4 ms | |
| 10,000 lines | | 382 ms (check) | |

The standard library's `tokenize` reads the 2,000 lines in 6.8 ms. It raises
`TokenError` on an unclosed `"""`, which happens all the time while typing,
so it cannot drive colours alone.

### Weight

| What | Download | Installed | Import | Memory |
|---|---|---|---|---|
| Pygments 2.21.0 | 1.25 MB | 9.4 MB | about 7 ms, plus 9.5 ms for the first `PythonLexer()` | |
| PyQt6-QScintilla 2.14.1 | 2.8 MB (Linux x86_64) | about 11 MB (a 6.0 MB library plus 5.0 MB of word lists) | 0.8 to 1.1 ms | |
| [PyQt6-WebEngine-Qt6](https://pypi.org/pypi/PyQt6-WebEngine-Qt6/6.140.0/json) 6.140.0 | 116.7 MB (Linux), 132.7 MB (Windows) | 277 MB | 8 to 9 ms | First CodeMirror view: 351 MB PSS, 190 MB private, 5 processes. First Monaco view: 405 and 243 MB. Three views: 401 MB (CodeMirror), 571 MB (Monaco). |
| CodeMirror 6 bundle | 478 KB, 159 KB compressed | | | ready 255 to 287 ms after the program starts |
| Monaco 0.58.0 | 4.1 MB of script for the editor, its features and Python (ESM), or 18 MB for the deprecated build that needs no bundler | | | ready 366 to 407 ms after the program starts |
| jedi 0.20.1 and parso | 5.0 MB | 29 MB, mostly bundled type stubs | 23 to 31 ms | about 54 MB after use, plus about 30 MB for a child process |

### Completion and the window

- **jedi on a device.** After `insthub.device("synth").` or `synth.`, jedi
  returns 24 dunder names, and `synth.bus.` returns nothing. Every general
  engine in the table above fails the same way, because a device's commands
  exist only at run time.
- **jedi's speed.** With an empty cache, `np.` took 325 to 369 ms the first
  time and 7.8 ms after that. A warm disk cache (13 to 14 MB) brings the
  first call down to 89 to 128 ms. `np.linspace(` returned 171 signatures,
  which a call tip must thin out.
- **The window while jedi works.** jedi ran on a worker thread while a 2 ms
  timer ticked in the GUI thread. In a burst of requests the worst gap was
  30 to 55 ms. The check traced this to garbage collection, not to Python's
  global lock. With `gc.freeze()` after a warm-up the worst gap fell to 6.3
  to 10.5 ms, and at typing pace it was 6.0 to 6.6 ms.
- **Errors.** `ast.parse` takes 0.86 ms on a 307-line recipe and gives the
  line and column. ty and basedpyright report "Module is not callable" on
  every `insthub.device(...)` call of a valid recipe (35 in ty).

### Tests

- A: 23 pytest tests, offscreen, in 0.11 to 0.12 s, three runs out of three.
  They passed only after waiting for the word list's thread, and each popup
  printed two warnings.
- B: 36 of 36 checks on PyQt6 and on PySide6, which the check reproduced.
  The four bugs the check found were all outside those 36.
- C: 3 tests in 1.85 to 1.9 s, five runs out of five. Each test with a view
  costs 0.6 to 0.75 s. They need `AA_ShareOpenGLContexts` set before the
  `QApplication`, a non-empty `argv` (an empty one aborts the process), and
  waits for every answer.
- D: the popup pipeline (typing, debounce, worker, popup, Tab, Esc) passed
  offscreen with QtTest.

## What insthub takes

These are the lessons that survived the checks, in the check's form. What
was decided is in [the design](../design.md#code-and-toml-editors).

| Lesson | Verdict |
|---|---|
| An editor of insthub's own on `QPlainTextEdit`, coloured by Pygments | narrowed, adopt |
| Completion from what the window already knows | narrowed, adopt |
| Error marks from the standard library and from insthub's own checks | kept, adopt |
| jedi as an optional second source, in a child process | narrowed, later |
| Colours first, editing after | found by the check, adopt |
| Editors take Esc and Ctrl+F from the window | found by the check, adopt |
| Borrow from Pyzo's editor; never copy GPL or LGPL code | found by the check, consider |
| Help outside editors too: a schema, stubs and two small core fixes | found by the checks, later |

### An editor of insthub's own

Option B fits rule 3 and the Qt shim. Pygments is one pure-Python wheel that
only the editor module would import, so `import insthub` stays as it is. The
same prototype file ran on PyQt6 and on PySide6. Every other option needs a
plain-Qt fallback anyway: QScintilla for PySide and for the coming sip ABI
change, a web editor for every install without WebEngine. Once that fallback
exists, B is that fallback, built properly once.

The check found that the prototype is less finished than the study said:

- Valid TOML arrays that span lines got red error underlines. A one-line
  change in the copied Pygments loop (`while pos < len(text)` in place of
  `while True`) fixes it, with no regression across the repository's 65
  `.py` and `.toml` files.
- Its key handlers edited documents that were set read-only.
- It always indented with four spaces, so a tab-indented recipe ended in a
  `TabError`.
- Gutter and current-line colours were hard-coded. In the dark theme the
  current line's number could not be seen.
- One-line and multi-line docstrings got different colours.
- `QPlainTextEdit` turns CRLF into LF, so saving a file written on Windows
  would change its line endings unless they are noted when it is read.
- Without Pygments (an older `insthub[gui]` install, or PyQt from conda) the
  editor must still open, as plain text.

The study's estimate of 750 to 900 lines plus 250 to 300 lines of tests is a
floor. Pyzo's comparable editor is 6,422 lines and still has no folding.

To keep a line's state, the copied loop reads Pygments' private `_tokens`.
[qtconsole's highlighter](https://raw.githubusercontent.com/jupyter/qtconsole/main/qtconsole/pygments_highlighter.py)
has relied on the same internals for years, but it keeps the state only in
the block's user data, so Qt never learns that a block's state changed. The
prototype's integer block state is the correct choice. Qt documents that
state in [`QSyntaxHighlighter`](https://doc.qt.io/qt-6/qsyntaxhighlighter.html).
The gutter follows Qt's [Code Editor
example](https://doc.qt.io/qtforpython-5/overviews/qtwidgets-widgets-codeeditor-example.html).

### Completion from what the window already knows

No general engine completes `synth.` with the device's commands (measured
above). What makes a recipe feel like VS Code is something only insthub
knows:

- device names inside `insthub.device("...")`;
- each device's commands and properties, with signature, unit, range and
  doc;
- the Bus methods after `.bus.`;
- insthub's own API.

For a server file, it is the keys of `[server]` (`config._SERVER_KEYS`), the
reserved keys of `[devices.NAME]` (`config._RESERVED`, each with a readable
type), a driver's constructor arguments (`forms.constructor_args`, read
without importing the driver) and the drivers the window has found.

The prototype engine answered every case tried in under 1 ms. The check
narrowed it in two ways:

- It found a device's variable with a regular expression that saw only
  `insthub.device(`. The repository has 134 `insthub.device(` calls and 81
  bare `device("` calls. `recipes.py` already follows these names, including
  aliases, with an AST walk (`_Module.device_name` and `_device_of`). The
  editor should reuse it rather than keep a second, drifting copy.
- Its ranking accepted any letters in order, so `ma` offered `format`.
  [VS Code](https://raw.githubusercontent.com/microsoft/vscode/main/src/vs/base/common/filters.ts)
  rejects a candidate unless the first letter matches at the start of a
  word.

*Synthesis:* the check said a recipe editor would need a new cache of every
device's `describe()`. It does not. The window's probe sends each server the
`devices` request (`inventory.py`, `Backend.probe`). The server answers
with `describe()` of each of its devices (`server.py`, the `devices` branch),
and the window keeps that in `Server.probe["devices"]`, refreshed at each
scan. Devices of a stopped server give only their names.

[VS Code's defaults](https://code.visualstudio.com/docs/editing/intellisense)
are worth copying:

- suggestions as you type, but not in comments or strings;
- suggestions on trigger characters such as `.`;
- the first item preselected;
- Enter accepts, and Tab accepts the selected item;
- a details pane toggled with Ctrl+Space;
- parameter hints after `(`.

Qt's [Custom Completer
example](https://doc.qt.io/qt-6/qtwidgets-tools-customcompleter-example.html)
shows how to route Enter, Esc and Tab to the popup. Because
[`QCompleter`](https://doc.qt.io/qt-6/qcompleter.html) can only filter by
prefix, by substring or by suffix, insthub has to rank the items itself:
with `UnfilteredPopupCompletion`, or in a list of its own.

### Error marks without new weight

- `ast.parse` gives a Python syntax error's line and column.
- `recipes.check_file` already returns problems as `path:line: ...`.
- `tomllib` gives TOML errors, with the position parsed from the message
  before Python 3.14. `config._wrong_kinds` checks reserved values.
- pyflakes (340 KB, 3.2 ms) or ruff could add unused and undefined names
  when installed.

A full check of a server file imports its driver, so it belongs on a worker,
through the existing `insthub check` path.

### jedi, later and optional

jedi would add what the domain engine lacks: names from the standard
library and from the packages of the recipe's own Python, local types, and
call tips. The check corrected how to run it:

- **Use a child process.** In-process (`InterpreterEnvironment`), jedi
  imports compiled modules into the caller to inspect them. Completing
  `QtWidgets.QApp` loaded PyQt6 into the process, and a test C extension's
  start-up code ran in the caller's process. jedi's subprocess environment
  costs about 30 MB and has the same speed.
- **Extension recipes need `safe=False`.** They run in an extension's
  Python. `jedi.create_environment` refuses that Python unless it is called
  with `safe=False`.
- **Call `gc.freeze()` after the warm-up.** The window's pauses came from
  garbage collection (see above).
- **Pin `jedi>=0.20.1`.** That release fixes jedi loading an executable path
  from a `project.json`
  ([changelog](https://raw.githubusercontent.com/davidhalter/jedi/master/CHANGELOG.rst)).
- **Never run `jedi.Interpreter` on a live `DeviceProxy`.** The proxy lists
  its names (`client.py`, `DeviceProxy.__dir__`). With jedi's default
  settings, completing `synth.frequency.` read the property twice: two
  `$get` requests to the instrument per keystroke.

jedi [is not thread safe](https://jedi.readthedocs.io/en/latest/docs/api.html),
so it needs one worker of its own. The check's counterargument: ship without
jedi first, since recipes are mostly device calls, which the domain engine
covers.

### Colours first, editing after

Colouring the read-only views carries little risk. Editing in the window
carries more, because unsaved edits can be lost in many places:

- The code box is re-read when the file changes, and must never replace a
  dirty buffer.
- A run reads the file from disk, so Run must save first.
- Leaving a page, closing the dialog, hiding the window to the tray and
  quitting all dropped the buffer at commit `8e93761`.
- A save must keep the file's BOM, encoding, line endings and mode, and
  refuse a file another user may change. `recipes.save` and `tomlfile.write`
  each did part of this then.

### Editors take Esc and Ctrl+F from the window

The window binds Esc (back) and Ctrl+F (search devices) as window actions
(`manager.py`). The web check showed that with an editor focused and its
popup open, Esc went back to the previous page instead of closing the popup,
and Ctrl+F opened the window's search. The same happens with a plain
`QPlainTextEdit`. The fix, verified, is to accept `QEvent.ShortcutOverride`
for those keys while the editor wants them.

### Borrow from Pyzo; never copy GPL or LGPL code

The check found Pyzo's `codeeditor`, which the study had missed. It was read
in the pyzo 4.22.0 wheel (July 2026, BSD-2-Clause). It is a 6,422-line
`QPlainTextEdit` editor that runs on all four bindings. It has:

- bracket matching that knows strings;
- indentation guides;
- call tips and a popup that Tab accepts;
- moving lines up and down, careful pasting and Home-key handling;
- a workaround for popup crashes on Wayland: the popup takes the ToolTip
  window type there.

To run outside Pyzo it needed three patches. It has no TOML, indents with
tabs by default, edits read-only documents, and its folding is unfinished.
Its BSD code can be borrowed with its notice. Code from Orange3's editor
(GPLv3+) and [qutepart](https://github.com/andreikop/qutepart) (LGPL) cannot
be copied into MIT insthub. qtconsole (BSD) and Spyder (MIT) are fine as
references.

### Help outside editors too (later)

Some people will keep using VS Code. Three cheap things would help them, and
none needs the editor widget:

- **Device stubs.** Stubs (`.pyi` files) generated from `describe()`, with
  one overload per device name, would let ty, pyright and pyrefly complete
  devices. ty used them in the check's test; jedi does not.
- **A schema for server files.** A JSON Schema generated from
  `config._RESERVED` would let tombi or taplo check server files. `tombi lint
  --offline` reported a wrong type at the right line and column. VS Code has
  no TOML support of its own; it needs an extension for that.
- **Two small core fixes.**
  - Annotate `bus: Bus` on `DeviceProxy`. jedi then completes `synth.bus.`.
  - Import `.device` before `.client` in `insthub/__init__.py`. That ends the
    false "Module is not callable" errors in ty and basedpyright, and in
    pyright's stricter modes. At run time `insthub.device` stays the
    function. Pylance's default mode is
    [off](https://code.visualstudio.com/docs/python/settings-reference),
    which hides this error but not the wrong type.

## What insthub leaves, and why

| What | Evidence | Why insthub leaves it |
|---|---|---|
| QScintilla (option A) | [PyPI](https://pypi.org/pypi/PyQt6-QScintilla/json): last release June 2023, `PyQt6-sip<14`; [sip ABI v14 is planned](https://riverbankcomputing.com/pipermail/pyqt/2025-September/046320.html), with old-ABI PyQt releases until Python 3.16 (October 2027) at the earliest; [Riverbank](https://www.riverbankcomputing.com/software/qscintilla/intro): PyQt only | PyQt only, so a plain-Qt fallback is needed anyway. A 2019 Python lexer, no TOML lexer, keys that differ from VS Code, a dormant package with a known break ahead. Its strengths (fast C++ lexing, folding, multiple carets) matter little in 20- to 150-line recipes and 10-line TOML boxes. |
| Monaco, CodeMirror 6 or Ace in Qt WebEngine (option C) | The weight measured above; Qt WebEngine's [Linux sandbox notes](https://doc.qt.io/qt-6/qtwebengine-platform-notes.html); display regressions on Wayland ([#8535](https://github.com/qutebrowser/qutebrowser/issues/8535), [#8927](https://github.com/qutebrowser/qutebrowser/issues/8927)) | About 120 to 130 MB of download, about 350 MB of memory and four Chromium processes for a few code boxes. GPU and Wayland breakage, root and sandbox rules, system libraries the wheels do not bundle, and an npm build. As an extra it still needs the native editor as a fallback, so insthub would keep two editors. |
| A language server for Python (pylsp, jedi-language-server, basedpyright, ty, pyrefly) | The engine table above | A second process, 126 to 718 MB, and a protocol client to write. None of them sees devices. pyrefly (stable, MIT) and ty are the ones to look at again if one is ever wanted. |
| Zuban | [PyPI](https://pypi.org/pypi/zuban/json) | AGPL-3.0 |
| tree-sitter, and tree-sitter-language-pack | [PyPI](https://pypi.org/pypi/tree-sitter/json); [the language pack's download model](https://docs.tree-sitter-language-pack.xberg.io/concepts/download-model/) | Compiled wheels, and slower per key unless much more code is written. The language pack downloads grammars on first use and failed offline. |
| superqt's `CodeSyntaxHighlight` | [its source](https://raw.githubusercontent.com/pyapp-kit/superqt/main/src/superqt/utils/_code_syntax_highlight.py) | It keeps no state across lines (the second line of a docstring got no colour), and it brings qtpy. |
| Spyder's and Orange3's editors, qutepart, pyqode | [Spyder](https://pypi.org/pypi/spyder/json) (50 requirements); [Orange3](https://github.com/biolab/orange3/tree/master/Orange/widgets/data/utils/pythoneditor); [qutepart](https://pypi.org/pypi/qutepart/json) (2022, PyQt5); [pyqode](https://github.com/pyQode/pyqode.core) (bug fixes only) | Not usable alone, GPL or LGPL, or stale |
| KSyntaxHighlighting | [KDE's Python bindings](https://develop.kde.org/docs/getting-started/python/python-bindings/) | No binding on PyPI |
| pyside6-scintilla | [PyPI](https://pypi.org/pypi/pyside6-scintilla/json) | First release in June 2026, one author: too young. PySide6 only. |
| Qt WebView | [Qt docs](https://doc.qt.io/qt-6/qtwebview-index.html) | Uses Qt WebEngine on Linux anyway. Meant for QML, and PyQt6 has no module for it. |
| taplo from PyPI, tomlkit | [taplo on PyPI](https://pypi.org/pypi/taplo/json) | taplo's PyPI build has no language server. `tomlfile.py` already edits TOML while keeping comments. |
| `tokenize` as the live lexer | The measurement above | It raises on an unclosed string, which typing produces all the time |
| jedi in the window's own process, and `jedi.Interpreter` on live proxies | The check's experiments | Imports compiled modules into the window, and reads instrument properties on each keystroke |
| Colouring a `QLineEdit` through input-method formats | *Synthesis* test, below | Fragile: it worked only from the second event, and needed a different call on PyQt6 than on PySide6 |
| Taking all of Pyzo's editor | The pyzo 4.22.0 wheel | 6,422 lines to own, with no TOML. Borrowing parts costs less. |

## Checked and corrected

### QScintilla

- **PySide6.** The study said a PySide6 program cannot load QScintilla. The
  failure it saw came from two Qt patch versions (6.12.0 and 6.12.1). With
  matched versions it loads and can be embedded through a pointer bridge.
  That is still no way to ship it, but the reason given was wrong.
- **jedi and devices.** The study said jedi cannot see devices. That holds
  for static analysis only. `jedi.Interpreter` sees a live proxy's names,
  but reads properties as it goes.
- **The lexers.** The study called its Python fix "good". It turns `type`,
  `match` and `case` into keywords everywhere. Its TOML lexer coloured the
  keys `info`, `nan_policy` and `2024` as numbers, `"my key"` as a string,
  and left keys inside inline tables uncoloured.
- **Keys and mouse.** There are more key conflicts than the study counted.
  The horizontal scroll bar always shows, and multiple selection is off by
  default. On Linux a mouse click cannot add a caret; that is not an
  artefact of the offscreen tests.
- **The ABI change** is planned, not hypothetical ([sip
  docs](https://python-sip.readthedocs.io/en/stable/abi_versions.html)).
- **Found by the check.** `selectedText()` returns junk bytes after a column
  selection. conda-forge rebuilt QScintilla for PyQt6 6.12 on 2026-11-24
  ([conda-forge](https://api.anaconda.org/package/conda-forge/qscintilla2)).

### insthub's own editor

- **TOML.** Line-by-line lexing does not match whole-file lexing exactly:
  arrays that span lines broke. The one-line loop fix repairs it.
- **Python.** Lexing differs in more places than docstrings: leading spaces,
  and placeholders inside docstrings. None of it is visible except the
  docstring colour.
- **A public route exists.** Pygments' `ExtendedRegexLexer` can carry the
  state without private names, but it keeps the TOML bug, and its loop
  cannot be patched. The copied loop with the fix stays the better choice.
- **The prototype's bugs.** Read-only documents were edited, tab indentation
  broke, and the colours were hard-coded. None of the 36 checks covered
  these.
- **The lowest Pygments** (found while building the editor, after the
  study). Lexed line by line, Pygments 2.15.0 to 2.16.1 mark a TOML `"""`
  string over several lines as an error; 2.17.0, 2.17.2, 2.18.0, 2.19.0,
  2.20.0 and 2.21.0 match the whole document. The study had tried only
  2.21.0.
- **Found by the check.** Pyzo's editor. The one-line code fields (a
  `QLineEdit` has no document to colour). The fallback without Pygments.
  jedi's child process following `VIRTUAL_ENV`. The Wayland popup risk.
  CRLF. Also, [VS Code does not close quotes inside
  strings](https://raw.githubusercontent.com/microsoft/vscode/main/extensions/python/language-configuration.json),
  while the prototype did.

### The web editor

- **The qutebrowser 6.11 bug** came from qutebrowser's own workaround
  ([#8908](https://github.com/qutebrowser/qutebrowser/pull/8908)), not from
  Qt WebEngine.
- **Security fixes.** Chromium 140 is only the feature base. Security fixes
  are backported ([Qt wiki](https://wiki.qt.io/QtWebEngine/ChromiumVersions)).
- **Tab order.** The study left it unexplained. The view's focus proxy is
  added at the end of the tab order, and two `setTabOrder` calls fix it.
- **Windows 10.** [Qt 6.12 is the last Qt for Windows
  10](https://doc.qt.io/qt-6/windows.html). That applies to all of PyQt6,
  not only to WebEngine.
- **Found by the check.**
  - The window's Esc and Ctrl+F actions take those keys from the editor.
  - Chromium's own context menu offers Reload on read-only text, which
    drops edits. A navigation replaces the page.
  - WebEngine needs system libraries such as libnss3 and libasound2.
  - PyQt6 and its WebEngine wheels can drift apart in version.
  - Ace needs no build step.

### Completion engines

- **jedi.** In-process jedi imports compiled modules into the window, so use
  a child process. Extension Pythons need `safe=False`. The pauses come from
  garbage collection.
- **The false errors.** Pylance's default mode hides them. ty counted 35,
  not 36.
- **The footprint test.** Adding jedi to its forbidden list is not needed:
  the test already fails on any third-party module besides numpy and
  msgpack.
- **Ranking.** The prototype's ranking was not VS Code's (see above).
- **Python 3.15.** jedi works on it, though jedi does not declare it.
- **Found by the check.** pyrefly and tombi. Bare `device("` calls, and
  reusing `recipes.py`'s AST walk. Stubs for outside editors. jedi's new
  contribution rule on the use of LLMs (November 2026), which matters if
  insthub ever sends fixes upstream.

### This note's own checks (synthesis)

- **`describe()` is already in the window.** The check said a recipe editor
  needs a new cache of every device's `describe()`. The probe already holds
  it (see above).
- **Colouring a `QLineEdit`.** An empty `QInputMethodEvent` with text
  formats can colour spans of a `QLineEdit` without changing its text or its
  undo history. In a test on PyQt6 6.12.1 and PySide6 6.12.0, offscreen,
  both bindings ignored the first such event. PyQt6 coloured nothing until
  the format was wrapped in a `QVariant`. That is too fragile to build on,
  so a one-line code field gets completion but no colours.

## Not verified

- Windows, and real Wayland and X11 sessions. The popup's placement and
  focus there are unknown: Pyzo documents crashes on Ubuntu 22.04 with
  Wayland and Qt 6, and whether that still happens on Qt 6.12 is not known.
- PyQt5 and PySide2.
- Input methods, screen readers, HiDPI on real monitors.
- Slow lab PCs.
- tombi's completion from a schema over its language server: the check's
  probe returned an empty list.
