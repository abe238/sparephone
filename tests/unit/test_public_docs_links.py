"""The published Markdown pages tell the truth about the repository.

Walks every Markdown file in the public tree (the tree minus the legacy set in tools/legacy-manifest.txt when that
file exists, and minus pages that are never published: docs/design, docs/research, the internal project notes (not published),
docs/MEASURED_TEST*.md) and fails when

* a link to a file in the repository points at a file that is not in that tree, or
* a code span or code block has `sparephone <word>` (or `bin/sparephone <word>`) whose first word is not a
  sub-command of the real command line (read from sparephone/cli.py's own usage text).

Reads files only; writes nothing."""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sparephone import cli  # noqa: E402

MANIFEST = ROOT / "tools" / "legacy-manifest.txt"
SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules", ".project-map", "vendor", "dist", "build", ".mypy_cache"}
UNPUBLISHED = ("docs/design/", "docs/research/", "the internal project notes (not published)", "docs/MEASURED_TEST")

FENCE = re.compile(r"^(```|~~~).*?^\1[ \t]*$", re.S | re.M)
LINK = re.compile(r"(?<!\!)\[[^\]\n]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)|!\[[^\]\n]*\]\(([^)\s]+)\)")
INLINE_CODE = re.compile(r"`([^`\n]+)`")
COMMAND = re.compile(r"(?<![\w./-])(?:bin/)?sparephone[ \t]+(--?[A-Za-z][\w-]*|[A-Za-z][\w-]*)")
SKIP_BEFORE = ("pip install", "pip3 install", "cd ", "git clone")


def manifest_regexes():
    if not MANIFEST.exists():                           # the public tree has no legacy set
        return []
    out = []
    for line in MANIFEST.read_text().splitlines():
        pattern = line.split("#", 1)[0].strip()
        if not pattern:
            continue
        if pattern.endswith("/"):
            out.append(re.compile(re.escape(pattern) + ".*", re.S))
        else:
            out.append(re.compile("".join("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c)
                                          for c in pattern) + r"\Z"))
    return out


def public_files():
    regexes = manifest_regexes()
    found = set()
    for p in ROOT.rglob("*"):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts):
            continue
        r = rel.as_posix()
        if any(rx.match(r) for rx in regexes):
            continue
        found.add(r)
    return found


def published_markdown(files):
    return sorted(f for f in files if f.endswith(".md") and not f.startswith(UNPUBLISHED))


def repo_links(text):
    """Targets of Markdown links outside code blocks, minus web addresses and in-page anchors."""
    text = FENCE.sub("", text)
    out = []
    for m in LINK.finditer(text):
        target = (m.group(1) or m.group(2)).strip("<>")
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target) or target.startswith("#"):
            continue
        out.append(target.split("#", 1)[0].split("?", 1)[0])
    return [t for t in out if t]


def code_texts(text):
    blocks = [m.group(0) for m in FENCE.finditer(text)]
    rest = FENCE.sub("", text)
    return blocks + INLINE_CODE.findall(rest)


def commands_used(text):
    found = []
    for chunk in code_texts(text):
        for line in chunk.splitlines():
            for m in COMMAND.finditer(line):
                before = line[:m.start()]
                if "#" in before or before.strip().endswith(SKIP_BEFORE) or line.lstrip().startswith(SKIP_BEFORE):
                    continue                                    # a shell comment, or `pip install sparephone`
                found.append(m.group(1))
    return found


def real_subcommands():
    names = {"--version", "-V", "-h", "--help", "help"}
    for line in cli.USAGE.splitlines():
        m = re.match(r"^    sparephone ((?:[a-z]+ \| )*[a-z]+)", line)
        if m:
            names.update(m.group(1).split(" | "))
    return names


class TestPublicDocs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = public_files()
        cls.pages = published_markdown(cls.files)

    def test_there_are_pages_to_check(self):
        for need in ("README.md", "docs/SETUP-LINUX.md", "docs/SETUP-MAC.md", "docs/ARCHITECTURE.md",
                     "SECURITY.md", "CONTRIBUTING.md", "CODE_OF_CONDUCT.md"):
            self.assertIn(need, self.pages)

    def test_every_repository_link_points_at_a_file_in_the_public_tree(self):
        bad = []
        for page in self.pages:
            base = Path(page).parent
            for target in repo_links((ROOT / page).read_text(encoding="utf-8")):
                if target.startswith("/"):
                    rel = Path(target.lstrip("/"))
                else:
                    rel = base / target
                norm = Path(*[p for p in rel.parts if p != "."])
                parts = []
                for p in norm.parts:
                    parts.append(p) if p != ".." else (parts.pop() if parts else None)
                resolved = "/".join(parts)
                is_dir = any(f.startswith(resolved.rstrip("/") + "/") for f in self.files) if resolved else True
                if resolved not in self.files and not is_dir:
                    bad.append(f"{page} -> {target}")
        self.assertEqual(bad, [], "links to files that are not in the public tree")

    def test_every_sparephone_command_in_a_code_span_is_a_real_subcommand(self):
        real = real_subcommands()
        bad = []
        for page in self.pages:
            for word in commands_used((ROOT / page).read_text(encoding="utf-8")):
                if word not in real:
                    bad.append(f"{page}: sparephone {word}")
        self.assertEqual(bad, [], "sparephone sub-commands that do not exist")

    def test_the_checkers_themselves_catch_a_bad_link_and_a_bad_command(self):
        self.assertEqual(repo_links("see [x](docs/NOPE.md#a) and [y](https://example.com) and [z](#top)"), ["docs/NOPE.md"])
        self.assertEqual(repo_links("```\n[x](docs/NOPE.md)\n```"), [])
        self.assertEqual(commands_used("run `sparephone dail owner` then `bin/sparephone doctor`"), ["dail", "doctor"])
        self.assertEqual(commands_used("```sh\npip install sparephone\nsparephone status\ncd sparephone\n```"), ["status"])
        self.assertEqual(commands_used("```sh\nls   # not the sparephone checkout\n```"), [])
        self.assertIn("ctl", real_subcommands())
        self.assertIn("gates", real_subcommands())
        self.assertNotIn("dial", real_subcommands())


if __name__ == "__main__":
    unittest.main()
