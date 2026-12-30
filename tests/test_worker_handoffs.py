"""Automatic handoffs when a worker's bridge cannot start another session."""

import os
import subprocess
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

from agensh import bootstrap, changes
from agensh.run import BOARD, Run
from agensh.supervisor import Supervisor
from agensh.team import Team
from agensh.util import write_json


def closed_page(first):
    closed = dict(state="closed", user=dict(login="bob"))
    return 200, [dict(closed, number=n) for n in range(first, first + 50)]


class WorkerHandoffs(TestCase):
    def setUp(self):
        self.home = home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", AGENSH_HOME=home))
        run = Run("test")
        name = "team-worker1"
        spec = dict(task="test", org="team", repository="repo", harness="codex")
        write_json(run.spec_file, dict(spec, slots=[name], acp=str(run.dir / "acp")))
        write_json(run.identities / name / "current.json", dict(username="alice"))

        self.enterContext(patch("agensh.supervisor.base_environment", return_value={}))
        self.enterContext(patch("agensh.supervisor.Gitea"))
        self.enterContext(patch("agensh.team.free_port", return_value=0))
        self.enterContext(patch("agensh.team.time.sleep"))
        self.enterContext(patch("agensh.team.http", self.http))
        self.enterContext(patch("agensh.changes.http", self.http))
        self.released, self.stopped = Event(), Event()
        self.release_status = Mock(return_value=200)
        self.notes = []
        self.supervisor = sup = Supervisor(run)
        self.api = sup.gitea.api
        pull = dict(number=42, state="open", user=dict(login="alice"))
        pull["title"] = "private title"
        pull["html_url"] = "https://gitea.invalid/team/repo/pulls/42"
        self.api.return_value = 200, [pull]
        sup.chat = Mock()
        sup.team = team = Team(run, {}, sup.install, sup.gitea, sup.chat)
        team.board = team.identity = team.skills = Mock()
        team.start_bridge = Mock()
        team.settle_messages = Mock()
        self.slot = team.slots[name]
        self.slot.woken = True
        self.slot.bridge = Mock(started_at=0)
        self.slot.bridge.running.side_effect = lambda: not self.stopped.is_set()
        self.slot.bridge.stop.side_effect = self.stopped.set
        sup.ramp_done.set()
        self.addCleanup(team.settle, 5)
        self.addCleanup(sup.changes.settle, 5)

    def http(self, method, url, body, headers=None, timeout=30):
        if url.endswith(f"/system/board/{BOARD}/release"):
            status = self.release_status(body["agent"])
            if status == 200:
                self.released.set()
            return status, body, {}
        if url.endswith(f"/board/{BOARD}/note"):
            self.notes.append(body)
            return 200, dict(status="admitted"), {}
        return 200, body, {}

    def block(self):
        run = self.supervisor.run
        marker = run.acp / self.slot.name / "blocked.json"
        write_json(marker, dict(reason=f"private error in {run.dir}"))
        outcome = self.supervisor.look()
        self.assertEqual(self.slot.reason, "blocked")
        self.assertTrue(self.released.wait(5), "claim was not released")
        self.release_status.assert_called_with(self.slot.name)
        return outcome

    def settle(self):
        self.supervisor.changes.settle(5)
        self.assertFalse(self.supervisor.changes.under_way())

    def assert_handoff(self):
        self.assertEqual(len(self.notes), 1)
        note = self.notes[0]
        self.assertEqual(note["thread_id"], "harness")
        self.assertEqual(note["type"], "OBSERVED")
        self.assertIn("#42", str(note))
        for private in ("private title", "private error", str(self.supervisor.run.dir)):
            self.assertNotIn(private, str(note))
        status = self.supervisor.snapshot()[self.slot.name]
        self.assertEqual(status["left"], self.slot.left)
        local = "\n".join(self.slot.left)
        self.assertIn("#42", local)
        self.assertIn("private title", local)

    def test_release_precedes_inspection_and_only_one_public_notice(self):
        sup = self.supervisor
        inspecting, resume = Event(), Event()
        released_at_inspection = []

        def pulls(method, path, **kwargs):
            released_at_inspection.append(self.released.is_set())
            inspecting.set()
            if not resume.wait(5):
                raise TimeoutError("supervisor waited for inspection")
            return self.api.return_value

        self.api.side_effect = pulls
        try:
            self.assertIsNone(self.block(), "the run ended before the handoff finished")
            self.assertTrue(inspecting.wait(5), "inspection did not start")
            self.assertEqual(released_at_inspection, [True])
            sup.spec["stall_seconds"] = 1
            with patch.object(sup, "quiet_seconds", return_value=2):
                self.assertIsNone(sup.look())
            sup.ended.set()
            self.assertTrue(sup.snapshot()[self.slot.name].get("error"))
        finally:
            sup.ended.clear()
            resume.set()
            self.settle()
        sup.look()
        self.settle()
        self.release_status.assert_called_once_with(self.slot.name)
        self.assert_handoff()

    def test_release_retries_while_the_bridge_is_stopping(self):
        self.release_status.side_effect = [503, 200]
        stopping, resume = Event(), Event()

        def stop():
            stopping.set()
            if resume.wait(5):
                self.stopped.set()

        self.slot.bridge.stop.side_effect = stop
        try:
            self.assertIsNone(self.block())
            self.assertTrue(stopping.wait(5), "bridge did not start shutting down")
            self.api.assert_not_called()
        finally:
            resume.set()
            self.settle()
        self.assertEqual(self.release_status.call_count, 2)
        self.assertIsNone(self.slot.error)
        self.assert_handoff()

    def test_incomplete_archive_preserves_confirmed_pull_request(self):
        archive = self.supervisor.run.trajectories / self.slot.name / "001"
        write_json(
            archive / "manifest.json", dict(status="failed", error="private error")
        )
        self.block()
        self.settle()
        self.assertIn("could not be archived", self.slot.left[-1])
        self.assertNotIn("archived", str(self.notes))
        self.assertIsNone(self.slot.error)
        self.assert_handoff()

    def test_unarchived_workspace_entry_warns_only_the_owner(self):
        self.api.return_value = 200, []
        archive = self.supervisor.run.trajectories / self.slot.name / "001"
        missing = dict(entry="workspace/missing", reason="private error")
        manifest = dict(status="complete", unarchived=[missing])
        write_json(archive / "manifest.json", manifest)
        with tarfile.open(archive / "state.tar.gz", "w:gz"):
            pass
        self.block()
        self.settle()
        self.assertIn("workspace/missing", "\n".join(self.slot.left or []))
        self.assertEqual(self.notes, [])

    def test_an_old_pull_request_is_found_in_a_long_run(self):
        pages = [closed_page(first) for first in range(550, 0, -50)]
        self.api.side_effect = pages + [self.api.return_value]
        self.block()
        self.settle()
        self.assert_handoff()

    def test_repeated_full_page_is_an_inspection_error(self):
        self.api.side_effect = [closed_page(100), closed_page(100), (200, [])]
        self.block()
        self.settle()
        self.assertTrue(self.slot.error)
        self.assertEqual(self.notes, [])

    def test_bridge_still_running_after_stop_skips_inspection(self):
        self.slot.bridge.stop.side_effect = None
        self.block()
        self.settle()
        self.slot.bridge.stop.assert_called()
        self.api.assert_not_called()
        self.assertTrue(self.supervisor.snapshot()[self.slot.name].get("error"))
        self.assertEqual(self.notes, [])

    def test_empty_inventory_is_silent(self):
        self.api.return_value = 200, []
        self.block()
        self.settle()
        self.assertEqual(self.slot.left, [])
        self.assertEqual(self.notes, [])

    def test_inspection_failure_does_not_look_like_an_empty_inventory(self):
        self.api.return_value = 503, "private server error"
        self.block()
        self.settle()
        self.assertTrue(self.slot.error)
        self.assertNotEqual(self.slot.left, [])
        self.assertEqual(self.notes, [])

    def test_running_and_retrying_are_not_handoffs(self):
        self.slot.bridge.running.side_effect = [True, False]
        self.supervisor.look()
        self.supervisor.look()
        self.settle()
        self.assertFalse(self.slot.closed)
        self.api.assert_not_called()
        self.release_status.assert_not_called()
        self.assertEqual(self.notes, [])

    def checkout(self):
        """The worker's checkout, a clone of the team's repository."""
        env = dict(HOME=self.home, AGENSH_HOME=self.home, PATH=os.environ["PATH"])
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_ALLOW_PROTOCOL="file",
        )
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.api.return_value = 200, []
        gitea = self.supervisor.gitea
        root = Path(self.home, "test gitea")
        gitea.url = root.as_uri()
        gitea.admin.return_value = dict(username="admin", token="secret")
        self.work = self.supervisor.run.work / self.slot.name
        origin = root / "team" / "repo.git"
        self.git("init", "-q", "--bare", "-b", "main", origin, at=self.home)
        self.git("clone", "-q", origin.as_uri(), self.work, at=self.home)
        self.git("switch", "-qc", "main")
        self.commit("alice@agensh.local")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-qc", "private-name")

    def git(self, *arguments, at=None):
        subprocess.run(
            ["git", *arguments],
            cwd=at or self.work,
            env=bootstrap.git_environment(),
            check=True,
            capture_output=True,
        )

    def commit(self, email):
        identity = ["-c", "user.name=x", "-c", f"user.email={email}"]
        self.git(*identity, "commit", "-q", "--no-gpg-sign", "--allow-empty", "-m", "x")

    def inventory(self):
        sup = self.supervisor
        return changes.inventory(sup.run, self.slot.name, sup.gitea, strict=True)

    def told(self):
        return [notice for _, notice in self.inventory()]

    def test_a_teammates_branch_is_not_handed_off(self):
        self.checkout()
        self.commit("bob@agensh.local")
        self.git("push", "-q", "origin", "HEAD:bobs")
        self.assertEqual(self.told(), [])
        self.commit("alice@agensh.local")
        self.assertEqual(self.told(), ["1 commit not pushed, in its checkout"])
        self.git("push", "-q", "origin", "HEAD:shared")
        shared = ["the branch shared, pushed, not merged"]
        self.assertEqual(self.told(), shared)
        sup = self.supervisor
        manual = changes.left_behind(sup.run, self.slot.name, sup.gitea)
        self.assertIn("private-name", "\n".join(manual))

        self.git("switch", "-qc", "alpha")
        self.commit("bob@agensh.local")
        self.git("push", "-q", "origin", "alpha")
        self.assertEqual(self.told(), shared)
        self.git("branch", "-d", "private-name")
        self.assertEqual(self.told(), shared)

    def test_what_a_copied_checkout_came_with_is_for_the_user_alone(self):
        self.checkout()
        self.commit("owner@example.com")
        (self.work / "notes").touch()
        unpushed = "1 commit not pushed, in its checkout"
        uncommitted = "uncommitted changes, in its checkout"
        self.assertEqual(self.told(), [unpushed, uncommitted])
        self.supervisor.run.spec["workspace_from"] = "/the/users/checkout"
        self.assertEqual(self.told(), ["", ""])
        self.commit("alice@agensh.local")
        local, notices = zip(*self.inventory())
        self.assertIn("2 commits", "\n".join(local))
        self.assertEqual(notices, (unpushed, ""))
