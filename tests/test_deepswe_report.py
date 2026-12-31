"""DeepSWE reports over local attempts, without a team or a grader."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tasks.deepswe import report  # noqa: E402
from tasks.tbscience import runner as terminal_bench  # noqa: E402


class DeepSWEReportTest(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def attempt(self, trial, skills=None, workers=4, state='exported', reward=1, config=None, task='task',
                max_tokens=None):
        directory = self.out / Path(task).name / f'n{workers}' / f'trial-{trial}'
        directory.mkdir(parents=True)
        usage = dict(calls=1, input_tokens=1_000_000, output_tokens=100_000, cached_input_tokens=100_000,
                     cache_creation_input_tokens=100_000)
        attempt = dict(task=task, workers=workers, trial=trial, state=state, usage=usage,
                       started='2026-01-01T00:00:00', ended=f'2026-01-01T00:{trial:02d}:00')
        (directory / 'attempt.json').write_text(json.dumps(attempt))
        if reward is not None:
            (directory / 'evaluation.json').write_text(json.dumps(dict(status='graded', reward=reward)))
        if skills is not None:
            run = dict(skills=skills, max_tokens=max_tokens,
                       skill_config='/run/agensh/skill_config.py' if config is not None else None)
            (directory / 'run.json').write_text(json.dumps(run))
        if config is not None:
            (directory / 'skill_config.py').write_bytes(config)
        return directory

    def test_matching_requests_ignore_spelling_order_and_duplicates(self):
        self.attempt(1, ['tester,deadline'])
        self.attempt(2, ['deadline', 'tester', 'tester'])
        self.attempt(3, [' tester\tdeadline '])
        summary = report.summarize(self.out)
        self.assertEqual(summary['attempts'][0]['requested_skills'], ['deadline', 'tester'])
        condition = summary['conditions'][0]
        self.assertEqual(condition['skill_selections'], {'deadline, tester': 3})
        self.assertIs(condition['mixed_skills'], False)
        table = report.markdown(summary)
        self.assertIn('| deadline, tester |', table)
        self.assertNotIn('mixed', table)

    def test_max_tokens_requests_token_budget_once(self):
        self.attempt(1, [])
        self.attempt(2, [], max_tokens=0)
        self.attempt(3, [], max_tokens=10000)
        self.attempt(1, [], workers=8, max_tokens=10000)
        self.attempt(2, ['token_budget'], workers=8, max_tokens=10000)
        summary = report.summarize(self.out)
        self.assertEqual([item['requested_skills'] for item in summary['attempts']],
                         [[], [], ['token_budget'], ['token_budget'], ['token_budget']])
        mixed, limited = summary['conditions']
        self.assertIs(mixed['mixed_skills'], True)
        self.assertIs(limited['mixed_skills'], False)

    def test_main_reports_mixed_requests_in_json_and_markdown(self):
        self.attempt(1, ['tester'])
        self.attempt(2, [])
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(report.main([str(self.out)]), 0)
        summary = json.loads((self.out / 'summary.json').read_text())
        self.assertEqual(summary, report.summarize(self.out))
        condition = summary['conditions'][0]
        self.assertIs(condition['mixed_skills'], True)
        self.assertNotIn('requested_skills', condition)
        self.assertEqual(list(condition['skill_selections'].items()), [('none', 1), ('tester', 1)])
        table = output.getvalue()
        self.assertEqual(table, report.markdown(summary))
        self.assertIn('| Output tokens (M) | Requested skills |\n', table)
        self.assertIn('|:---|\n', table)
        self.assertIn('| mixed: none (1); tester (1) |\n', table)
        self.assertIn('; requested skills: tester [task/n4/trial-1]', table)
        self.assertIn('; requested skills: none [task/n4/trial-2]', table)

    def test_terminal_bench_keeps_its_task_table_and_submission_unit(self):
        self.attempt(1, [], task='terminal-bench/some-task')
        self.attempt(2, ['tester'], reward=0, task='terminal-bench/some-task')
        with redirect_stdout(io.StringIO()) as output:
            terminal_bench.report(self.out, None)
        tasks, teams = output.getvalue().split('\n\n', 1)
        self.assertEqual(tasks, '| Task | 4 agents |\n|---|---|\n| some-task | pass fail 0.0 h |')
        self.assertIn('| mixed: none (1); tester (1) |\n', teams)
        summary = json.loads((self.out / 'summary.json').read_text())
        self.assertIs(summary['conditions'][0]['mixed_skills'], True)
        self.assertEqual(summary['submission_unit'], 'the graded outputs on main, one submission per team')

    def test_literal_none_differs_from_an_empty_request(self):
        self.attempt(1, ['none'])
        self.attempt(2, [])
        summary = report.summarize(self.out)
        self.assertIs(summary['conditions'][0]['mixed_skills'], True)
        self.assertIn('| mixed: none (2) |', report.markdown(summary))

    def test_missing_record_is_only_uncertain_with_another_attempt(self):
        self.attempt(1)
        summary = report.summarize(self.out)
        self.assertIs(summary['conditions'][0]['mixed_skills'], False)
        self.assertIn('| not recorded |', report.markdown(summary))
        self.attempt(2)
        summary = report.summarize(self.out)
        self.assertIsNone(summary['conditions'][0]['mixed_skills'])
        self.assertIn('| possibly mixed: not recorded (2) |', report.markdown(summary))

    def test_missing_is_not_none_and_does_not_hide_a_known_mix(self):
        self.attempt(1)
        self.attempt(2, [])
        summary = report.summarize(self.out)
        self.assertEqual([item['requested_skills'] for item in summary['attempts']], [None, []])
        self.assertIsNone(summary['conditions'][0]['mixed_skills'])
        table = report.markdown(summary)
        self.assertIn('| possibly mixed: none (1); not recorded (1) |', table)
        self.assertIn('; requested skills: not recorded [task/n4/trial-1]', table)
        self.attempt(3, ['tester'])
        self.attempt(4)
        summary = report.summarize(self.out)
        self.assertIs(summary['conditions'][0]['mixed_skills'], True)
        self.assertIn('| mixed: none (1); not recorded (2); tester (1) |', report.markdown(summary))

    def test_bad_records_are_unknown(self):
        records = ['{', '[]', '{}', '{"skills": null}', '{"skills": "tester"}', '{"skills": ["tester", 1]}']
        for trial, record in enumerate(records, 1):
            (self.attempt(trial) / 'run.json').write_text(record)
        summary = report.summarize(self.out)
        self.assertTrue(all(item['requested_skills'] is None for item in summary['attempts']))
        self.assertEqual(summary['conditions'][0]['skill_selections'], {'not recorded': len(records)})
        self.assertIsNone(summary['conditions'][0]['mixed_skills'])
        self.assertIn(f'| possibly mixed: not recorded ({len(records)}) |', report.markdown(summary))

    def test_skill_config_compares_contents(self):
        self.attempt(1, ['tester'], config=b'abc')
        self.attempt(2, ['tester'], config=b'abc')
        summary = report.summarize(self.out)
        self.assertEqual(summary['attempts'][0]['skill_config'], 'ba7816bf')
        self.assertEqual(summary['conditions'][0]['skill_selections'], {'tester, skill_config.py@ba7816bf': 2})
        self.assertIs(summary['conditions'][0]['mixed_skills'], False)
        self.attempt(3, ['tester'], config=b'')
        summary = report.summarize(self.out)
        self.assertIs(summary['conditions'][0]['mixed_skills'], True)
        self.assertIn('; requested skills: tester, skill_config.py@e3b0c442 [task/n4/trial-3]', report.markdown(summary))

    def test_config_alone_differs_from_none(self):
        self.attempt(1, [])
        self.attempt(2, [], config=b'abc')
        summary = report.summarize(self.out)
        self.assertIsNone(summary['attempts'][0]['skill_config'])
        self.assertIs(summary['conditions'][0]['mixed_skills'], True)
        self.assertEqual(summary['conditions'][0]['skill_selections'], {'none': 1, 'skill_config.py@ba7816bf': 1})

    def test_missing_config_copies_keep_known_names(self):
        for trial, name in enumerate(('tester', 'deadline'), 1):
            (self.attempt(trial, [name], config=b'abc') / 'skill_config.py').unlink()
        summary = report.summarize(self.out)
        self.assertEqual([item['requested_skills'] for item in summary['attempts']], [['tester'], ['deadline']])
        self.assertEqual(summary['attempts'][0]['skill_config'], 'unknown')
        self.assertIs(summary['conditions'][0]['mixed_skills'], True)
        table = report.markdown(summary)
        self.assertIn('; requested skills: tester, skill_config.py@unknown [task/n4/trial-1]', table)
        self.assertIn('; requested skills: deadline, skill_config.py@unknown [task/n4/trial-2]', table)

    def test_missing_config_may_match_another_file_but_not_the_default(self):
        (self.attempt(1, ['tester'], config=b'abc') / 'skill_config.py').unlink()
        other = self.attempt(2, ['tester'], config=b'abc')
        self.assertIsNone(report.summarize(self.out)['conditions'][0]['mixed_skills'])
        (other / 'skill_config.py').unlink()
        summary = report.summarize(self.out)
        self.assertIsNone(summary['conditions'][0]['mixed_skills'])
        self.assertIn('| possibly mixed: tester, skill_config.py@unknown (2) |', report.markdown(summary))
        (other / 'run.json').write_text('{"skills": ["tester"], "skill_config": null}')
        self.assertIs(report.summarize(self.out)['conditions'][0]['mixed_skills'], True)

    def test_team_sizes_are_compared_separately(self):
        self.attempt(1, [], workers=1)
        self.attempt(1, ['tester'], workers=4)
        summary = report.summarize(self.out)
        self.assertEqual([row['mixed_skills'] for row in summary['conditions']], [False, False])
        self.assertNotIn('mixed', report.markdown(summary))

    def test_failed_and_ungraded_attempts_count_for_the_mix_but_not_as_results(self):
        self.attempt(1, ['tester'], state='failed')
        self.attempt(2, [], reward=None)
        summary = report.summarize(self.out)
        row = summary['conditions'][0]
        self.assertIs(row['mixed_skills'], True)
        self.assertEqual(row['skill_selections'], {'none': 1, 'tester': 1})
        self.assertEqual((row['failed'], row['ungraded'], row['graded']), (1, 1, 0))
        self.assertEqual([item['reward'] for item in summary['attempts']], [None, None])

    def test_scores_and_existing_table_cells_do_not_depend_on_requests(self):
        trials = [self.attempt(1, workers=1), self.attempt(2, workers=1, reward=0),
                  self.attempt(1, state='failed'), self.attempt(2, reward=None)]
        prices = report.parse_prices('input=5,cached_input=1,cache_write=6,output=3')
        old_table = [
            '| Agents | Resolved / graded | Ungraded | Failed | Accuracy (%) | Latency (min) | Input tokens (M) '
            '| Output tokens (M) | Cost / submission |',
            '|---:|---:|---:|---:|---:|---:|---:|---:|---:|',
            '| 1 | 1 / 2 | 0 | 0 | 50.00 ± 70.71 | 1.50 ± 0.71 | 1.00 ± 0.00 | 0.100 ± 0.000 | $5.00 ± 0.00 |',
            '| 4 | 0 / 0 | 1 | 1 | unknown | 1.50 ± 0.71 | 1.00 ± 0.00 | 0.100 ± 0.000 | $5.00 ± 0.00 |',
        ]

        def scores():
            summary = report.summarize(self.out, prices)
            table = report.markdown(summary).split('\n\n')[0].splitlines()
            self.assertEqual([line.rsplit('|', 2)[0] + '|' for line in table], old_table)
            for item in summary['attempts']:
                del item['requested_skills'], item['skill_config']
            for row in summary['conditions']:
                del row['skill_selections'], row['mixed_skills']
            return summary

        missing = scores()
        self.assertEqual(missing['conditions'][0]['pass_at'], {'1': 0.5, '2': 1, '4': None, '5': None, '8': None})
        for trial in trials:
            (trial / 'run.json').write_text('{"skills": []}')
        self.assertEqual(scores(), missing)
        for trial in trials[1::2]:
            (trial / 'run.json').write_text('{"skills": ["tester"]}')
        self.assertEqual(scores(), missing)
