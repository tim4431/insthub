"""Check that the docs' links still lead somewhere.

    .venv/bin/python .claude/skills/cleanup/check_docs.py

Checks every relative link and image in the tracked Markdown files, and every
`docs/....md#anchor` that code, TOML or a doc names in plain text: the file must
exist and the anchor must be a heading of it (GitHub's slugs).  Research notes
(docs/researches/) cite other projects' files in plain text, so only their links
are checked.  Prints one line per broken reference and exits 1 if there is any.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
MENTION = re.compile(r"(?<![\w/.-])((?:docs/[\w./-]+\.md|README\.md)(?:#[\w-]+)?)")
FENCE = re.compile(r"^\s*(```|~~~)")


def tracked(*patterns: str) -> list[Path]:
    out = subprocess.run(["git", "ls-files", *patterns], cwd=ROOT, capture_output=True, text=True, check=True)
    return [ROOT / line for line in out.stdout.splitlines() if (ROOT / line).exists()]


def prose(path: Path) -> list[tuple[int, str]]:
    """The lines of a Markdown file outside fenced code blocks."""
    lines, fenced = [], False
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced:
            lines.append((number, line))
    return lines


def slug(heading: str) -> str:
    text = re.sub(r"`|\*\*?|__?", "", heading).strip().lower()
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


_anchors: dict[Path, set[str]] = {}


def anchors(path: Path) -> set[str]:
    if path not in _anchors:
        seen: dict[str, int] = {}
        for _, line in prose(path):
            if m := re.match(r"#{1,6}\s+(.*?)\s*#*\s*$", line):
                base = slug(m.group(1))
                n = seen.get(base, 0)
                seen[base] = n + 1
                seen.setdefault(base if n == 0 else f"{base}-{n}", 1)
        _anchors[path] = set(seen)
    return _anchors[path]


def problem(target: str, base: Path) -> str | None:
    path_part, _, anchor = target.partition("#")
    path = (base / path_part).resolve() if path_part else None
    if path is not None and not path.exists():
        return "no such file"
    if anchor and (path is None or path.suffix == ".md"):
        md = path or base
        if anchor not in anchors(md):
            return f"no heading #{anchor} in {md.relative_to(ROOT)}"
    return None


def main() -> int:
    broken = []
    for md in tracked("*.md"):
        for number, line in prose(md):
            for target in LINK.findall(line):
                if re.match(r"[a-z]+:", target):  # http:, https:, mailto:
                    continue
                base = md if target.startswith("#") else md.parent
                if why := problem(target, base):
                    broken.append(f"{md.relative_to(ROOT)}:{number}: {target}: {why}")
    for f in tracked("*.py", "*.toml", "*.md"):
        if "researches" in f.parts or ".claude" in f.parts:  # .claude: this skill names `docs/....md` itself
            continue
        lines = prose(f) if f.suffix == ".md" else enumerate(f.read_text(encoding="utf-8").splitlines(), 1)
        for number, line in lines:
            for target in MENTION.findall(line):
                if f.suffix == ".md" and f"]({target}" in line:
                    continue  # a link, checked above
                if why := problem(target, ROOT):
                    broken.append(f"{f.relative_to(ROOT)}:{number}: {target}: {why}")
    for line in broken:
        print(line)
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
