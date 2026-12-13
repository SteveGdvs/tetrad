"""Checks on the page the server ships.

The interface is one file, and the only thing worth guarding here is what a
rewrite tends to lose: the editor box is sized from the file it holds, so a
fixed height in the stylesheet or a mount point that forgets to fit it is a
regression someone would otherwise only notice with a long unit file open.
"""

import re
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "tetrad" / "web" / "index.html"


class EditorSizingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")

    def rule(self, selector):
        """The declarations inside one CSS rule, as one string."""
        match = re.search(re.escape(selector) + r"\s*\{(.*?)\}", self.html, re.S)
        assert match is not None, f"no rule for {selector}"
        return match.group(1)

    def test_the_editor_wrapper_has_no_fixed_height(self):
        body = self.rule(".editor-wrap")
        self.assertIsNone(re.search(r"(?<!-)height:\s*\d+px", body),
                          "a fixed height hides part of a long file")
        self.assertNotIn("resize: vertical", body,
                         "the box sizes itself; there is nothing to drag")

    def test_the_textarea_is_still_shareable_with_the_gutter(self):
        body = self.rule("textarea#editor, textarea#b-editor, textarea#pr-editor")
        self.assertIn("line-height: 19px", body,
                      "the gutter counts lines at 19px, so the two must agree")

    def test_every_editor_is_sized_after_it_is_filled(self):
        for where, call in (
            ("unit edit", "S.dirty = true; sync(); fitEditor(ta);"),
            ("edit all", "S.dirty = true;\n    sync();\n    fitEditor(ta);"),
            ("new unit", "S.dirty = false;\n    syncGutter();\n    fitEditor(ta);"),
            ("pod review", '$("#pr-gutter").scrollTop = ta.scrollTop;\n  fitEditor(ta);'),
        ):
            with self.subTest(where):
                self.assertIn(call, self.html)

    def test_a_resized_window_refits_the_open_editor(self):
        self.assertIn("fitAllEditors();", self.html.split("window.addEventListener(\"resize\"")[1])


if __name__ == "__main__":
    unittest.main()
