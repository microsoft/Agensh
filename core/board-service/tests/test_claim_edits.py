"""A worker slot can outlive the worker that wrote a claim."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.dict(os.environ, AGENSH_DB_PATH=":memory:"):
    import main


class ClaimEdits(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch.multiple(
                main,
                STATE=main.State(),
                DB_PATH=str(Path(directory) / "board.sqlite"),
                BOARD_MEMBERS={"team": {"worker1", "worker2"}},
                BOARD_EDITS=True,
                CLAIM_TTL_SECONDS=None,
                RUN_START_MS=0,
            )
        )
        await main._startup()
        self.addAsyncCleanup(main._shutdown)

    async def reload_board(self):
        await main._shutdown()
        main.STATE = main.State()
        await main._startup()

    async def write(self, content, kind="CLAIM"):
        note = main.NoteIn(thread_id="worker1", type=kind, content=content)
        result = await main.post_note("team", note, x_internal_auth="")
        self.assertEqual(result.status, "admitted", result.reason)
        return result.label

    async def edit(self, label):
        edit = main.EditIn(thread_id="worker1", label=label, content="corrected task")
        result = await main.post_edit("team", edit, x_internal_auth="")
        self.assertEqual(result.status, "admitted", result.reason)

    async def assert_claims(self, *expected):
        live = await main.get_read("team", viewer="worker2", x_internal_auth="")
        fresh = await main.get_snapshot(
            viewer="worker2", boards="team", fresh=True, x_internal_auth=""
        )
        for view in (live, fresh["boards"]["team"]):
            lines = view["rendered"].splitlines()
            self.assertCountEqual(
                [line.split("] ", 1)[1] for line in lines if "/CLAIM " in line],
                expected,
            )

    async def check_previous_holder(self, old):
        await self.write("current task")
        await self.assert_claims("current task")
        await self.edit(old)
        await self.assert_claims("current task")
        await self.reload_board()
        await self.assert_claims("current task")

    async def test_edit_claim_from_earlier_run(self):
        with patch("time.time", return_value=1):
            old = await self.write("earlier task")
        main.RUN_START_MS = 2000
        await self.reload_board()
        await self.check_previous_holder(old)

    async def test_edit_claim_from_previous_worker(self):
        old = await self.write("earlier task")
        await self.write("replacement joined", "ONBOARD")
        await self.check_previous_holder(old)

    async def test_current_worker_can_switch_back_to_an_earlier_claim(self):
        old = await self.write("earlier task")
        await self.write("current task")
        await self.edit(old)
        await self.assert_claims("corrected task")

    async def test_timed_claims_can_still_coexist(self):
        main.CLAIM_TTL_SECONDS = 3600
        old = await self.write("earlier task")
        await self.write("current task")
        await self.edit(old)
        await self.assert_claims("corrected task", "current task")
