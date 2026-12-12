"""A background scan must not block the event loop behind admission's Store transaction."""
import asyncio
import threading

from aster.domain import ModelTurn
from aster.engine import FakeModel
from aster.service import RunCoordinator


async def test_periodic_scan_yields_to_store_writer_then_resumes(tmp_path):
    c = RunCoordinator(tmp_path / "state", tools=[], model_factory=lambda _: FakeModel([ModelTurn("settled")]))
    held, release = threading.Event(), threading.Event()
    try:
        sid = c.create_session(tmp_path / "work")["id"]
        ticket = c.tasks.create_ticket(sid, "scheduled", "resume after lock")
        c.tasks.poll_seconds = 0.01

        def writer():
            with c.store.transaction():
                held.set()
                return release.wait(2)

        lock_owner = asyncio.create_task(asyncio.to_thread(writer))
        assert await asyncio.to_thread(held.wait, 2)
        # start() performs one synchronous startup reconciliation; only the
        # periodic loop should run during contention.
        c.tasks._runner = asyncio.create_task(c.tasks._loop())
        await asyncio.sleep(0.08)
        release.set()
        assert await lock_owner, "The periodic task blocked the event loop while waiting on the Store"
        async with asyncio.timeout(6):
            while c.tasks.get_ticket(ticket["id"])["state"] != "completed":
                await asyncio.sleep(0.02)
        worker, = c.tasks.get_ticket(ticket["id"])["workers"]
        assert len(c.store.list_runs(worker["session_id"])) == 1
    finally:
        release.set()
        await c.close()
