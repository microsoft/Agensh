"""`require_latest_main` of the ci_gate skill: from the option of a run to the merge rule its repository has."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agensh import bootstrap, cli, supervisor  # noqa: E402
from agensh.run import DONE, Run  # noqa: E402
from agensh.util import Failure, read_json  # noqa: E402

GATE = ('--skills', 'ci_gate', '--param', 'main_checks=["make test"]')
PULLS = ('--param', 'pr_checks=["make lint"]')
LATEST = ('--param', 'require_latest_main=true')


class Provisioned(Exception):
    """The launch has come past the repository's rule."""


class Repository:
    """The branch rule of a repository, as Gitea keeps it: a change leaves what it does not name as it was."""

    rule = None

    def call(self, method, path, body=None, **_):
        if method == 'GET':
            return self.rule
        self.rule = dict(self.rule or {}, **body)


class LatestMainTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.home / 'request.md').write_text('Build it.\n')
        self.enterContext(mock.patch.dict(os.environ, HOME=str(self.home), AGENSH_HOME=str(self.home / 'agensh'),
                                          AGENSH_WORKER='', ACP_HARNESS_COMMAND='["true"]'))
        self.enterContext(mock.patch('agensh.run.temporary_base', return_value=self.home / 'tmp'))
        self.repository = Repository()

    def start(self, task, *options):
        """`agensh start`, and its run up to the repository's rule, without the services."""
        args = cli.parser().parse_args(['start', '--harness', 'copilot', '--task', task, '--no-repo', '--no-preflight',
                                        '--request-file', str(self.home / 'request.md'), *options])
        installed = mock.patch.object(cli.paths.Install, 'missing', return_value=[])
        with (installed, mock.patch.object(cli.Gitea, 'renew', return_value=None), mock.patch.object(cli, 'subprocess'),
              mock.patch.object(cli, 'follow_start', return_value=0) as follow):
            cli.cmd_start(args)
        run = Run(follow.call_args.args[0].name)
        with (installed, mock.patch.object(supervisor.Gitea, 'start'),
              mock.patch.object(supervisor.Gitea, 'admin', return_value=dict(username='admin', token='secret')),
              mock.patch.object(supervisor, 'Mattermost', return_value=mock.Mock(record=dict)),
              mock.patch.multiple(bootstrap, provision_gitea=mock.DEFAULT, stop_watching=mock.DEFAULT,
                                  Api=mock.Mock(return_value=self.repository),
                                  provision_mattermost=mock.Mock(side_effect=Provisioned)),
              self.assertRaises(Provisioned)):
            supervisor.Supervisor(run).launch()
        run.set_status(state=DONE)
        return read_json(run.spec_file)

    def test_only_a_run_that_asks_for_it_has_the_rule(self):
        checks = ['agensh/main-health', 'agensh / pr']
        for task, options, latest, required in (
                ('plain', (), False, []), ('gate', (*GATE, *PULLS), False, checks),
                ('latest', (*GATE, *PULLS, *LATEST), True, checks), ('no-gate', (*PULLS, *LATEST), False, [])):
            with self.subTest(task):
                self.repository.rule = None
                self.assertIs(self.start(task, *options)['latest_main'], latest)
                self.assertIs(self.repository.rule['block_on_outdated_branch'], latest)
                self.assertEqual(self.repository.rule['status_check_contexts'], required)
                self.assertIs(self.repository.rule['enable_status_check'], bool(required))

    def test_a_task_that_goes_on_has_the_rule_of_its_last_run(self):
        for number, (options, latest) in enumerate(((LATEST, True), ((), False), (LATEST, True))):
            with self.subTest(run=number):
                again = ('--continue',) if number else ()
                self.assertIs(self.start('demo', *GATE, *PULLS, *options, *again)['continued'], bool(number))
                self.assertIs(self.repository.rule['block_on_outdated_branch'], latest)

    def test_a_run_without_checks_of_its_pull_requests_is_refused(self):
        with self.assertRaisesRegex(Failure, 'require_latest_main needs pr_checks'):
            self.start('refused', *GATE, *LATEST)
        self.assertFalse((cli.paths.home() / 'tasks/refused').exists())

    def test_the_workers_are_told_what_it_asks_of_them(self):
        def brief(*options):
            params = [option for option in (*GATE, *options) if '=' in option]
            return cli.pack_setup(cli.DEFAULT_PACK, ['ci_gate'], params, []).config.render_briefs()
        told = brief(*PULLS, *LATEST)
        self.assertIn('when `main` has moved, the merge is refused (the tool may say only `405 Method Not Allowed`)', told)
        self.assertIn('Merge `main` into your branch and push', told)
        self.assertIn('A scheduled merge (`merge_when_checks_succeed`) waits for this too', told)
        self.assertNotIn('latest `main`', brief(*PULLS))
        self.assertNotIn('latest `main`', brief())


if __name__ == '__main__':
    unittest.main()
