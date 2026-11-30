"""docs/MCP-TOOLS.md is generated from the server's own tool definitions; this fails when they drift.
Regenerate with:  python3 tests/unit/test_mcp_docs.py --write"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone import events, mcp_server  # noqa: E402

DOC = ROOT / "docs" / "MCP-TOOLS.md"


class TestToolDoc(unittest.TestCase):
    def test_the_doc_is_exactly_what_the_server_defines(self):
        want = mcp_server.tool_reference_markdown()
        have = DOC.read_text() if DOC.exists() else ""
        self.assertEqual(have, want, "docs/MCP-TOOLS.md drifted from sparephone/mcp_server.py; run "
                                     "python3 tests/unit/test_mcp_docs.py --write")

    def test_the_doc_has_every_tool_status_word_retry_word_and_event_type(self):
        text = DOC.read_text()
        for t in mcp_server.TOOLS:
            self.assertIn(f"## {t['name']}", text)
        for word in mcp_server.STATUS_WORDS + mcp_server.RETRY_WORDS + tuple(events.TYPES):
            self.assertIn(f"`{word}`", text, word)
        self.assertEqual(text.count("\n## Safety model"), 1)
        self.assertEqual(len([ln for ln in text.split("## Safety model")[1].splitlines() if ln[:2] in
                              ("1.", "2.", "3.", "4.", "5.")]), 5)


if __name__ == "__main__":
    if "--write" in sys.argv:
        DOC.write_text(mcp_server.tool_reference_markdown())
        print("wrote", DOC)
    else:
        unittest.main()
