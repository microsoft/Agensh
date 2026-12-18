"""Unit tests for core/board-service pure-Python logic."""

import os
import sys
import unittest

BOARD_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "core", "board-service"))
if BOARD_DIR not in sys.path:
    sys.path.insert(0, BOARD_DIR)

import gquery  # noqa: E402
import verifier  # noqa: E402


class TestGquery(unittest.TestCase):
    def test_precedence_and_grouping(self):
        ast = gquery.parse("foo | bar & baz")
        self.assertEqual(ast, ("or", [("term", "foo"), ("and", [("term", "bar"), ("term", "baz")])]))

        grouped = gquery.parse("(foo | bar) & baz")
        self.assertEqual(grouped, ("and", [("or", [("term", "foo"), ("term", "bar")]), ("term", "baz")]))

    def test_escaped_operators_stay_literal(self):
        ast = gquery.parse(r"a\&b | c\|d")
        self.assertEqual(ast, ("or", [("term", "a&b"), ("term", "c|d")]))

    def test_compile_sql_parameterizes_terms(self):
        ast = gquery.parse("alpha & (beta | gamma)")
        sql, params = gquery.compile_sql(ast, lambda s: f"%{s}%")
        self.assertEqual(
            sql,
            "(content LIKE %s ESCAPE '\\\\' AND (content LIKE %s ESCAPE '\\\\' OR content LIKE %s ESCAPE '\\\\'))",
        )
        self.assertEqual(params, ["%alpha%", "%beta%", "%gamma%"])

    def test_spaces_inside_term_remain_literal(self):
        self.assertEqual(gquery.parse("foo bar"), ("term", "foo bar"))

    def test_rejects_invalid_queries_and_excessive_nesting(self):
        for bad in ("", "()", "(foo", "foo)", "& foo", "foo |", "foo (bar)"):
            with self.assertRaises(gquery.QueryError, msg=f"expected QueryError for {bad!r}"):
                gquery.parse(bad)

        too_deep = "(" * (gquery.MAX_DEPTH + 1) + "x" + ")" * (gquery.MAX_DEPTH + 1)
        with self.assertRaises(gquery.QueryError):
            gquery.parse(too_deep)

    def test_parse_type_list(self):
        valid = {"FACT", "FAIL", "OBSERVED"}
        self.assertEqual(gquery.parse_type_list("fail|fact, FAIL", valid), ["FAIL", "FACT"])
        with self.assertRaises(gquery.QueryError):
            gquery.parse_type_list("(FAIL)", valid)
        with self.assertRaises(gquery.QueryError):
            gquery.parse_type_list("UNKNOWN", valid)


class TestVerifier(unittest.TestCase):
    def test_accepts_valid_fact_and_truncates_to_cap(self):
        note, status = verifier.verify_note({"type": "fact", "content": "  " + ("x" * 150)})
        self.assertEqual(status, "ok:1/1")
        self.assertEqual(note["type"], "FACT")
        self.assertEqual(len(note["content"]), 100)

    def test_rejects_missing_or_placeholder_evidence_on_patch_summary(self):
        note, status = verifier.verify_note({
            "type": "PATCH_SUMMARY",
            "content": "task=fix bug | files=a.py",
        })
        self.assertIsNone(note)
        self.assertEqual(status, "ok:0/1,ps_invalid_ev=1")

        for placeholder in ("TBD", "pending", "unverified", "looks right"):
            note, status = verifier.verify_note({
                "type": "PATCH_SUMMARY",
                "content": f"task=fix | evidence={placeholder}",
            })
            self.assertIsNone(note)
            self.assertEqual(status, "ok:0/1,ps_invalid_ev=1")

    def test_accepts_concrete_evidence_on_patch_summary_and_suggestion(self):
        note, status = verifier.verify_note({
            "type": "PATCH_SUMMARY",
            "content": "task=fix | evidence=pytest tests/test_proxy.py passed (12/12)",
        })
        self.assertEqual(status, "ok:1/1")
        self.assertEqual(note["type"], "PATCH_SUMMARY")

        note2, status2 = verifier.verify_note({
            "type": "SUGGESTION",
            "content": "change=cache handle | evidence=measured 2x throughput",
        })
        self.assertEqual(status2, "ok:1/1")
        self.assertEqual(note2["type"], "SUGGESTION")


if __name__ == "__main__":
    unittest.main()
