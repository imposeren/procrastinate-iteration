"""Tests of the phases of a job scheduler.

Docs: architecture/setup.md#the-start-and-the-end-of-a-process
"""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from crm_jobs import ImportContacts
from job_runs import make_job_scheduler, submit_import
from procrastinate_iteration.errors import SetupError
from procrastinate_iteration.scheduler import JobScheduler


class ImportOnOwnQueue(ImportContacts):
    queue = "imports"


def make_job_scheduler_without_database(definition: ImportContacts) -> JobScheduler:
    return make_job_scheduler(create_async_engine("postgresql+psycopg://"), definition)


# ---- Main cases ----


@pytest.mark.main_case
def test_entering_with_queue_that_is_not_served_is_refused():
    job_scheduler = make_job_scheduler_without_database(ImportOnOwnQueue())

    async def enter():
        async with job_scheduler:
            pass

    with pytest.raises(SetupError) as error_info:
        asyncio.run(enter())

    assert str(error_info.value) == (
        "The job scheduler cannot be entered (the queue `imports` of `ImportOnOwnQueue` is not in `served_queues`)"
    )


# ---- Side cases ----


@pytest.mark.side_case
def test_submit_before_entering_is_refused():
    with pytest.raises(SetupError) as error_info:
        asyncio.run(submit_import(make_job_scheduler_without_database(ImportContacts())))

    assert str(error_info.value) == "The job scheduler is not entered yet"


@pytest.mark.side_case
def test_submit_after_leaving_is_refused():
    job_scheduler = make_job_scheduler_without_database(ImportContacts())

    async def leave_and_submit():
        async with job_scheduler:
            pass
        await submit_import(job_scheduler)

    with pytest.raises(SetupError) as error_info:
        asyncio.run(leave_and_submit())

    assert str(error_info.value) == "The job scheduler was left already"


@pytest.mark.side_case
def test_register_after_entering_is_refused():
    job_scheduler = make_job_scheduler_without_database(ImportContacts())

    async def enter_and_register():
        async with job_scheduler:
            job_scheduler.register(ImportOnOwnQueue())

    with pytest.raises(SetupError) as error_info:
        asyncio.run(enter_and_register())

    assert str(error_info.value) == (
        "The job definition is refused (`ImportOnOwnQueue`: the job scheduler was entered already)"
    )


@pytest.mark.side_case
def test_second_entering_is_refused():
    job_scheduler = make_job_scheduler_without_database(ImportContacts())

    async def enter_twice():
        async with job_scheduler:
            pass
        async with job_scheduler:
            pass

    with pytest.raises(SetupError) as error_info:
        asyncio.run(enter_twice())

    assert str(error_info.value) == "The job scheduler was entered already, and can be entered only once"
