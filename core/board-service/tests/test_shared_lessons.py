import json
import tempfile
import unittest
from pathlib import Path

from shared_lessons import SharedLessons
from unfold import render_index


class SharedLessonsTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_anchor_does_not_imply_agreement(self):
        findings = (
            "src/a.py def parse accepts empty input",
            "src/a.py def parse rejects empty input",
        )
        for first, second in (findings, findings[::-1]):
            with self.subTest(first=first):
                board = SharedLessons("test")
                await board.note(1, "FACT", first, delegation_id=11)
                await board.note(2, "FACT", second, delegation_id=22)
                await board.note(3, "FACT", first, delegation_id=33)

                entries = await board.read()
                self.assertEqual(
                    [
                        (
                            e["content"],
                            e["_dup"],
                            e["_thread_ids"],
                            e["_delegation_ids"],
                        )
                        for e in entries
                    ],
                    [(first, 2, [1, 3], [11, 33]), (second, 1, [2], [22])],
                )
                rendered = board.format_for_prompt(entries)
                self.assertIn(f"{first} (x2)", rendered)
                self.assertIn(second, rendered)
                self.assertEqual(len(await board.read_all()), 3)

    async def test_kind_and_whitespace_inside_a_literal_matter(self):
        board = SharedLessons("test")
        notes = [
            ("FACT", 'delimiter is "a b"'),
            ("FACT", 'delimiter is "a  b"'),
            ("OBSERVED", 'delimiter is "a b"'),
        ]
        for thread, (kind, text) in enumerate(notes, 1):
            await board.note(thread, kind, text)
        self.assertEqual([(e["type"], e["content"]) for e in await board.read()], notes)

    async def test_equal_gists_keep_every_detail_label(self):
        board = SharedLessons("test")
        for gid, has_detail in enumerate((False, True, True, False), 1):
            entry = board.prepare(gid, "FAIL", "reproduced on empty input")
            entry["_label"] = f"G{gid}"
            entry["_has_detail"] = has_detail
            await board.admit(entry)

        entries = await board.read()
        self.assertEqual([e["_thread_ids"] for e in entries], [[1, 4], [2], [3]])
        index = render_index(entries)
        self.assertIn("G2  FAIL", index)
        self.assertIn("G3  FAIL", index)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lifecycle.jsonl"
            await board.write_lifecycle_summary(path)
            rows = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
            ]
        self.assertEqual([r["written_count"] for r in rows[:-1]], [2, 1, 1])
        self.assertEqual([r["render_count"] for r in rows[:-1]], [1, 1, 1])
        self.assertEqual(rows[-1]["unique_total"], 3)
