"""Tests for the paths the software project example reports from Git. From any directory:

    python3 -m unittest tasks.software_project_example.tests.test_export_paths

They run the pack's own prepare, export and sync hooks on temporary Git repositories, with local delivery: no
Docker, network or model.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tasks.software_project_example.skill_pack import _changed_paths


ROOT = Path(__file__).resolve().parents[3]
PACK = 'tasks/software_project_example/skill_pack.py'
# The last one sorts after unrelated.md, so a rule has to match the final name Git lists too.
PROTECTED = ['docs/owner notes.md', 'docs/plain.md', 'docs/café.md', 'docs/ leading.md', 'zz last.md']
CHANGED = [*PROTECTED, 'unrelated.md']


class GitFixture(unittest.TestCase):
    """A temporary output directory and an environment that shuts out the user's Git configuration."""

    @classmethod
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.out = Path(directory.name).resolve()
        cls.team = cls.out / 'team'
        cls.env = {'PATH': os.environ['PATH'], 'HOME': str(cls.out), 'GIT_CONFIG_NOSYSTEM': '1',
                   'GIT_ALLOW_PROTOCOL': 'file', 'AGENSH_DELIVERY': 'off',
                   'GIT_AUTHOR_NAME': 'Fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.invalid',
                   'GIT_COMMITTER_NAME': 'Fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.invalid'}

    @classmethod
    def run_command(cls, *args: str) -> bytes:
        """Run a command from the repository root in the fixture's environment and return what it printed."""
        return subprocess.run(args, cwd=ROOT, env=cls.env, check=True, stdout=subprocess.PIPE).stdout

    @classmethod
    def lifecycle(cls, phase: str, **context) -> None:
        """Run one of the pack's lifecycle hooks on the fixture's output directory."""
        context = dict(task_out=str(cls.out), network='offline', model_route=False, **context)
        cls.run_command(sys.executable, '-B', '-m', 'skills', 'lifecycle', phase, '--skill-config', PACK,
                        '--context-json', json.dumps(context))

    @classmethod
    def commit(cls, repo: Path, names: list[str], text: str) -> None:
        """Write the text to each named file in the repository and commit them."""
        for name in names:
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text(text, encoding='utf-8')
        cls.run_command('git', '-C', str(repo), 'add', '.')
        cls.run_command('git', '-C', str(repo), 'commit', '-qm', text)

    @classmethod
    def clone_team(cls) -> None:
        """Clone the prepared seed as the team's repository."""
        cls.run_command('git', 'clone', '-q', (cls.out / '.seed_git').read_text().strip(), str(cls.team))


class ExportPaths(GitFixture):
    """One prepared project and one team commit; each test exports it under different protected paths."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.lifecycle('prepare', seed='empty', delivery_enabled=False)
        cls.clone_team()
        cls.commit(cls.team, CHANGED, 'Add notes')

    def reported(self, protected_paths: list[str]) -> list[str]:
        """Export with these protected paths and return the report's sensitive_changes."""
        self.lifecycle('export', gitea_url=str(self.team), protected_paths=protected_paths, delivery_enabled=False)
        report = json.loads((self.out / 'delivery.json').read_text(encoding='utf-8'))
        self.assertEqual(report['mode'], 'local')
        return report['sensitive_changes']

    def test_fixture_delivers_every_changed_file(self) -> None:
        self.reported(PROTECTED)
        listed = self.run_command('git', '-C', str(self.out / '_deliver'), 'ls-files', '-z', *CHANGED)
        self.assertCountEqual(listed.decode().split('\0'), [*CHANGED, ''])

    def test_exact_rules_report_each_protected_path_once(self) -> None:
        self.assertCountEqual(self.reported(PROTECTED), PROTECTED)

    def test_glob_reports_whole_paths(self) -> None:
        self.assertCountEqual(self.reported(['docs/**', 'zz*']), PROTECTED)

    def test_rule_for_one_file_reports_only_that_file(self) -> None:
        self.assertEqual(self.reported(['docs/owner notes.md']), ['docs/owner notes.md'])

    def test_rule_that_matches_nothing_reports_nothing(self) -> None:
        self.assertEqual(self.reported(['missing/**']), [])


class SyncConflict(GitFixture):
    """An upstream and a team that changed the same files, so the sync's merge conflicts."""

    NAMES = ['docs/owner notes.md', 'docs/café.md']

    def test_conflict_lists_whole_paths(self) -> None:
        upstream = self.out / 'upstream'
        self.run_command('git', 'init', '-q', '--initial-branch=main', str(upstream))
        self.commit(upstream, self.NAMES, 'base')
        self.lifecycle('prepare', upstream=str(upstream))
        self.clone_team()
        self.commit(self.team, self.NAMES, 'team')
        self.commit(upstream, self.NAMES, 'upstream')
        self.lifecycle('sync', upstream=str(upstream), gitea_url=str(self.team))
        last = json.loads((self.out / 'sync.json').read_text(encoding='utf-8'))['last']
        self.assertEqual(last['result'], 'conflict')
        self.assertCountEqual(last['files'], self.NAMES)


class NameThatIsNotUtf8(GitFixture):
    def test_name_is_returned_whole_and_can_be_written_as_utf8(self) -> None:
        repo = self.out / 'repo'
        self.run_command('git', 'init', '-q', '--initial-branch=main', str(repo))
        self.commit(repo, ['plain.md'], 'base')
        try:
            (repo / os.fsdecode(b'bad\xff name.md')).touch()
        except OSError:
            self.skipTest('this file system refuses a name that is not UTF-8')
        self.run_command('git', '-C', str(repo), 'add', '.')
        self.assertEqual(_changed_paths('--cached', cwd=repo), ['bad\\xff name.md'])
        _changed_paths('--cached', cwd=repo)[0].encode('utf-8')


if __name__ == '__main__':
    unittest.main()
