"""Tests for scripts/check_release_body.py.

python3 -m unittest scripts/test_check_release_body.py

The tests of what goreleaser does run the real one and are skipped where
it is not on PATH; ci.yml's release-snapshot job installs it.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_release_body

CONFIG = """\
version: 2

builds:
  - id: flightdeck
    main: ./cmd/flightdeck

changelog:
  # Read by goreleaser's changelog step.
  disable: false

release:
  github:
    owner: flightdeckhq
    name: flightdeck
  name_template: "{{ .Tag }}"

brews:
  - name: flightdeck
"""

DISABLED = CONFIG.replace("disable: false", "disable: true")

# A template mark and a variable, which goreleaser must not evaluate, and
# a character of more than one byte.
NOTES = "### Fixed\n\n- `{{ .Tag }}` stays as written \u2014 so does $HOME.\n"


class SectionTest(unittest.TestCase):
    def test_a_section_runs_to_the_next_top_level_key(self) -> None:
        self.assertEqual(
            check_release_body.top_level_section(CONFIG, "changelog"),
            "changelog:\n  # Read by goreleaser's changelog step.\n  disable: false\n\n",
        )

    def test_a_missing_section_is_empty(self) -> None:
        self.assertEqual(check_release_body.top_level_section(CONFIG, "signs"), "")

    def test_the_repository_config_has_both_sections(self) -> None:
        config = check_release_body.CONFIG.read_text(encoding="utf-8")
        for key in check_release_body.BODY_SECTIONS:
            with self.subTest(key=key):
                self.assertTrue(check_release_body.top_level_section(config, key))


class ProblemTest(unittest.TestCase):
    def test_the_notes_as_the_body_are_fine(self) -> None:
        self.assertIsNone(check_release_body.problem(CONFIG, NOTES, NOTES))

    def test_an_empty_body_is_a_problem(self) -> None:
        for body in ("", "\n"):
            with self.subTest(body=body):
                found = check_release_body.problem(CONFIG, NOTES, body)
                self.assertIn("empty", found or "")

    def test_a_body_with_a_commit_list_added_is_a_problem(self) -> None:
        body = NOTES + "\n## Changelog\n* abc1234 fix: something\n"
        found = check_release_body.problem(CONFIG, NOTES, body)
        self.assertIn("differs", found or "")

    def test_a_header_or_a_footer_is_a_problem(self) -> None:
        for key in ("header", "footer"):
            with self.subTest(key=key):
                config = CONFIG.replace("release:\n", f"release:\n  {key}: Hello\n")
                found = check_release_body.problem(config, NOTES, NOTES)
                self.assertIn("header or a footer", found or "")

    def test_notes_that_goreleaser_would_cut_are_a_problem(self) -> None:
        # The newline goreleaser adds counts towards the limit.
        fits = "a" * (check_release_body.MAX_BODY_BYTES - 1)
        self.assertIsNone(check_release_body.problem(CONFIG, fits, fits))
        found = check_release_body.problem(CONFIG, fits + "a", fits + "a")
        self.assertIn("cuts", found or "")


@unittest.skipUnless(shutil.which("goreleaser"), "goreleaser is not on PATH")
class GoreleaserTest(unittest.TestCase):
    def body(self, config: str) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            notes_file = Path(tmp) / "notes.md"
            notes_file.write_text(NOTES, encoding="utf-8")
            # A tag that does not exist yet, as on a release pull request.
            return check_release_body.body_from_goreleaser(config, "v999.0.0", notes_file)

    def test_the_notes_file_is_the_body(self) -> None:
        self.assertEqual(self.body(CONFIG), NOTES)

    def test_a_disabled_changelog_step_leaves_the_body_empty(self) -> None:
        # The fault the check is for: goreleaser succeeds without the notes.
        self.assertEqual(self.body(DISABLED), "")


if __name__ == "__main__":
    unittest.main()
