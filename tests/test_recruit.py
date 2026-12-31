"""A worker asks for a teammate on the board, and one more worker joins the team (skills/library/recruit.py)."""

import asyncio
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from agensh.changes import Changes
from agensh.cli import DEFAULT_PACK, pack_setup
from agensh.paths import CORE
from agensh.run import Run, slot_names
from agensh.supervisor import Supervisor
from agensh.team import Slot, Team
from agensh.util import Failure, load_module, now_ms, write_json
from skills import NativeHost, RunConfig, Runtime, SkillConfig, SkillContext, SkillError
from skills import register_recruit
from skills.infra.host import Host

run_control = load_module("run_control", CORE / "common/run_control.py")


def board_service():
    """The board's own code. What serves it over HTTP is left out: this Python need not have it installed."""

    class Model:
        def __init__(self, **values):
            self.__dict__.update(values)

    def route(*_, **__):
        return lambda function: function

    app = SimpleNamespace(get=route, post=route, middleware=route, on_event=route)
    fastapi = SimpleNamespace(
        FastAPI=lambda **_: app,
        Header=lambda default, **_: default,
        Query=lambda default, **_: default,
        HTTPException=type("HTTPException", (Exception,), {}),
        Request=None,
    )
    stubs = {
        "fastapi": fastapi,
        "fastapi.responses": SimpleNamespace(JSONResponse=None),
        "pydantic": SimpleNamespace(BaseModel=Model, Field=lambda default=None, **_: default),
    }
    with (
        patch.dict("sys.modules", stubs),
        patch.dict("os.environ", AGENSH_DB_PATH="", BOARD_EDITS="true"),
        patch.object(sys, "path", [str(CORE / "board-service"), *sys.path]),
    ):
        return load_module("board_service", CORE / "board-service/main.py")


class FakeHost(Host):
    """The team's real board, and a launcher that adds a worker unless it has a reason not to."""

    def __init__(self, directory):
        self.board = board_service()
        self.board.STATE.store = self.board.Store(directory / "board.sqlite")
        self.refusal, self.added, self.said = None, [], []
        self.board_takes_nothing = False
        self.board_is_away = 0  # for so many reads
        self.most_read = 1 << 24  # bytes, as the real host has it

    def now(self):
        return 0.0

    def slots(self):
        return slot_names("demo", 2)

    def read_board_entries(self, *, after, limit):
        if self.board_is_away:
            self.board_is_away -= 1
            raise SkillError("the board did not list its entries (HTTP 503)")
        answer = asyncio.run(self.board.get_system_entries("main", after, limit, "secret"))
        answer = json.dumps(answer)
        if len(answer) > self.most_read:
            raise SkillError("the board did not list its entries (HTTP 0)")
        return json.loads(answer)["entries"]

    def add_worker(self, kickoff, limit, once):
        if self.refusal:
            raise SkillError(self.refusal)
        self.added.append(SimpleNamespace(kickoff=kickoff, limit=limit, once=once))
        return "demo-worker3"

    def post_board(self, text, headline, **_):
        if self.board_takes_nothing:
            raise SkillError("the board did not take the note")
        self.said.append(headline)


class Notes(TestCase):
    """The skill: which notes bring in a worker, and what is said to whom."""

    def setUp(self):
        self.enterContext(patch.dict("os.environ", SECRET_SERVICE_INTERNAL_AUTH="secret"))
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.host = FakeHost(self.directory)
        self.addCleanup(self.host.board.STATE.store.close)
        self.start(now_ms())

    def start(self, began):
        """The skills' process, which goes on from what it has saved."""
        config = SkillConfig()
        register_recruit(config, max_workers=4)
        run = RunConfig(directory=self.directory, harness="claude", start_ms=began)
        self.runtime = Runtime(config, self.host, run)

    def write(self, text, by="demo-worker1", detail=None):
        """Put a note on the board; returns its label."""
        board = self.host.board
        note = board.NoteIn(thread_id=by, type="OBSERVED", content=text, detail=detail)
        return self.label(asyncio.run(board.post_note("main", note, "secret")))

    def change(self, label, text, by="demo-worker1"):
        """Change a note; returns the label that it has now."""
        board = self.host.board
        edit = board.EditIn(thread_id=by, label=label, content=text)
        return self.label(asyncio.run(board.post_edit("main", edit, "secret")))

    def label(self, answer):
        self.assertEqual(answer.status, "admitted", answer.reason)
        return answer.label

    def look(self, name="recruit"):
        # Not through the runtime, which logs what a hook raises: a hook that fails brings in nobody, too.
        hook = next(hook for hook in self.runtime.hooks if hook.name == name)
        return hook.fn(SkillContext(self.runtime, hook_name=hook.name))

    def brought_in(self):
        """What the workers that were added are to do."""
        return [worker.kickoff.split("\n\n")[1] for worker in self.host.added]

    def test_a_note_brings_in_one_worker_and_says_what_for(self):
        label = self.write("RECRUIT: the audio encoder")
        self.look()
        self.look()
        (worker,) = self.host.added
        self.assertEqual(worker.limit, 4)
        for part in ("demo-worker1", label, "\n\nthe audio encoder\n", "board_unfold"):
            self.assertIn(part, worker.kickoff)
        self.assertEqual(self.host.said, [])

    def test_a_changed_note_is_the_same_request(self):
        label = self.write("RECRUIT: the encoder")
        self.look()
        label = self.change(label, "RECRUIT: the audio encoder")
        self.look()
        self.change(label, "RECRUIT: the audio encoder, AAC only", by="demo-worker2")
        self.look()
        self.assertEqual(self.brought_in(), ["the encoder"])

    def test_a_note_changed_before_it_is_looked_at_counts_once_as_it_stands(self):
        label = self.change(self.write("The encoder is missing"), "RECRUIT: the encoder")
        label = self.change(label, "RECRUIT: the audio encoder", by="demo-worker2")
        self.look()
        self.assertEqual(self.brought_in(), ["the audio encoder"])
        for part in ("demo-worker2", label):
            self.assertIn(part, self.host.added[0].kickoff)

    def test_a_request_counts_once_when_the_board_shows_it_no_more(self):
        # The board shows its newest 2000 notes, a changed one in its old place: here the newest two.
        shown = self.host.board.SharedLessons.change.__globals__
        with patch.dict(shown, MAX_BOARD_ENTRIES=2):
            asked = self.write("RECRUIT: the audio encoder")
            plain = self.write("The docs are missing")
            self.look()
            asked = self.change(asked, "RECRUIT: the audio encoder, AAC")
            self.write("One more note")
            self.change(asked, "RECRUIT: the audio encoder, AAC only")
            self.change(plain, "RECRUIT: the docs")
            self.write("Another note")
            self.write("And another")
            self.look()
        self.assertEqual(self.brought_in(), ["the audio encoder", "the docs"])

    def test_notes_that_are_too_much_to_be_read_at_once_hold_up_no_request(self):
        self.host.most_read = 2000
        for number in range(3):
            self.write(f"Note {number}", detail="x" * 1000)
        self.write("RECRUIT: the audio encoder")
        self.look()
        self.assertEqual(self.brought_in(), ["the audio encoder"])

    def test_other_notes_bring_in_nobody(self):
        self.write("RECRUIT: said by the harness", by="harness")
        self.write("The old encoder recruits a helper process")
        self.change(self.write("RECRUIT: the encoder"), "Nobody is needed for it")
        board, label = self.host.board, self.write("RECRUIT: the encoder")
        gone = board.DeleteIn(thread_id="demo-worker1", labels=[label])
        self.assertEqual(asyncio.run(board.post_delete("main", gone, "secret"))["deleted"], [label])
        self.look()
        self.assertEqual((self.host.added, self.host.said), ([], []))

    def test_what_was_asked_in_an_earlier_run_is_no_request_even_when_it_is_changed(self):
        asked = self.write("RECRUIT: the video decoder")
        plain = self.write("The encoder is missing")
        time.sleep(0.005)
        self.start(now_ms())
        self.look()
        self.change(asked, "RECRUIT: the video decoder, H.264")
        self.look()
        self.assertEqual(self.host.added, [])
        # A plain note that is made a request now is one.
        self.change(plain, "RECRUIT: the audio encoder")
        self.look()
        self.assertEqual(self.brought_in(), ["the audio encoder"])

    def test_the_board_says_once_why_nobody_comes(self):
        why = "no worker was brought in: the team is full (32 of 32 workers)"
        self.host.refusal = why
        label = self.write("RECRUIT: the audio encoder")
        self.host.board_takes_nothing = True
        with self.assertRaises(SkillError):
            self.look()
        self.host.board_takes_nothing = False
        self.look()
        self.look()
        (said,) = self.host.said
        self.assertEqual(said, f"{label}: {why}. The work is open to anyone.")
        self.assertLessEqual(len(said) + len("G1234567") - len(label), self.host.board.MAX_CONTENT_CHARS)

    def test_a_restart_neither_loses_a_request_nor_answers_it_again(self):
        began = self.runtime.run_config.start_ms
        self.write("RECRUIT: the audio encoder")
        self.look()
        self.write("RECRUIT: the docs")
        self.start(began)
        self.look()
        self.assertEqual(self.brought_in(), ["the audio encoder", "the docs"])

    def test_what_is_asked_again_after_a_restart_is_known_by_the_same_name(self):
        began = self.runtime.run_config.start_ms
        label = self.write("RECRUIT: the audio encoder")
        with patch.object(SkillContext, "save_state"):  # the process ends before that
            self.look()
        self.start(began)
        self.change(label, "RECRUIT: the audio encoder, AAC only")
        self.look()
        first, again = self.host.added
        self.assertEqual(first.once, again.once)
        self.write("RECRUIT: the docs")
        self.look()
        self.assertNotEqual(self.host.added[-1].once, first.once)

    def test_what_is_asked_last_keeps_the_run_going(self):
        self.assertFalse(self.look("recruit_last"))
        for number in range(100):  # as many as are read at once
            self.write(f"Note {number}")
        self.write("RECRUIT: the audio encoder")
        self.assertTrue(self.look("recruit_last"))
        self.assertFalse(self.look("recruit_last"))

    def test_the_last_look_waits_for_a_board_that_is_away(self):
        self.write("RECRUIT: the audio encoder")
        with patch("skills.library.recruit.time.sleep") as sleep:
            self.host.board_is_away = 4  # two reads a try
            self.assertTrue(self.look("recruit_last"))
            self.assertEqual(sleep.call_count, 2)
            self.host.board_is_away = 100  # not for ever: the run is to end
            with self.assertRaises(SkillError):
                self.look("recruit_last")


class Selection(TestCase):
    """A run has the skill only when it names it, with a limit."""

    def test_off_by_default(self):
        chosen = pack_setup(DEFAULT_PACK, [], [], [])
        self.assertEqual((chosen.active, chosen.config.render_briefs()), ([], ""))

    def test_a_limit_is_needed(self):
        with self.assertRaisesRegex(Failure, "recruit: the skill would do nothing"):
            pack_setup(DEFAULT_PACK, ["recruit"], [], [])

    def test_the_workers_are_told_the_limit(self):
        chosen = pack_setup(DEFAULT_PACK, ["recruit"], ["recruit_max_workers=8"], [])
        self.assertEqual(chosen.active, ["recruit"])
        self.assertIn("to 8 workers at once", chosen.config.render_briefs())


class Launcher(TestCase):
    """The launcher: whom it adds, asked as the skills ask it."""

    def setUp(self):
        self.enterContext(
            patch.dict("os.environ", AGENSH_HOME=self.enterContext(TemporaryDirectory()))
        )
        self.record = run = Run("demo-1")
        write_json(run.spec_file, dict(task="demo", org="demo", slots=slot_names("demo", 2)))
        run_control.write_control(run.clock_file, now_ms(), 3600)
        self.team = MagicMock(slots={name: Slot(name) for name in run.slots}, members=[])
        self.team.size.return_value = 2
        # The workers of the start are never all woken here, unless a test says so: those that are added wait.
        self.supervisor = supervisor = MagicMock(run=run, team=self.team)
        supervisor.ramp_done, supervisor.stopping = Event(), Event()
        supervisor.stagger.return_value = 0
        self.changes = Changes(supervisor)
        self.addCleanup(self.changes.settle, 5)
        self.addCleanup(supervisor.stopping.set)

    def ask(self, *kickoffs, limit=4, once=None):
        """Ask for a worker for each, all at once; returns the names and the refusals."""
        host = NativeHost.__new__(NativeHost)
        host.config = SimpleNamespace(data=self.record.dir)

        def ask(kickoff):
            try:
                return host.add_worker(kickoff, limit, once or kickoff)
            except SkillError as error:
                return str(error)

        with ThreadPoolExecutor(len(kickoffs)) as pool:
            asked = [pool.submit(ask, kickoff) for kickoff in kickoffs]
            while not all(one.done() for one in asked):
                self.changes.take()
                time.sleep(0.01)
        return sorted(one.result() for one in asked)

    def test_requests_at_once_do_not_pass_the_limit(self):
        full = "no worker was brought in: the team is full (4 of 4 workers)"
        self.assertEqual(
            self.ask("one", "two", "three", "four", "five"),
            ["demo-worker3", "demo-worker4", full, full, full],
        )
        self.assertEqual(self.record.slots, slot_names("demo", 4))
        self.assertEqual(list(self.record.changes.iterdir()), [])

    def test_a_worker_that_left_makes_room(self):
        self.assertIn("is full", *self.ask("one", limit=2))
        self.team.slots["demo-worker1"].closed = True
        self.assertEqual(self.ask("one", limit=2), ["demo-worker3"])

    def test_the_same_request_again_adds_no_other(self):
        # The skills were stopped before they had the answer, and ask again, of a note that was changed meanwhile.
        self.assertEqual(self.ask("one", once="G1"), ["demo-worker3"])
        self.assertEqual(self.ask("one, changed", once="G1"), ["demo-worker3"])
        self.assertEqual(self.record.slots, slot_names("demo", 3))
        self.assertEqual(self.ask("one", once="G2"), ["demo-worker4"])

    def test_nobody_is_added_to_a_run_that_is_ending(self):
        write_json(self.record.stop_file, dict(by="skill", mode="finalize", finished=True))
        self.assertEqual(self.ask("one"), ["no worker was brought in: the run is ending"])
        self.assertEqual(self.record.slots, slot_names("demo", 2))

    def test_nobody_is_added_in_the_last_15_minutes(self):
        run_control.write_control(self.record.clock_file, now_ms(), 14 * 60)
        self.assertEqual(
            self.ask("one"),
            ["no worker was brought in: the run is in its last 15 minutes"],
        )
        self.assertEqual(self.record.slots, slot_names("demo", 2))

    def test_one_that_had_to_wait_is_not_started_in_the_last_15_minutes(self):
        self.ask("You join a team.\n")
        run_control.write_control(self.record.clock_file, now_ms(), 14 * 60)
        self.changes.add(1)  # the user may, at any time
        with patch("agensh.changes.http") as http:
            http.return_value = 200, dict(status="admitted"), {}
            self.supervisor.ramp_done.set()
            self.changes.settle(5)
        self.assertEqual(
            [call.args[0].name for call in self.team.enroll.call_args_list], ["demo-worker4"]
        )
        self.assertIn("demo-worker3 could not", http.call_args.args[2]["content"])

    def test_only_the_newcomer_is_told_what_it_is_for(self):
        self.ask("You join a team.\n")
        team = MagicMock()
        team.kickoff.return_value = "New task. Build it."
        post = team.chat_api.return_value.call
        for name, message in (
            ("demo-worker1", "New task. Build it."),
            ("demo-worker3", "New task. Build it.\n\nYou join a team."),
        ):
            Team.send_kickoff(team, self.team.slots[name], Event())
            self.assertEqual(post.call_args.args[2]["message"], message)

    def test_the_board_says_that_a_worker_asked_for_could_not_be_started(self):
        self.team.enroll.side_effect = Failure("no account")
        self.team.close.side_effect = lambda slot, reason: setattr(slot, "closed", True)
        with patch("agensh.changes.http") as http:
            http.return_value = 200, dict(status="admitted"), {}
            self.changes.add(1)
            self.ask("You join a team.\n")
            self.supervisor.ramp_done.set()
            self.changes.settle(5)
            # Only of the one that a worker asked for, and it takes up no place.
            (note,) = [call.args[2] for call in http.call_args_list]
            self.assertIn("demo-worker4 could not be started", note["content"])
            self.assertEqual(note["detail"], "You join a team.\n")
            self.assertEqual(self.ask("again", limit=3), ["demo-worker5"])
            self.changes.settle(5)

    def test_a_worker_whose_wake_ends_meanwhile_keeps_the_run_going(self):
        gone, new = self.team.slots.values()
        gone.woken, gone.closed, gone.reason = True, True, "no_more_work"

        def under_way():
            new.woken = True
            return False

        supervisor = MagicMock(run=self.record, team=self.team)
        supervisor.spec = {}
        supervisor.signalled = supervisor.ramp_error = supervisor.waits_since = None
        supervisor.changes.under_way = under_way
        self.assertIsNone(Supervisor.look(supervisor))
