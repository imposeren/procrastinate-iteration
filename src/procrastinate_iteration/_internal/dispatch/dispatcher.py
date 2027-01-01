"""The dispatcher, which moves entries from the waiting lists to Procrastinate.

Docs: architecture/jobs/fairness.md#the-dispatcher
Docs: architecture/jobs/fairness.md#the-pending-reason
Docs: architecture/jobs/locks.md#holder-and-fencing-token
Docs: architecture/setup.md#the-usage-guards-calls
Docs: architecture/usage-guard.md#errors-of-a-usage-guard
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import Any, ClassVar, Literal, assert_never
from uuid import UUID

from sqlalchemy import ColumnElement, insert, select, tuple_, update

from procrastinate_iteration._internal.host_app_calls.usage_guard_calls import (
    UsageGuardWait,
    call_usage_guard,
    make_caller,
)
from procrastinate_iteration._internal.job_definitions.registry import JobDefinitionRegistry, RegisteredJobDefinition
from procrastinate_iteration._internal.logger_name import LOGGER_NAME
from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter
from procrastinate_iteration._internal.storage.database import JobDatabase
from procrastinate_iteration._internal.storage.job_records import JobRecordInUseError, LockedJobRecord
from procrastinate_iteration._internal.storage.stored_models import restore_model
from procrastinate_iteration._internal.storage.tables import DATABASE_TIME, job_records, permits, waiting_entries
from procrastinate_iteration.definitions import JobKind
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.submitted_jobs import PendingReason
from procrastinate_iteration.usage_guard import Go, NotNow, UsageGuard, UsageItem

from .waiting_list import delete_due_entry, delete_wake_up, ensure_next_wake_up, postpone_due_entry

logger = logging.getLogger(LOGGER_NAME)


@dataclass(frozen=True, slots=True, kw_only=True)
class DueEntry:
    """An entry whose time has come, with what its check needs of the job record."""

    tenant: str
    stored_kind: str
    """The kind as the job record has it.

    A newer release may have written one that this release does not know.
    """

    job_definition_name: str
    job_input: Mapping[str, object]
    saved_state: Mapping[str, object]
    state_version: int

    # The key by which the entries are read
    due_at: datetime
    job_id: UUID


@dataclass(frozen=True, slots=True, kw_only=True)
class Postponement:
    """Why an entry is not dispatched now, and until when it waits."""

    due_at: ColumnElement[datetime]
    pending_reason: PendingReason
    usage_guard_reason: str | None = None
    """The code of a "not now", or None after an error of the usage guard."""


class Dispatcher:
    """Gives each entry whose time has come its permit, unless the usage guard says "not now"."""

    FOLLOW_UP_RUN_TIMEOUT_S: ClassVar[float] = 5
    """After how long the run that follows a submit or a yield begins no further entry.

    A submit waits for its run, and the run after a yield keeps a worker slot.
    """

    MAX_ENTRIES_PER_READ: ClassVar[int] = 100
    """How many entries are read at once, each with the input and the saved state of its submitted job."""

    def __init__(
        self,
        *,
        registry: JobDefinitionRegistry,
        job_database: JobDatabase,
        usage_guard: UsageGuard[Any],
        settings: JobSchedulerSettings,
        job_writer: ProcrastinateJobWriter,
    ) -> None:
        """Take what the dispatcher needs of the job scheduler.

        Args:
            registry: The registered job definitions.
            job_database: Opens the dispatcher's transactions.
            usage_guard: Says whether the next calls of a submitted job could go out now.
            settings: The settings, for the time of a call of the usage guard and the wait after an error of it.
            job_writer: Defers the Procrastinate jobs.
        """
        self.registry = registry
        self.job_database = job_database
        self.usage_guard = usage_guard
        self.settings = settings
        self.job_writer = job_writer

    async def run(
        self,
        tenant: str | None,
        *,
        max_entries_count: int | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> datetime:
        """Dispatch or postpone each entry whose time had come when the run began.

        An error with one entry is logged, and the run goes on with the next one. An entry whose job record another
        transaction has locked is left out: that one works on the submitted job, or the recovery task's next run makes
        up for the dispatch.

        Args:
            tenant: The tenant whose waiting list is looked at. None looks at those of all tenants.
            max_entries_count: After how many entries that it dispatched or postponed it ends. One that it left out or
                failed with does not count, since such entries would otherwise block the rest. None sets no limit.
            should_stop: Asked before each entry. The run ends when it says so. None never stops.

        Returns:
            The time at which the run began, by the database's clock. An entry with a later time was left alone.
        """
        async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
            # A fixed end, so that a run ends although entries that it postpones become due again meanwhile
            started_at = (await session.execute(select(DATABASE_TIME))).scalar_one()

        handled_entries_count = 0
        last_entry: DueEntry | None = None
        while due_entries := await self.read_due_entries(tenant, started_at, last_entry):
            for entry in due_entries:
                if handled_entries_count == max_entries_count or (should_stop is not None and should_stop()):
                    return started_at
                try:
                    handled_entries_count += int(await self.handle_entry(entry))
                except JobRecordInUseError:
                    logger.debug(
                        "The submitted job %s of `%s` for the tenant %s is not dispatched now, since another"
                        " transaction has locked its job record",
                        entry.job_id,
                        entry.job_definition_name,
                        entry.tenant,
                    )
                except Exception:
                    logger.exception(
                        "The submitted job %s of `%s` for the tenant %s could not be dispatched or postponed",
                        entry.job_id,
                        entry.job_definition_name,
                        entry.tenant,
                    )
            last_entry = due_entries[-1]
        return started_at

    async def run_and_log_error(self, tenant: str, *, occasion: Literal["submit", "yield"]) -> None:
        """Make the run that follows a submit or a yield, for a limited time, and log an error of it.

        Once the time is over, no further entry is begun. The wake-ups and the recovery task make up for what is left.
        On a test's connection it does nothing: the run could use the connection at the same time as the test, and one
        connection serves one session at a time. The test runner runs the dispatcher instead.

        Args:
            tenant: The tenant whose waiting list is looked at.
            occasion: What the run follows, for the log line.
        """
        if self.job_database.is_on_test_connection:
            return
        deadline_s = monotonic() + self.FOLLOW_UP_RUN_TIMEOUT_S
        try:
            await self.run(tenant, should_stop=lambda: monotonic() >= deadline_s)
        except Exception:
            logger.exception(
                "The dispatch after a %s for the tenant %s failed. The recovery task makes up for it", occasion, tenant
            )

    async def run_wake_up(self, tenant: str, *, procrastinate_job_id: int) -> None:
        """Do the work of a wake-up: run the dispatcher for the tenant, then make sure of the tenant's next wake-up.

        The next one comes last, since the run gives entries later times, which are often the earliest. After a crash
        in between, the recovery task makes up for the missing wake-up.

        Args:
            tenant: The tenant that the wake-up names.
            procrastinate_job_id: The Procrastinate job of this wake-up.
        """
        async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
            await delete_wake_up(session, tenant=tenant, procrastinate_job_id=procrastinate_job_id)
        started_at = await self.run(tenant)
        async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
            await ensure_next_wake_up(session, self.job_writer, tenant=tenant, dispatch_cutoff=started_at)

    async def read_due_entries(
        self, tenant: str | None, started_at: datetime, last_entry: DueEntry | None
    ) -> Sequence[DueEntry]:
        """Read the next entries in the order of their times, after the last one that was read."""
        query = (
            select(
                waiting_entries.c.due_at,
                waiting_entries.c.job_id,
                waiting_entries.c.tenant,
                waiting_entries.c.kind.label("stored_kind"),
                job_records.c.job_definition_name,
                job_records.c.job_input,
                job_records.c.saved_state,
                job_records.c.state_version,
            )
            .join(job_records, job_records.c.id == waiting_entries.c.job_id)
            .where(waiting_entries.c.due_at <= started_at)
            .order_by(waiting_entries.c.due_at, waiting_entries.c.job_id)
            .limit(self.MAX_ENTRIES_PER_READ)
        )
        if tenant is not None:
            query = query.where(waiting_entries.c.tenant == tenant)
        if last_entry is not None:
            query = query.where(
                tuple_(waiting_entries.c.due_at, waiting_entries.c.job_id)
                > tuple_(last_entry.due_at, last_entry.job_id)
            )
        async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
            return [DueEntry(**row._asdict()) for row in await session.execute(query)]

    async def handle_entry(self, entry: DueEntry) -> bool:
        """Dispatch or postpone one entry, and return whether it was still due.

        One of an unknown job definition or kind is left for a process that knows it, and the answer is False.
        """
        registered_definition = self.registry.find_by_name(entry.job_definition_name)
        if registered_definition is None:
            logger.warning(
                "The submitted job %s for the tenant %s is not dispatched here, since this process does not know its"
                " job definition `%s`",
                entry.job_id,
                entry.tenant,
                entry.job_definition_name,
            )
            return False
        try:
            kind = JobKind(entry.stored_kind)
        except ValueError:
            logger.warning(
                "The submitted job %s of `%s` for the tenant %s is not dispatched here, since this process does not"
                " know its kind `%s`",
                entry.job_id,
                entry.job_definition_name,
                entry.tenant,
                entry.stored_kind,
            )
            return False
        usage_items = self.get_usage_items(entry, registered_definition)
        postponement = await self.check_usage(entry, kind, usage_items) if usage_items else None
        if postponement is None:
            return await self.dispatch(entry)
        return await self.postpone(entry, postponement)

    async def check_usage(
        self, entry: DueEntry, kind: JobKind, usage_items: Sequence[UsageItem]
    ) -> Postponement | None:
        """Ask the usage guard, outside any transaction and for a limited time.

        Return None when the answer is "go".
        """
        try:
            answer = await call_usage_guard(
                lambda: self.usage_guard.check(entry.tenant, make_caller(entry.job_id, kind), usage_items),
                timeout_seconds=self.settings.usage_guard_timeout_seconds,
            )
            match answer:
                case Go():
                    return None
                case NotNow():
                    wait = UsageGuardWait.from_not_now(answer)
                    return Postponement(
                        due_at=wait.due_at,
                        pending_reason=PendingReason.USAGE_GUARD,
                        usage_guard_reason=wait.usage_guard_reason,
                    )
                case _:
                    assert_never(answer)
        except Exception:
            logger.exception(
                "The usage guard failed in `check` for the submitted job %s of `%s` for the tenant %s",
                entry.job_id,
                entry.job_definition_name,
                entry.tenant,
            )
            return Postponement(
                due_at=DATABASE_TIME + timedelta(seconds=self.settings.job_retry_first_delay_seconds),
                pending_reason=PendingReason.RETRY_TIME,
            )

    async def dispatch(self, entry: DueEntry) -> bool:
        """Give the entry its permit and defer its Procrastinate job, and return whether it was still due."""
        async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
            record_before = await LockedJobRecord.lock(session, entry.job_id, should_wait=False)
            if record_before is None or not await delete_due_entry(session, entry.job_id):
                return False
            fencing_token = (
                await session.execute(
                    update(job_records)
                    .where(job_records.c.id == entry.job_id)
                    .values(
                        fencing_token=job_records.c.fencing_token + 1,
                        pending_reason=PendingReason.WORKER_SLOT,
                        usage_guard_reason=None,
                    )
                    .returning(job_records.c.fencing_token)
                )
            ).scalar_one()
            procrastinate_job_id = await self.job_writer.defer_submitted_job(
                session, job_id=entry.job_id, queue=record_before.queue
            )
            await session.execute(
                insert(permits).values(
                    job_id=entry.job_id,
                    tenant=entry.tenant,
                    kind=entry.stored_kind,
                    procrastinate_job_id=procrastinate_job_id,
                    fencing_token=fencing_token,
                )
            )
        self.log_pending_reason(entry, record_before, PendingReason.WORKER_SLOT, usage_guard_reason=None)
        return True

    async def postpone(self, entry: DueEntry, postponement: Postponement) -> bool:
        """Give the entry its new time with a wake-up, and return whether it was still due."""
        async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
            record_before = await LockedJobRecord.lock(session, entry.job_id, should_wait=False)
            if record_before is None or not await postpone_due_entry(
                session, self.job_writer, job_id=entry.job_id, due_at=postponement.due_at
            ):
                return False
            await session.execute(
                update(job_records)
                .where(job_records.c.id == entry.job_id)
                .values(pending_reason=postponement.pending_reason, usage_guard_reason=postponement.usage_guard_reason)
            )
        self.log_pending_reason(
            entry, record_before, postponement.pending_reason, usage_guard_reason=postponement.usage_guard_reason
        )
        return True

    @staticmethod
    def get_usage_items(entry: DueEntry, registered_definition: RegisteredJobDefinition) -> Sequence[UsageItem] | None:
        """Return the usage items of the next job iteration, or None when they cannot be worked out.

        After None, the entry is dispatched, and the loop meets the same problem, logs it and ends or retries the
        submitted job.
        """
        definition = registered_definition.definition
        if entry.state_version != definition.state_version:
            return None
        try:
            return definition.get_iteration_usage_items(
                restore_model(registered_definition.state_model, entry.saved_state),
                restore_model(registered_definition.input_model, entry.job_input),
            )
        except Exception:  # noqa: BLE001 - a method of the host app may raise anything
            return None

    @staticmethod
    def log_pending_reason(
        entry: DueEntry,
        record_before: LockedJobRecord,
        pending_reason: PendingReason,
        *,
        usage_guard_reason: str | None,
    ) -> None:
        """Log the pending reason if it changed.

        It runs after the commit, since a rollback would undo the change.
        """
        if (record_before.pending_reason, record_before.usage_guard_reason) == (pending_reason, usage_guard_reason):
            return
        if usage_guard_reason is None:
            logger.info(
                "The submitted job %s of `%s` for the tenant %s now waits for: %s",
                entry.job_id,
                entry.job_definition_name,
                entry.tenant,
                pending_reason,
            )
        else:
            logger.info(
                "The submitted job %s of `%s` for the tenant %s now waits for: %s, with the reason `%s`",
                entry.job_id,
                entry.job_definition_name,
                entry.tenant,
                pending_reason,
                usage_guard_reason,
            )
