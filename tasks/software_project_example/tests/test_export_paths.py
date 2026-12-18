"""Tests for the paths the export hook reports in delivery.json. From the repository root:

    python3 -m unittest tasks.software_project_example.tests.test_export_paths

They run the pack's own prepare and export hooks on temporary Git repositories, with local delivery: no Docker,
network or model.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


PACK = 'tasks/software_project_example/skill_pack.py'
PROTECTED = ['docs/owner notes.md', 'docs/plain.md', 'docs/café.md', 'docs/ leading.md']
CHANGED = [*PROTECTED, 'unrelated.md']


class ExportPaths(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.out = Path(directory.name).resolve()
        cls.team = cls.out / 'team'
        cls.env = {'PATH': os.environ['PATH'], 'HOME': str(cls.out), 'GIT_CONFIG_NOSYSTEM': '1',
                   'GIT_ALLOW_PROTOCOL': 'file', 'AGENSH_DELIVERY': 'off'}
        cls.lifecycle('prepare', seed='empty', network='offline', model_route=False)
        cls.run_command('git', 'clone', '-q', (cls.out / '.seed_git').read_text().strip(), str(cls.team))
        (cls.team / 'docs').mkdir()
        for name in CHANGED:
            (cls.team / name).touch()
        cls.run_command('git', '-C', str(cls.team), 'add', '.')
        cls.run_command('git', '-C', str(cls.team), '-c', 'user.name=Fixture', '-c',
                        'user.email=fixture@example.invalid', 'commit', '-qm', 'Add notes')

    @classmethod
    def run_command(cls, *args: str) -> bytes:
        return subprocess.run(args, env=cls.env, check=True, stdout=subprocess.PIPE).stdout

    @classmethod
    def lifecycle(cls, phase: str, **context) -> None:
        context = dict(task_out=str(cls.out), delivery_enabled=False, **context)
        cls.run_command(sys.executable, '-B', '-m', 'skills', 'lifecycle', phase, '--skill-config', PACK,
                        '--context-json', json.dumps(context))

    def reported(self, protected_paths: list[str]) -> list[str]:
        self.lifecycle('export', gitea_url=str(self.team), protected_paths=protected_paths)
        report = json.loads((self.out / 'delivery.json').read_text(encoding='utf-8'))
        self.assertEqual(report['mode'], 'local')
        return report['sensitive_changes']

    def test_delivered_tree_holds_every_changed_file(self) -> None:
        self.reported(PROTECTED)
        listed = self.run_command('git', '-C', str(self.out / '_deliver'), 'ls-files', '-z', 'docs', 'unrelated.md')
        self.assertCountEqual(listed.decode().split('\0'), [*CHANGED, ''])

    def test_exact_rules_report_each_protected_path_once(self) -> None:
        self.assertCountEqual(self.reported(PROTECTED), PROTECTED)

    def test_glob_reports_whole_paths(self) -> None:
        self.assertCountEqual(self.reported(['docs/**']), PROTECTED)

    def test_rule_for_one_file_reports_only_that_file(self) -> None:
        self.assertEqual(self.reported(['docs/owner notes.md']), ['docs/owner notes.md'])

    def test_rule_that_matches_nothing_reports_nothing(self) -> None:
        self.assertEqual(self.reported(['missing/**']), [])


if __name__ == '__main__':
    unittest.main()
