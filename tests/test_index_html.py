"""The web page's own references hold together: ids are unique, every help button and link
points at a section that exists, and every element the script looks up by id is there."""
import collections
import re
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text()
MARKUP, _, SCRIPT = PAGE.partition("<script>")
IDS = re.findall(r'\sid="([^"$]+)"', PAGE)            # markup and script templates
ID_SET = set(IDS)


class PageReferences(unittest.TestCase):
    def test_ids_are_unique(self):
        dup = [i for i, n in collections.Counter(re.findall(r'\sid="([^"$]+)"', MARKUP)).items() if n > 1]
        self.assertEqual(dup, [])

    def test_help_buttons_and_links_have_a_section(self):
        targets = set(re.findall(r'data-help="([^"]+)"', PAGE)) | set(re.findall(r'href="#help/([^"]+)"', PAGE))
        self.assertTrue(targets)
        self.assertEqual(sorted(t for t in targets if t not in ID_SET), [])

    def test_jump_targets_exist(self):
        targets = set(re.findall(r'data-target="([\w-]+)"', PAGE))
        self.assertEqual(sorted(t for t in targets if t not in ID_SET), [])

    def test_script_lookups_find_an_element(self):
        refs = set(re.findall(r'\$\("#([A-Za-z][\w-]*)"\)', SCRIPT)) | set(re.findall(r'getElementById\("([\w-]+)"\)', SCRIPT))
        self.assertGreater(len(refs), 50)
        self.assertEqual(sorted(r for r in refs if r not in ID_SET), [])

    def test_menu_pages_have_a_panel(self):
        tabs = set(re.findall(r'data-tab="(\w+)"', MARKUP))
        panels = set(re.findall(r'data-panel="(\w+)"', MARKUP))
        self.assertEqual(tabs - panels, set())

    def test_no_native_dialogs(self):
        code = re.sub(r"^\s*//.*$", "", SCRIPT, flags=re.M)      # not the comments that mention them
        self.assertIsNone(re.search(r"(?<![\w.])(alert|confirm|prompt)\(", code))


if __name__ == "__main__":
    unittest.main()
