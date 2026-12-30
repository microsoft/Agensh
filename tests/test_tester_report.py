"""What the final tester hook tells the team about the cases it checked."""

from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from skills import Artifact, SkillConfig, register_tester


class TesterReport(TestCase):
    def finish(self, *statuses, check=None):
        config = SkillConfig()
        register_tester(
            config,
            enabled=True,
            reopen_on_fail=True,
            prepare=Mock() if check else None,
            check=check,
        )
        finish = next(hook.fn for hook in config.hooks if hook.name == "tester_last")
        suite = Path(self.enterContext(TemporaryDirectory()))
        cases = {f"demo/{i}": dict(status=status) for i, status in enumerate(statuses)}
        for name, case in cases.items():
            if case["status"] == "FAIL":
                directory = suite / "cases" / name
                directory.mkdir(parents=True)
                (directory / "case.json").write_text(
                    '{"command":"false","grounds":"A failing check"}'
                )

        box = Mock()
        box.run.return_value = dict(code=int("FAIL" in statuses))
        box.read.return_value = json.dumps(dict(cases=cases))
        ctx = Mock(
            now=0,
            remaining=1200,
            event={},
            params=config.params,
            state=config.state_defaults,
            workers=[],
        )
        ctx.state["tester_latest"] = dict(
            number=1, path="release-1", suite=Artifact(suite)
        )
        ctx.repo_head.return_value = "0123456789abcdef"
        ctx.run_config.base = None
        ctx.open_env.return_value = nullcontext(box)
        ctx.reopen_workers.return_value = ["worker1"]
        self.assertEqual(finish(ctx), "FAIL" in statuses)
        ctx.board.assert_called_once()
        return ctx

    def test_case_counts_without_failures(self):
        for statuses, counts in [
            (("INVALID",), "0 checked, 1 invalid"),
            (("SKIPPED",), "0 checked, 1 skipped"),
            (("INVALID", "SKIPPED"), "0 checked, 1 invalid, 1 skipped"),
            (("PASS", "SKIPPED"), "1 passed, 1 skipped"),
            (("PASS", "INVALID", "INVALID"), "1 passed, 2 invalid"),
            (("PASS",), "1 passed"),
        ]:
            with self.subTest(statuses=statuses):
                ctx = self.finish(*statuses)
                ctx.reopen_workers.assert_not_called()
                note = ctx.board.call_args
                self.assertEqual(note.kwargs["kind"], "FACT")
                self.assertIn(counts, note.kwargs["headline"])
                if "INVALID" in statuses or "SKIPPED" in statuses:
                    self.assertNotIn("No case fails", note.args[0])

    def test_failure_still_reopens_work(self):
        ctx = self.finish("PASS", "FAIL", "INVALID", "SKIPPED")
        ctx.reopen_workers.assert_called_once_with()
        note = ctx.board.call_args
        self.assertEqual(note.kwargs["kind"], "FAIL")
        self.assertIn(
            "1 passed, 1 failed, 1 invalid, 1 skipped", note.kwargs["headline"]
        )
        self.assertIn("A failing check", note.args[0])

    def test_custom_check_without_counts(self):
        check = Mock(return_value=dict(failing=False, text="2 of 2 cases pass."))
        ctx = self.finish(check=check)
        ctx.reopen_workers.assert_not_called()
        note = ctx.board.call_args
        self.assertEqual(note.args[0], "2 of 2 cases pass.")
        self.assertEqual(note.kwargs["kind"], "FACT")
        self.assertIn("no case fails", note.kwargs["headline"])
