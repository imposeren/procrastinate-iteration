"""The submit: its checks, and the job record with its entry on the waiting list.

Docs: architecture/jobs/submit.md
Docs: architecture/jobs/interfaces.md#the-forms-of-submit
Docs: architecture/jobs/locks.md#a-second-submitted-job-on-the-same-target
"""

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar
from uuid import UUID

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from procrastinate_iteration._internal.compat import uuid7
from procrastinate_iteration._internal.host_app_calls.change_publisher import ChangedJob, ChangePublisher
from procrastinate_iteration._internal.host_app_calls.usage_guard_calls import call_usage_guard, make_caller
from procrastinate_iteration._internal.job_definitions.registry import JobDefinitionRegistry, RegisteredJobDefinition
from procrastinate_iteration._internal.logger_name import LOGGER_NAME
from procrastinate_iteration._internal.storage.database import JobDatabase, check_isolation_level
from procrastinate_iteration._internal.storage.state_fields import check_no_unknown_fields
from procrastinate_iteration._internal.storage.stored_models import dump_model, restore_model
from procrastinate_iteration._internal.storage.tables import DATABASE_TIME, UNFINISHED_STATUSES, job_records
from procrastinate_iteration.definitions import InputModel, InputT, JobDefinition
from procrastinate_iteration.errors import CostDoesNotFitError, SetupError
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.submitted_jobs import JobStatus, SubmitAccepted, SubmitAnswer, SubmitDeclined
from procrastinate_iteration.usage_guard import UsageGuard

from .dispatches_after_submits import DispatchesAfterSubmits
from .waiting_list import add_entry

logger = logging.getLogger(LOGGER_NAME)


@dataclass(frozen=True, slots=True, kw_only=True)
class Submit:
    """What a caller submits, with its job definition found and its input checked."""

    registered_definition: RegisteredJobDefinition
    tenant: str

    job_input: InputModel
    """The input as it comes back from its stored form, so the submit sees what a worker will see."""

    stored_input: Mapping[str, object]
    request_id: str | None

    @property
    def definition(self) -> JobDefinition[Any, Any]:
        """The job definition that the caller named."""
        return self.registered_definition.definition

    def make_stored_first_state(self) -> Mapping[str, object]:
        """Make the first state in its stored form, and check that a worker can read it."""
        first_state = self.definition.make_first_state(self.job_input)
        check_no_unknown_fields(first_state)
        stored_state = dump_model(first_state)
        # The state may be of another model than the job definition's, or its model may not read a name that it writes.
        check_no_unknown_fields(restore_model(self.registered_definition.state_model, stored_state))
        return stored_state


class JobSubmitter:
    """Decides about each submit of one job scheduler, and writes what an accepted one leaves."""

    HASH_SEED: ClassVar[int] = 0
    """The seed of the hash behind a lock.

    Every process has the same one, or two of them would not share a lock.
    """

    TARGET_LOCK_PREFIX: ClassVar[str] = "procrastinate_iteration.target"
    """Keeps the locks on targets apart from the advisory locks of the host app, which share one space of numbers."""

    def __init__(
        self,
        *,
        registry: JobDefinitionRegistry,
        job_database: JobDatabase,
        usage_guard: UsageGuard[Any],
        change_publisher: ChangePublisher,
        dispatches_after_submits: DispatchesAfterSubmits,
        settings: JobSchedulerSettings,
    ) -> None:
        """Take what a submit needs of the job scheduler.

        Args:
            registry: The registered job definitions.
            job_database: Opens the transaction of a submit without a caller's session.
            usage_guard: Says whether the cost of a submitted job fits.
            change_publisher: Tells the host app of an accepted submit of a watched job definition.
            dispatches_after_submits: Runs the dispatcher once an accepted submit is committed.
            settings: The settings, for the time of a call of the usage guard.
        """
        self.registry = registry
        self.job_database = job_database
        self.usage_guard = usage_guard
        self.change_publisher = change_publisher
        self.dispatches_after_submits = dispatches_after_submits
        self.settings = settings

    async def submit(
        self,
        definition_class: type[JobDefinition[InputT, Any]],
        *,
        tenant: str,
        job_input: InputT,
        session: AsyncSession | None,
        request_id: str | None,
    ) -> SubmitAnswer:
        """Decide about a submit, in the caller's transaction or in one of its own.

        An accepted one gets a dispatch.

        Args:
            definition_class: The class of a registered job definition.
            tenant: Whose work it is.
            job_input: The input, on the job definition's own model.
            session: The caller's session, which is never committed here. None opens a transaction and commits it.
            request_id: The ID of the web request that submits, if any.

        Returns:
            The answer.

        Raises:
            pydantic.ValidationError: The model of the input or of the state refuses its value or its stored form.
            SetupError: The job definition is not registered, or the session's engine does not use Psycopg 3.
            IsolationLevelError: The session is not at READ COMMITTED, or is in autocommit mode.
            CostDoesNotFitError: The usage guard says that the cost does not fit.
            SavedStateFieldError: The first state holds a field that its model does not know, as the job definition
                made it or once it came back from its stored form.
            TimeoutError: The publishing hook ran for longer than the longest job iteration time, or the usage guard
                took longer than `usage_guard_timeout_seconds`.
            JobSchedulerError: The publishing hook ignored an error of the database or ended the transaction of its
                session. Or the hook or the usage guard waited for something that was cancelled.
            Exception: What the publishing hook, the usage guard or a method of the job definition raised.
        """
        registered_definition = self.registry.find_by_class(definition_class)
        if registered_definition is None:
            raise SetupError("The job definition is not registered", details=f"`{definition_class.__qualname__}`")
        stored_input = dump_model(registered_definition.input_model.model_validate(job_input))
        submit = Submit(
            registered_definition=registered_definition,
            tenant=tenant,
            job_input=restore_model(registered_definition.input_model, stored_input),
            stored_input=stored_input,
            request_id=request_id,
        )
        if session is not None:
            await check_isolation_level(session)
            answer = await self.process(submit, session)
            if isinstance(answer, SubmitAccepted):
                self.dispatches_after_submits.dispatch_after_commit(session, tenant)
            return answer

        async with self.job_database.begin_transaction() as own_session:
            answer = await self.process(submit, own_session)
        if isinstance(answer, SubmitAccepted):
            await self.dispatches_after_submits.dispatch_now(tenant)
        return answer

    async def process(self, submit: Submit, session: AsyncSession) -> SubmitAnswer:
        """Decide about a submit inside the transaction, and write what an accepted one leaves."""
        definition = submit.definition
        target = definition.get_target(submit.job_input)
        await self.lock_target(submit, target, session)
        earlier_job_id = await self.find_earlier_job_id(submit, target, session)
        if earlier_job_id is not None:
            logger.info(
                "Declined a submit of `%s` for the tenant %s: the submitted job %s on the same target has not ended",
                definition.name,
                submit.tenant,
                earlier_job_id,
            )
            return SubmitDeclined(earlier_job_id=earlier_job_id)

        job_id = uuid7()
        await self.check_cost(submit, job_id, session)
        await self.accept(submit, job_id, target, session)
        return SubmitAccepted(job_id=job_id)

    async def accept(self, submit: Submit, job_id: UUID, target: str, session: AsyncSession) -> None:
        """Write what an accepted submit leaves, and tell the publishing hook of it."""
        await self.insert_job(submit, job_id, target, session)
        await self.change_publisher.publish(
            session,
            ChangedJob(
                job_id=job_id,
                job_definition_name=submit.definition.name,
                tenant=submit.tenant,
                is_watched=submit.definition.is_watched,
            ),
        )

    async def check_cost(self, submit: Submit, job_id: UUID, session: AsyncSession) -> None:
        """Raise when the usage guard says that the cost of the whole submitted job does not fit."""
        definition = submit.definition
        usage_items = await definition.get_job_usage_items(submit.tenant, submit.job_input, session)
        if not usage_items:
            return
        # Inside the transaction: the usage items come from the host app's rows as the transaction sees them, and the
        # lock on the target keeps the answer to the check before it true. It is one call with a time limit, a setting
        # of a few seconds by default, so the locks are not held for long. `UsageGuard` says what this costs a usage
        # guard that uses the same pool.
        cost_estimate = await call_usage_guard(
            lambda: self.usage_guard.estimate(submit.tenant, make_caller(job_id, definition.kind), usage_items),
            timeout_seconds=self.settings.usage_guard_timeout_seconds,
        )
        if not cost_estimate.fits:
            raise CostDoesNotFitError(cost_summary=cost_estimate.summary)

    @classmethod
    async def lock_target(cls, submit: Submit, target: str, session: AsyncSession) -> None:
        """Lock the job definition's target for the tenant until the transaction ends.

        Two submits on one target so decide one after the other. Two targets with the same hash only wait for each
        other.
        """
        # A JSON array, since no separator between the parts could be told from a text in them.
        lock_name = json.dumps([cls.TARGET_LOCK_PREFIX, submit.tenant, submit.definition.name, target])
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(lock_name, cls.HASH_SEED))))

    @staticmethod
    async def find_earlier_job_id(submit: Submit, target: str, session: AsyncSession) -> UUID | None:
        """Return the ID of the newest unfinished submitted job on the target, or None when there is none."""
        # Without a lock on the job record. The commit step of that submitted job locks the job record first and may
        # then wait for a row that the caller has locked, so a lock here could end in a deadlock.
        return await session.scalar(
            select(job_records.c.id)
            .where(
                job_records.c.tenant == submit.tenant,
                job_records.c.job_definition_name == submit.definition.name,
                job_records.c.target == target,
                job_records.c.status.in_(UNFINISHED_STATUSES),
            )
            .order_by(job_records.c.submitted_at.desc(), job_records.c.id.desc())
            .limit(1)
        )

    @staticmethod
    async def insert_job(submit: Submit, job_id: UUID, target: str, session: AsyncSession) -> None:
        """Write the job record with its first state, and its entry on the tenant's waiting list."""
        definition = submit.definition
        submitted_at = (
            await session.execute(
                insert(job_records)
                .values(
                    id=job_id,
                    job_definition_name=definition.name,
                    tenant=submit.tenant,
                    kind=definition.kind,
                    queue=submit.registered_definition.queue,
                    target=target,
                    is_watched=definition.is_watched,
                    request_id=submit.request_id,
                    submitted_at=DATABASE_TIME,
                    status=JobStatus.PENDING,
                    job_input=submit.stored_input,
                    saved_state=submit.make_stored_first_state(),
                    state_version=definition.state_version,
                )
                .returning(job_records.c.submitted_at)
            )
        ).scalar_one()
        await add_entry(
            session,
            job_id=job_id,
            tenant=submit.tenant,
            kind=definition.kind,
            entered_at=submitted_at,
            due_at=submitted_at,
        )
