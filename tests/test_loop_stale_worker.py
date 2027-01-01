"""Tests of a stale worker, whose writes change nothing after it has lost its permit.

Docs: architecture/jobs/locks.md#holder-and-fencing-token
"""

import asyncio
import logging
from collections.abc import Sequence
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import RowMapping, update
from sqlalchemy.ext.asyncio import AsyncEngine

from crm_jobs import (
    ImportDealsWithSteps,
    ImportInput,
    ImportState,
    ReservingUsageGuard,
    Step,
    finish,
    go_on,
    make_failing_step,
)
from database_rows import insert_dispatched_job, read_procrastinate_jobs, read_rows_of
from job_runs import JOBS_COUNT_AFTER_FIRST_RUN, make_job_runner
from procrastinate_iteration._internal.dispatch.dispatcher import Dispatcher
from procrastinate_iteration._internal.storage.tables import job_records, permits, waiting_entries, wake_ups
from procrastinate_iteration.definitions import IterationResult, JobIterationContext
from procrastinate_iteration.errors import CallOutcome, TemporaryError
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.usage_guard import NotNow, Reserved
from times import RETRY_AT

# ---- Main cases ----


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("last_step", "job_checkpoint_iterations", "is_told_to_stop"),
    [
        pytest.param(go_on, 1, False, id="checkpoint"),
        pytest.param(
            make_failing_step(TemporaryError(outcome=CallOutcome.UNKNOWN)), 10, False, id="yield-after-failure"
        ),
        pytest.param(go_on, 10, True, id="yield-after-stop"),
        # The usage guard refuses the second job iteration.
        pytest.param(go_on, 10, False, id="yield-after-not-now"),
        pytest.param(finish, 10, False, id="ending-after-success"),
    ],
)
def test_write_of_stale_worker_changes_nothing(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    last_step: Step,
    job_checkpoint_iterations: int,
    is_told_to_stop: bool,
):
    dispatcher = AsyncMock(spec=Dispatcher)
    usage_guard = ReservingUsageGuard(
        Reserved(reservation="reservation-1"), NotNow(retry_at=RETRY_AT, reason="low-budget")
    )

    async def read_all_rows():
        rows_of_tables: list[Sequence[RowMapping]] = []
        for table in (job_records, permits, waiting_entries, wake_ups):
            rows_of_tables.append(await read_rows_of(engine, table))
        return rows_of_tables

    async def lose_permit_and_run():
        rows_after_loss = []

        async def lose_permit(
            state: ImportState, context: JobIterationContext[ImportInput]
        ) -> IterationResult[ImportState]:
            async with engine.begin() as connection:
                await connection.execute(update(permits).values(fencing_token=permits.c.fencing_token + 1))
            rows_after_loss.extend(await read_all_rows())
            return await last_step(state, context)

        # A second job iteration would fail, since there is no second step.
        definition = ImportDealsWithSteps(lose_permit)
        job_id = await insert_dispatched_job(
            engine,
            procrastinate_job_id=7,
            job_definition_name=definition.name,
            tenant="acme",
            procrastinate_jobs_count=JOBS_COUNT_AFTER_FIRST_RUN,
        )
        with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
            await make_job_runner(
                engine,
                definition,
                settings=JobSchedulerSettings(job_checkpoint_iterations=job_checkpoint_iterations),
                dispatcher=dispatcher,
                usage_guard=usage_guard,
            ).run(job_id, procrastinate_job_id=7, should_stop=lambda: is_told_to_stop)
        return (
            job_id,
            definition,
            rows_after_loss,
            await read_all_rows(),
            await read_procrastinate_jobs(engine),
        )

    job_id, definition, rows_after_loss, rows_at_end, procrastinate_jobs = asyncio.run(lose_permit_and_run())

    assert rows_at_end == rows_after_loss
    assert procrastinate_jobs == []
    assert len(definition.received_states) == 1
    dispatcher.run.assert_not_called()
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.INFO,
            (
                f"The Procrastinate job 7 stops without writing, since it lost its permit for the submitted job"
                f" {job_id} of `import-deals-with-steps` for the tenant acme"
            ),
        )
    ]
