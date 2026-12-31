"""Run with python3 -m unittest agensh.test_startup."""

from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from .supervisor import Supervisor
from .team import STARTING_WORKERS, Slot, Team


class StartupTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        run = SimpleNamespace(name='test', task=SimpleNamespace(database=root / 'board.sqlite'),
                              spec=dict(created_ms=0, start_ms=0), acp=root, agents=root, work=root,
                              slots=[str(i) for i in range(STARTING_WORKERS + 1)], request_file=root / 'brief')
        self.supervisor = Supervisor(run)
        self.team = self.supervisor.team = Mock(run=run, environment={}, slots={i: Slot(i) for i in run.slots})
        self.first, *middle, self.next = self.team.slots.values()
        for slot in [self.first, *middle]:
            slot.woken = True
            slot.woken_at = time.monotonic()
        self.supervisor.stopping.wait = Mock(side_effect=AssertionError('unexpected wait'))

    def test_deadline(self):
        def deadline():
            return Team.router_environment(self.team, '0').get('ACP_INIT_TIMEOUT_MS')
        self.assertEqual(deadline(), '120000')
        self.team.environment['ACP_INIT_TIMEOUT_MS'] = '93000'
        self.assertEqual(deadline(), '93000')
        self.team.environment.clear()
        self.team.run.slots.pop()
        self.assertIsNone(deadline())

    def test_first_prompt_releases_one_place(self):
        events = self.team.run.acp / self.first.name / 'events.jsonl'
        events.parent.mkdir()
        events.write_text('{"event":"session.begin"}\n{"event":"session.error"}\n')
        self.supervisor.progress_of(self.first)

        def prompt(_):
            self.supervisor.stopping.wait.side_effect = AssertionError('still waiting after first prompt')
            with events.open('a') as out:
                out.write('{"event":"turn.begin"}\n{"event":"turn.end"}\n')
            self.supervisor.progress_of(self.first)

        self.supervisor.stopping.wait.side_effect = prompt
        self.supervisor.wait_for_startup(self.next)
        self.supervisor.stopping.wait.assert_called_once()

    def test_closed_or_stalled(self):
        self.first.closed = True
        self.supervisor.wait_for_startup(self.next)
        self.first.closed = False
        self.first.woken_at -= 151
        self.supervisor.wait_for_startup(self.next)

    def test_stop_while_waiting(self):
        for slot in self.team.slots.values():
            slot.woken = False

        def wake(slot, stopping):
            slot.woken_at = time.monotonic()
            slot.woken = True

        self.team.wake.side_effect = wake
        self.supervisor.mark_running = Mock()
        self.supervisor.stagger = Mock(return_value=0)
        self.supervisor.stopping.wait.side_effect = lambda seconds: seconds > 0 and self.supervisor.stopping.set()
        self.supervisor.wake_all()
        self.assertEqual(self.team.wake.call_count, STARTING_WORKERS)
        self.assertTrue(self.supervisor.stopping.is_set())
        self.assertFalse(self.next.woken)
        self.assertTrue(self.supervisor.ramp_done.is_set())
        self.assertFalse(self.supervisor.ramp_error)

    def test_remove_while_adding(self):
        self.supervisor.ramp_done.set()
        self.supervisor.changes.waiting.append(self.next)
        self.supervisor.stopping.wait.side_effect = lambda _: setattr(self.next, 'closed', True)
        self.supervisor.changes.wake_added()
        self.team.enroll.assert_not_called()
        self.team.wake.assert_not_called()
