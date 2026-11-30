"""Call audio never reaches a log (design review S3).

A source scan over every module that handles call audio or reports on it: each log call has fixed text and only a
short list of non-audio arguments (a reason word, an exception's type name). The scan is itself tested by planting
the two leaks the reviewer planted, which the earlier tests missed, and by checking that it flags them."""
import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

AUDIO_MODULES = ("pcm.py", "pacer.py", "pacer_native.py", "bridge.py", "pcmsock.py", "audio.py", "qos.py",
                 "faultinject.py")
EXTRA = (ROOT / "sparephone" / "linecheck.py",)
LEVELS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log", "fatal"}
LOGGERS = {"log", "logger", "logging", "_log", "_logger"}
ALLOWED_NAMES = {"why", "reason", "FAILED_TEXT"}          # a reason word from the code's own fixed set, a fixed message
ALLOWED_ATTRS = {("self", "error")}              # audio.py: set from type(error).__name__


def leaks(source, allow_print=False):
    """Every log call in `source` that is not fixed text with allowed arguments, as (line, reason)."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Name) and fn.id == "print":
            if not allow_print:
                found.append((node.lineno, "print"))
            continue
        if not (isinstance(fn, ast.Attribute) and fn.attr in LEVELS):
            continue
        base = fn.value
        if not (isinstance(base, ast.Name) and base.id in LOGGERS):
            continue
        if not node.args:
            found.append((node.lineno, "no message"))
            continue
        first = node.args[0]
        if not ((isinstance(first, ast.Constant) and isinstance(first.value, str) and "{" not in first.value)
                or (isinstance(first, ast.Name) and first.id in ALLOWED_NAMES)):
            found.append((node.lineno, "message is not fixed text"))
        if node.keywords:
            found.append((node.lineno, "keyword arguments (extra, exc_info)"))
        for arg in node.args[1:]:
            ok = ((isinstance(arg, ast.Name) and arg.id in ALLOWED_NAMES)
                  or (isinstance(arg, ast.Attribute) and arg.attr == "__name__" and isinstance(arg.value, ast.Call)
                      and getattr(arg.value.func, "id", "") == "type")
                  or (isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name)
                      and (arg.value.id, arg.attr) in ALLOWED_ATTRS))
            if not ok:
                found.append((node.lineno, "argument is not a reason word or a type name"))
    return found


class LogPrivacyScan(unittest.TestCase):
    def test_every_audio_module_logs_fixed_text_only(self):
        for path in [ROOT / "sparephone" / "macbt" / name for name in AUDIO_MODULES]:
            self.assertTrue(path.is_file(), str(path))
            self.assertEqual(leaks(path.read_text()), [], path.name)
        for path in EXTRA:               # an operator tool: it prints its report to the terminal on purpose, and never logs
            self.assertEqual(leaks(path.read_text(), allow_print=True), [], path.name)

    def test_the_scan_flags_the_planted_leaks_of_the_review(self):
        planted = ('import logging\nlog = logging.getLogger("x")\n'
                   'def f(data, packet):\n'
                   '    log.debug("speech %r", data)\n'
                   '    log.debug("packet %r", packet.data)\n'
                   '    log.info("got %s" % data)\n'
                   '    log.info(f"got {data}")\n'
                   '    log.warning("x", extra={"d": data})\n'
                   '    print(data)\n')
        self.assertEqual([line for line, _ in leaks(planted)], [4, 5, 6, 7, 8, 9])

    def test_the_scan_accepts_the_existing_forms(self):
        fine = ('log.warning("failed (%s)", type(error).__name__)\nlog.info("suspended (%s)", why)\n'
                'log.warning(FAILED_TEXT)\nlog.warning("x (%s)", self.error)\n')
        self.assertEqual(leaks(fine), [])


if __name__ == "__main__":
    unittest.main()
