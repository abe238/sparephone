"""Terminal rendering for the setup wizard. Standard library only.

Everything here builds a list of text lines and prints nothing, so a screen can be compared in a test.
Three looks, one set of words:

    color   ANSI colors, Unicode glyphs      (a terminal that can show them)
    plain   no colors, Unicode glyphs        (NO_COLOR set, or TERM=dumb)
    ascii   no colors, ASCII glyphs          (output is not a terminal, or the locale is not UTF-8)

The width is the terminal's, capped at MAX_WIDTH. Text wraps with a hanging indent, so a narrow terminal
(60 columns and up are tested) keeps the columns lined up. No emoji.
"""
import os
import re
import shutil
import textwrap

MAX_WIDTH = 76
MIN_WIDTH = 40            # below this a terminal is treated as this wide; 60 and up is the tested range

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Restrained palette: the terminal's own default colors plus one accent. Green and red mean pass and fail only.
_ROLES = {"accent": "94", "ok": "32", "bad": "31", "dim": "2", "bold": "1"}

_UNI = {"ok": "✓", "bad": "✗", "skip": "–", "todo": "○", "doing": "◉", "done": "●",
        "bullet": "•", "link": "──", "rule": "─", "tl": "┌", "tr": "┐",
        "bl": "└", "br": "┘", "v": "│", "h": "─", "ell": "…"}
_ASC = {"ok": "+", "bad": "x", "skip": "-", "todo": "o", "doing": "@", "done": "#", "bullet": "*", "link": "--",
        "rule": "-", "tl": "+", "tr": "+", "bl": "+", "br": "+", "v": "|", "h": "-", "ell": "..."}
_STATE_ROLE = {"ok": "ok", "bad": "bad", "skip": "dim", "todo": "dim", "doing": "accent"}


def vlen(text):
    return len(_ANSI.sub("", text))


class Style:
    def __init__(self, color=False, unicode=False, width=MAX_WIDTH):
        self.color = color
        self.unicode = unicode
        self.width = max(MIN_WIDTH, min(int(width), MAX_WIDTH))
        self.g = _UNI if unicode else _ASC

    @classmethod
    def detect(cls, stream, environ=None):
        env = os.environ if environ is None else environ
        tty = bool(getattr(stream, "isatty", lambda: False)())
        dumb = env.get("TERM") == "dumb"
        color = tty and not dumb and not env.get("NO_COLOR")
        locale = (env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG") or "").upper()
        unicode = tty and not dumb and ("UTF-8" in locale or "UTF8" in locale)
        width = shutil.get_terminal_size((MAX_WIDTH, 24)).columns if tty else MAX_WIDTH
        return cls(color, unicode, width)

    def paint(self, role, text):
        if not self.color or not text or role not in _ROLES:
            return text
        return f"\x1b[{_ROLES[role]}m{text}\x1b[0m"

    def wrap(self, text, indent=3, hang=None, width=None):
        """Wrap one paragraph to the width. `hang` is the indent of the continuation lines."""
        hang = indent if hang is None else hang
        width = width or self.width
        lines = textwrap.wrap(text, width=width, initial_indent=" " * indent, subsequent_indent=" " * hang,
                              break_long_words=False, break_on_hyphens=False)
        return lines or [""]

    def rail(self, step, total):
        marks = [self.g["done"] if i < step else self.g["doing"] if i == step else self.g["todo"]
                 for i in range(1, total + 1)]
        painted = [self.paint("ok" if i < step else "accent" if i == step else "dim", m)
                   for i, m in enumerate(marks, 1)]
        return " " + self.paint("dim", self.g["link"]).join(painted)

    def rule(self):
        return self.paint("dim", self.g["rule"] * self.width)


class Screen:
    """One full screen: progress rail, rule, body, rule, key hints. Build it, then `.lines()`."""

    def __init__(self, style, step=None, total=8, name=""):
        self.s = style
        self.step, self.total, self.name = step, total, name
        self.body = []
        self.keys = []

    # ----- body pieces -----

    def blank(self):
        self.body.append("")
        return self

    def h(self, text):
        self.body.append(" " + self.s.paint("bold", text))
        return self

    def p(self, text, indent=3, role=None):
        for line in self.s.wrap(text, indent):
            self.body.append(self.s.paint(role, line) if role else line)
        return self

    def bullet(self, text, indent=3):
        lead = " " * indent + self.s.g["bullet"] + " "
        lines = self.s.wrap(text, indent + 2)
        lines[0] = lead + lines[0][indent + 2:]
        self.body.extend(lines)
        return self

    def item(self, label, text, indent=3):
        """A numbered line whose continuation lines hang under the text."""
        lines = self.s.wrap(text, indent + len(label) + 2)
        lines[0] = " " * indent + label + "  " + lines[0][indent + len(label) + 2:]
        self.body.extend(lines)
        return self

    def mark(self, state, label, tag="", note=None):
        """A status row: glyph, label, and a tag in a right-aligned column. state: ok bad skip todo doing."""
        role = _STATE_ROLE[state]
        glyph = self.s.paint(role, self.s.g[state])
        tag_role = {"ok": "dim", "bad": "bad", "skip": "dim", "todo": "dim", "doing": "accent"}[state]
        left = 3 + 1 + 2                       # indent, glyph, gap: where the label starts
        room = self.s.width - left - (len(tag) + 2 if tag else 0)
        parts = textwrap.wrap(label, width=max(room, 12), break_long_words=False, break_on_hyphens=False) or [""]
        first = " " * 3 + glyph + "  " + parts[0]
        if tag:
            pad = self.s.width - vlen(first) - len(tag)
            first += " " * max(pad, 2) + self.s.paint(tag_role, tag)
        self.body.append(first)
        for extra in parts[1:]:
            self.body.append(" " * left + extra)
        for n in ([] if note is None else [note] if isinstance(note, str) else note):
            for line in self.s.wrap(n, left, width=self.s.width):
                self.body.append(self.s.paint("dim", line))
        return self

    def kv(self, key, value, key_width=None):
        """Aligned pairs. The value wraps under itself."""
        kw = key_width or 20
        lines = self.s.wrap(value, 3 + kw, width=self.s.width) if value else [" " * (3 + kw)]
        self.body.append(" " * 3 + key.ljust(kw) + lines[0][3 + kw:])
        self.body.extend(lines[1:])
        return self

    def cmd(self, text, indent=8):
        """A shell command, copyable: long ones break at spaces with a trailing backslash."""
        words, lines, cur = text.split(" "), [], ""
        room = self.s.width - indent - 8            # the continuation lines are indented 4 more, and end in " \\"
        for w in words:
            if cur and len(cur) + 1 + len(w) > room:
                lines.append(cur + " \\")
                cur = w
            else:
                cur = (cur + " " + w) if cur else w
        lines.append(cur)
        for i, line in enumerate(lines):
            lead = "$ " if i == 0 else "      "
            self.body.append(self.s.paint("dim", " " * indent + lead + line))
        return self

    def box(self, title, rows):
        """A framed summary. rows: (key, value) pairs, or a plain string paragraph, or None for a gap."""
        g, w = self.s.g, self.s.width - 2
        inner = w - 2
        head = f"{g['h']} {title} "
        self.body.append(" " + g["tl"] + head + g["h"] * (inner - len(head)) + g["tr"])

        def line(text=""):
            self.body.append(" " + g["v"] + (" " + text).ljust(inner) + g["v"])

        line()
        for row in rows:
            if row is None:
                line()
            elif isinstance(row, str):
                for ln in textwrap.wrap(row, width=inner - 4, break_long_words=False):
                    line("  " + ln)
            else:
                key, value = row
                kw = 18
                parts = textwrap.wrap(value, width=max(inner - 4 - kw, 10), break_long_words=False) or [""]
                line("  " + key.ljust(kw) + parts[0])
                for extra in parts[1:]:
                    line("  " + " " * kw + extra)
        line()
        self.body.append(" " + g["bl"] + g["h"] * inner + g["br"])
        return self

    # ----- footer and output -----

    def hint(self, *pairs):
        """Key hints, e.g. hint(("Enter", "continue"), ("q", "quit"))."""
        self.keys = list(pairs)
        return self

    def lines(self):
        out = []
        if self.step:
            title = f"Step {self.step} of {self.total}  {self.name}"
            head = self.s.rail(self.step, self.total) + "   " + self.s.paint("bold", title)
            if vlen(head) > self.s.width:                 # too narrow for one line: the name goes below
                out.append(self.s.rail(self.step, self.total))
                out.append(" " + self.s.paint("bold", title))
            else:
                out.append(head)
        elif self.name:
            out.append(" " + self.s.paint("bold", self.name))
        out.append(self.s.rule())
        out.extend(self.body)
        out.append(self.s.rule())
        if self.keys:
            hint = "    ".join(self.s.paint("bold", k) + " " + v for k, v in self.keys)
            plain = "    ".join(k + " " + v for k, v in self.keys)
            if len(plain) + 1 <= self.s.width:
                out.append(" " + hint)
            else:                                           # one hint per line when they do not fit
                out.extend(" " + self.s.paint("bold", k) + " " + v for k, v in self.keys)
        return out


def error_frame(style, step, name, title, what, why=None, do=(), more=None):
    """One failure, done well: what happened, why it matters, the one thing to do. No traces, no numbers."""
    sc = Screen(style, step, name=name)
    sc.body.append(" " + style.paint("bad", style.g["bad"]) + "  " + style.paint("bold", title))
    sc.h("What happened").p(what)
    if why:
        sc.h("Why it matters").p(why)
    if do:
        sc.h("Do this")
        for line in do:
            sc.p(line)
    if more:
        sc.blank().p(more, indent=1, role="dim")
    return sc
