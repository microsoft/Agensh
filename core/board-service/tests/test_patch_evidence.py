# Run with: python3 -m unittest discover -s core/board-service/tests
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared_lessons import SharedLessons  # noqa: E402


def rendered(evidence: str) -> str:
    """The line peers see for a PATCH_SUMMARY with this evidence."""
    board = SharedLessons("t")
    content = f"files=src/a.py | idea=fix empty input | evidence={evidence}"
    entry = asyncio.run(board.note(1, "PATCH_SUMMARY", content))
    return board.format_entry_line(entry)


class PatchEvidenceStatusTest(unittest.TestCase):
    def test_negated_evidence_is_not_marked_verified(self):
        for evidence in (
            "tests do not pass",
            "did not pass; still failing",
            "not confirmed",
            "never verified",
            "cannot be verified offline",
            "tests don't pass yet",
            "doesn’t pass on CI",
            "0 passed, 3 failed",
            "ran it, nothing passed",
            "no tests passed",
            "failed to pass on the reference inputs",
        ):
            with self.subTest(evidence=evidence):
                self.assertNotIn("[status=verified]", rendered(evidence))

    def test_positive_evidence_stays_verified(self):
        for evidence in (
            "all tests pass",
            "12 passed, 0 failed",
            "10 passed",
            "no longer raises KeyError",
            "now returns 0 on empty input",
            "verified against reference on 30 inputs",
            "fixed 3 failing cases, all now pass",
            "3 cases that did not pass before now pass",
            "v1.0 tests pass",
            "exit code 0 all tests passed",
            "no errors confirmed",
            "does not crash now returns 0",
        ):
            with self.subTest(evidence=evidence):
                self.assertIn("[status=verified]", rendered(evidence))


if __name__ == "__main__":
    unittest.main()
