"""Tests of when a submit starts a dispatch, and of leaving while one runs.

Docs: architecture/setup.md#the-dispatch-after-a-callers-commit
Docs: architecture/setup.md#the-start-and-the-end-of-a-process
"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Sequence
from unittest.mock import AsyncMock, call

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from crm_jobs import CheckingUsageGuard, ImportDeals
from database_rows import read_rows_of
from job_runs import make_job_scheduler, submit_import
from procrastinate_iteration._internal.dispatch.dispatcher import Dispatcher
from procrastinate_iteration._internal.dispatch.dispatches_after_submits import DispatchesAfterSubmits
from procrastinate_iteration._internal.storage.tables import waiting_entries
from procrastinate_iteration.submitted_jobs import SubmitAccepted
from procrastinate_iteration.usage_guard import Go
from times import WAIT_TIMEOUT_S


class PausedDispatcher(AsyncMock):
    """Stops in each run until the test lets it go on, and notes how the run ended."""

    def __init__(self) -> None:
        super().__init__(spec=Dispatcher)
        # In the order in which a run meets them
        self.run_started = asyncio.Event()
        self.may_go_on = asyncio.Event()
        self.cancellation_arrived = asyncio.Event()
        self.may_end_after_cancellation = asyncio.Event()
        self.may_end_after_cancellation.set()
        self.run_outcomes: list[str] = []
        self.run_and_log_error.side_effect = self._pause

    async def _pause(self, tenant: str, *, occasion: str) -> None:
        self.run_started.set()
        try:
            await self.may_go_on.wait()
        except asyncio.CancelledError:
            self.cancellation_arrived.set()
            await self.may_end_after_cancellation.wait()
            self.run_outcomes.append("cancelled")
            raise
        self.run_outcomes.append("finished")


async def begin(session: AsyncSession) -> None:
    """Begin the session's transaction on a connection, as a submit does."""
    await session.execute(select(1))


async def start_paused_dispatch(
    engine: AsyncEngine, dispatcher: PausedDispatcher, *, tenants: Sequence[str] = ("acme",)
) -> DispatchesAfterSubmits:
    """Commit a submit for each tenant in one transaction, and return once the dispatcher's first run has begun."""
    dispatches_after_submits = DispatchesAfterSubmits(dispatcher)
    async with AsyncSession(engine) as session:
        await begin(session)
        for tenant in tenants:
            dispatches_after_submits.dispatch_after_commit(session, tenant)
        await session.commit()
    await dispatcher.run_started.wait()
    return dispatches_after_submits


# ---- Main cases ----


@pytest.mark.main_case
def test_commit_starts_one_run_per_tenant(engine: AsyncEngine):
    dispatcher = AsyncMock(spec=Dispatcher)

    async def submit_and_commit():
        dispatches_after_submits = DispatchesAfterSubmits(dispatcher)
        async with AsyncSession(engine) as session:
            await begin(session)
            dispatches_after_submits.dispatch_after_commit(session, "acme")
            dispatches_after_submits.dispatch_after_commit(session, "acme")
            dispatches_after_submits.dispatch_after_commit(session, "globex")
            await session.commit()
        await dispatches_after_submits.close()

    asyncio.run(submit_and_commit())

    dispatcher.run_and_log_error.assert_has_awaits(
        [call("acme", occasion="submit"), call("globex", occasion="submit")], any_order=True
    )
    assert dispatcher.run_and_log_error.await_count == 2


@pytest.mark.main_case
def test_commit_after_savepoint_starts_run(engine: AsyncEngine):
    dispatcher = AsyncMock(spec=Dispatcher)

    async def submit_in_savepoint_and_commit():
        dispatches_after_submits = DispatchesAfterSubmits(dispatcher)
        async with AsyncSession(engine) as session:
            async with session.begin_nested():
                dispatches_after_submits.dispatch_after_commit(session, "acme")
            await session.commit()
        await dispatches_after_submits.close()

    asyncio.run(submit_in_savepoint_and_commit())

    dispatcher.run_and_log_error.assert_awaited_once_with("acme", occasion="submit")


@pytest.mark.main_case
def test_leaving_cancels_dispatch_after_its_limit(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(DispatchesAfterSubmits, "LEAVING_TIMEOUT_S", 0)

    async def leave_during_dispatch():
        dispatcher = PausedDispatcher()
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            dispatches_after_submits = await start_paused_dispatch(engine, dispatcher)
            await dispatches_after_submits.close()
        return dispatcher.run_outcomes

    run_outcomes = asyncio.run(leave_during_dispatch())

    assert run_outcomes == ["cancelled"]


@pytest.mark.main_case
def test_leaving_ends_dispatch_of_submit_without_session(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(DispatchesAfterSubmits, "LEAVING_TIMEOUT_S", 0)

    async def leave_during_check():
        check_started = asyncio.Event()

        async def wait_for_cancellation():
            check_started.set()
            await asyncio.Event().wait()

        usage_guard = CheckingUsageGuard(Go(), before_answer=wait_for_cancellation)
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            async with make_job_scheduler(engine, ImportDeals(), usage_guard=usage_guard) as job_scheduler:
                submit_task = asyncio.create_task(submit_import(job_scheduler, definition_class=ImportDeals))
                await check_started.wait()
            return await submit_task, await read_rows_of(engine, waiting_entries)

    answer, [entry] = asyncio.run(leave_during_check())

    assert answer == SubmitAccepted(job_id=entry["job_id"])


# ---- Side cases ----


# Runs at the same time would each take a connection of the pool.
@pytest.mark.side_case
def test_commit_dispatches_its_tenants_in_turn(engine: AsyncEngine):
    async def commit_and_look_during_first_run():
        dispatcher = PausedDispatcher()
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            dispatches_after_submits = await start_paused_dispatch(engine, dispatcher, tenants=["acme", "globex"])
            # A second task would have begun by then.
            await asyncio.sleep(0)
            runs_count_during_first_run = dispatcher.run_and_log_error.call_count
            dispatcher.may_go_on.set()
            await dispatches_after_submits.close()
        return runs_count_during_first_run, dispatcher.run_outcomes

    runs_count_during_first_run, run_outcomes = asyncio.run(commit_and_look_during_first_run())

    assert runs_count_during_first_run == 1
    assert run_outcomes == ["finished", "finished"]


# The run would find nothing, since the submit was undone.
@pytest.mark.side_case
@pytest.mark.parametrize(
    "end_transaction",
    [pytest.param(AsyncSession.rollback, id="rollback"), pytest.param(AsyncSession.close, id="close")],
)
def test_submit_without_commit_is_not_dispatched_at_later_commit(
    engine: AsyncEngine, end_transaction: Callable[[AsyncSession], Awaitable[None]]
):
    dispatcher = AsyncMock(spec=Dispatcher)

    async def submit_and_end_transaction():
        dispatches_after_submits = DispatchesAfterSubmits(dispatcher)
        async with AsyncSession(engine) as session:
            await begin(session)
            dispatches_after_submits.dispatch_after_commit(session, "acme")
            await end_transaction(session)
            await begin(session)
            await session.commit()
        await dispatches_after_submits.close()

    asyncio.run(submit_and_end_transaction())

    dispatcher.run_and_log_error.assert_not_called()


# The run would come before the commit, so it would not see the submit.
@pytest.mark.side_case
def test_end_of_savepoint_starts_no_run(engine: AsyncEngine):
    dispatcher = AsyncMock(spec=Dispatcher)

    async def submit_in_savepoint():
        dispatches_after_submits = DispatchesAfterSubmits(dispatcher)
        async with AsyncSession(engine) as session:
            async with session.begin_nested():
                dispatches_after_submits.dispatch_after_commit(session, "acme")
            await session.rollback()
        await dispatches_after_submits.close()

    asyncio.run(submit_in_savepoint())

    dispatcher.run_and_log_error.assert_not_called()


# Each commit of a long session would otherwise repeat the runs for all tenants before it.
@pytest.mark.side_case
def test_each_transaction_of_session_dispatches_only_its_own_submits(engine: AsyncEngine):
    dispatcher = AsyncMock(spec=Dispatcher)

    async def submit_in_two_transactions():
        dispatches_after_submits = DispatchesAfterSubmits(dispatcher)
        async with AsyncSession(engine) as session:
            for tenant in ("acme", "globex"):
                await begin(session)
                dispatches_after_submits.dispatch_after_commit(session, tenant)
                await session.commit()
        await dispatches_after_submits.close()

    asyncio.run(submit_in_two_transactions())

    assert dispatcher.run_and_log_error.await_args_list == [
        call("acme", occasion="submit"),
        call("globex", occasion="submit"),
    ]


@pytest.mark.side_case
def test_dispatch_that_swallows_cancellation_goes_on_with_no_further_tenant(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(DispatchesAfterSubmits, "LEAVING_TIMEOUT_S", 0)
    dispatcher = PausedDispatcher()

    async def swallow_cancellation(tenant: str, *, occasion: str) -> None:
        dispatcher.run_started.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()

    dispatcher.run_and_log_error.side_effect = swallow_cancellation

    async def leave_during_dispatch():
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            dispatches_after_submits = await start_paused_dispatch(engine, dispatcher, tenants=["acme", "globex"])
            await dispatches_after_submits.close()

    asyncio.run(leave_during_dispatch())

    assert dispatcher.run_and_log_error.call_count == 1


# The dispatch would otherwise still hold its connection when the host app closes the engine.
@pytest.mark.side_case
def test_cancelled_leaving_waits_for_dispatch_that_it_cancels(engine: AsyncEngine):
    async def cancel_leaving_during_dispatch():
        dispatcher = PausedDispatcher()
        dispatcher.may_end_after_cancellation.clear()
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            dispatches_after_submits = await start_paused_dispatch(engine, dispatcher)
            leaving_task = asyncio.create_task(dispatches_after_submits.close())
            # Leaving is cancelled only after `close` has begun to wait. A cancel at once would end the task before
            # `close` runs.
            asyncio.get_running_loop().call_soon(leaving_task.cancel)
            await dispatcher.cancellation_arrived.wait()
            has_left_before_dispatch = leaving_task.done()
            dispatcher.may_end_after_cancellation.set()
            with pytest.raises(asyncio.CancelledError):
                await leaving_task
        return has_left_before_dispatch, dispatcher.run_outcomes

    has_left_before_dispatch, run_outcomes = asyncio.run(cancel_leaving_during_dispatch())

    assert has_left_before_dispatch is False
    assert run_outcomes == ["cancelled"]


# The submit is committed, so its submitted job would otherwise wait for the recovery task.
@pytest.mark.side_case
def test_cancelled_submit_leaves_its_dispatch_running(engine: AsyncEngine):
    async def cancel_during_dispatch():
        dispatcher = PausedDispatcher()
        dispatches_after_submits = DispatchesAfterSubmits(dispatcher)
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            submit_task = asyncio.create_task(dispatches_after_submits.dispatch_now("acme"))
            await dispatcher.run_started.wait()
            submit_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await submit_task
            dispatcher.may_go_on.set()
            await dispatches_after_submits.close()
        return dispatcher.run_outcomes

    run_outcomes = asyncio.run(cancel_during_dispatch())

    assert run_outcomes == ["finished"]


# Nothing would wait for the run, which could outlive the host app's engine.
@pytest.mark.side_case
def test_submit_that_commits_after_leaving_starts_no_run(engine: AsyncEngine):
    dispatcher = AsyncMock(spec=Dispatcher)

    async def leave_and_dispatch():
        dispatches_after_submits = DispatchesAfterSubmits(dispatcher)
        await dispatches_after_submits.close()
        await dispatches_after_submits.dispatch_now("acme")

    asyncio.run(leave_and_dispatch())

    dispatcher.run_and_log_error.assert_not_called()


# Nothing would wait for the run, which could outlive the host app's engine.
@pytest.mark.side_case
def test_commit_after_leaving_starts_no_run(engine: AsyncEngine):
    dispatcher = AsyncMock(spec=Dispatcher)

    async def leave_and_commit():
        dispatches_after_submits = DispatchesAfterSubmits(dispatcher)
        async with AsyncSession(engine) as session:
            await begin(session)
            dispatches_after_submits.dispatch_after_commit(session, "acme")
            await dispatches_after_submits.close()
            await session.commit()

    asyncio.run(leave_and_commit())

    dispatcher.run_and_log_error.assert_not_called()
