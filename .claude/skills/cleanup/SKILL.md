---
name: cleanup
description: Tidy the work that has landed since the last "Cleanup of" commit so it reads as if the repo's original careful author wrote it, preserving behavior. Use when the user asks for a cleanup, a cleanup pass, or to tidy recent work. Not a bug hunt and not a restyle.
---

# Cleanup passes

1. A cleanup pass tidies work that has already landed so it reads as if the repo's original careful author wrote it, and it is neither a bug hunt nor a restyle.
2. Its default scope is every commit since the newest commit whose subject starts with "Cleanup of" (`git log --grep='^Cleanup of' -1`; with none, the whole history); state that range (first and last commit, counts of commits, files and lines, and the topics it holds) before reading anything, and never narrow it on your own.
3. Split the range into topics by feature, not by folder, and clean, check and commit each topic on its own so a pass stopped halfway still lands what it finished.
4. Every change preserves behavior: what the user sees and what an API returns stay the same, and anything that would change them goes in the report as a proposal.
5. Within that limit be bold, because deleting dead code, merging duplicate implementations, splitting an overgrown module or moving a concern to its owner preserves behavior however many lines it moves.
6. Settle "maybe still used" with evidence: grep the name across the whole repo and use `git log -S'<name>'` to see when its last caller went, then delete it if dead, or propose it along with what the search found.
7. Expect to restructure: read the end state as one design and rebuild what the incremental steps bent, such as a file past ~1,000 lines, a function past ~100, a module with a second job, an adapter between two shapes of one record, or a repeated per-case switch that one table would replace.
8. Expect to delete: find what the new work superseded (the old component, its styles, endpoint, settings, tests and doc sections), including in files the diff never touched.
9. Remove compatibility shims, fallbacks and settled flags unless something still needs them, such as a released client or stored data that was never migrated, and then leave a comment naming that reason.
10. Make new code conform to the repo's existing controls, classes, helpers and design tokens instead of inventing new ones, and never restyle the old parts to match the new.
11. Replace hard-coded colours, sizes, durations and repeated magic numbers with tokens or one named constant, and delete CSS, state, props and handlers that nothing uses.
12. Cut over-engineering: abstractions with one caller, options nothing sets, defensive branches for impossible states, speculative utilities, unmeasured caching, and wrapper layers that exist only so code "could" be swapped.
13. For each test, ask which plausible bug would make it fail, and delete tests that cannot fail, mirror the implementation, or only detect change (exact wording, CSS values, whole snapshots).
14. Merge near-identical tests into parametrized ones, move pure logic out of browser tests into unit tests, and always keep regression tests and every behavior's last test.
15. Rewrite changed docs as plain reference prose by cutting praise adjectives, process narration ("now", "previously", "no longer"), throat-clearing, hedges and sentences over ~25 words.
16. Check that the docs are still true: every name they mention exists, every new endpoint, setting or file is documented, and sections about replaced implementations are deleted.
17. Collect findings first, then apply them in this order: delete superseded and dead code, prune tests, restructure and dedupe, simplify, replace raw values, conform the UI, rewrite the docs.
18. Edit only the files the scoped commits touched, the files holding what they superseded, and shared files a fix must reach, and leave any file that was dirty before the pass began alone.
19. When a topic's affected tests, lint and doc-link checks pass, commit it by explicit path under "Cleanup of <topic>: <what changed>" (asking for a cleanup counts as asking for these commits), and never use `git add -A`, `commit -a`, stash, amend or push.
20. Finish by removing worktrees and branches that are merged and clean, asking about any that have uncommitted or unmerged work, and reporting the scope, the changes applied, the tests pruned, the proposals, unfinished work (TODOs, stubs, debug prints, half-built pairs) as next tasks, and the verification results.

## In this repo (insthub)

### Checks

Run everything from the repo root with the project's virtualenv.

- Tests: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q -p no:cacheprovider <files>`. The whole suite takes about two minutes, so run the topic's own files while working and the whole suite before each commit.
- Lint: `.venv/bin/ruff check insthub tests examples docs .claude/skills` (not `.`, which also lints the copies in `.claude/worktrees/`). The repo carries some findings already (blind `except Exception` at thread boundaries, `subprocess.run` without `check`). A topic must add none to the files it touched; record the count before you start. Never run `ruff format`: the repo is not formatted by it, and reformatting is a restyle.
- Docs: `.venv/bin/python .claude/skills/cleanup/check_docs.py` checks every relative link and anchor in the Markdown files, and every `docs/....md#anchor` that code names in a comment or docstring.
- Flaky under load: `test_manager.py::test_previews_show_the_last_frame_without_subscribing` can fail while other suites run; re-run it alone before suspecting a change.
- Topics in parallel: give each its own worktree under `.claude/worktrees/`, started at local `main` (a fresh worktree may start at `origin/main`: `git reset --hard main` there first), then review and cherry-pick each topic's commits onto `main` and run the whole suite after each.
- Core footprint: `tests/test_footprint.py` fails if `import insthub` loads anything beyond the core modules (`device`, `server`, `client`, `codec`, `wire`, `registry`, `errors`, `_version`). Moving code into the core must not add an import there.

### Topics and where they live

Topics follow the features, and most features span code, tests and docs.

| Topic | Code | Tests | Docs |
|---|---|---|---|
| Bus core: devices, servers, clients, wire format, streams | `device.py` `server.py` `client.py` `codec.py` `wire.py` `registry.py` `errors.py` | `test_device` `test_rpc` `test_streams` `test_codec` `test_discovery` `test_meta` `test_footprint` | `architecture.md`, guide sections on devices and clients |
| Server files, services and the command line | `config.py` `tomlfile.py` `service.py` `launcher.py` `cli.py` `bench.py` `sim.py` | `test_config` `test_tomlfile` `test_service` `test_cli` `test_operations` | `running-servers.md`, `adding-a-device.md` |
| AI agents (MCP) | `mcp.py` `render.py` | `test_mcp` | `agents.md` |
| Extensions and panels | `extensions.py` `insthub-extension.toml` `sim_ui.py` `examples/extension/` | `test_extensions` `test_example_extension` | `design.md#extensions`, guide sections on extensions and panels |
| Recipes | `recipes.py` `examples/sim_recipes.py` | `test_recipes` | `design.md#recipes`, `guide.md#recipes` |
| Live plots and device controls | `qt.py` `viewer.py` `controls.py` | `test_controls` `test_gui` | guide section on GUIs |
| Manager window | `manager.py` `pages.py` `cookbook.py` `file_window.py` `systray.py` `forms.py` `widgets.py` `inventory.py` | `test_manager` `test_operations` | `guide.md#the-manager-window` |
| Code and TOML editors | `editor.py` `complete.py` `complete_python.py` `complete_toml.py` | `test_editor` `test_complete` `test_editing` | `design.md#code-and-toml-editors` |

### Conventions to conform to

- The window's colours, sizes and icons come from `widgets.py` (`Theme` tokens, `stylesheet()`, the icon helpers). New widgets use those, not literal hex colours or pixel sizes.
- GUI code never blocks on an instrument: it goes through `qt.watch`, `qt.start` and the window's workers (`manager._Workers`, which call `inventory.Backend`).
- Constants that tests or other modules read are documented with `#:` comments above them.
- Docs and docstrings use the repo's own voice: short plain sentences that say what a thing does, the user's words rather than the implementation's.
- `docs/researches/` holds dated research notes about other projects. Fix names of insthub's own code that they get wrong, and leave their findings about other projects alone.
- `tmp/` and `.insthub/` are ignored scratch folders: never edit or delete them.
- Worktrees live in `.claude/worktrees/`; feature branches merge into `main` with a "Merge ... into main" commit. `git branch --merged main` lists the branches step 20 may delete.
