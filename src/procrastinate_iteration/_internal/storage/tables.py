"""The package's tables, for statements in SQLAlchemy Core.

The revisions in `migrations/versions` make the tables, and never import this module. A change here comes with a
revision that makes the same change.

Docs: architecture/migrations.md#the-tables
Docs: architecture/jobs/job-record.md#what-it-holds
Docs: architecture/jobs/fairness.md#the-waiting-list
Docs: architecture/jobs/locks.md#holder-and-fencing-token
"""

from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    ColumnElement,
    DateTime,
    Double,
    ForeignKeyConstraint,
    Index,
    MetaData,
    Named,
    PrimaryKeyConstraint,
    Table,
    Text,
    TypedColumns,
    UniqueConstraint,
    func,
    text,
)

from procrastinate_iteration.submitted_jobs import JobStatus

DATABASE_TIME: ColumnElement[datetime] = func.clock_timestamp(type_=DateTime(timezone=True))
"""The database's time at the moment it is read.

`now()` stands still inside a transaction, so nothing uses it.
"""

UNFINISHED_STATUSES = (JobStatus.PENDING, JobStatus.RUNNING)
"""The statuses in the condition of both indexes on unfinished submitted jobs.

A query that is to use one of them has the same condition.
"""

metadata = MetaData()
"""The package's tables only."""


class JobRecordColumns(TypedColumns):
    id: Named[UUID]

    # As the submit gave them
    job_definition_name: Named[str] = Column(Text)
    tenant: Named[str] = Column(Text)
    kind: Named[str] = Column(Text)
    queue: Named[str] = Column(Text)
    target: Named[str] = Column(Text)
    is_watched: Named[bool]
    request_id: Named[str | None] = Column(Text)
    submitted_at: Named[datetime] = Column(DateTime(timezone=True))

    status: Named[str] = Column(Text)
    # Only while pending
    pending_reason: Named[str | None] = Column(Text)
    usage_guard_reason: Named[str | None] = Column(Text)

    # `json` and not `jsonb`, which would not keep the order of the keys
    job_input: Named[Mapping[str, object]] = Column(JSON())
    saved_state: Named[Mapping[str, object]] = Column(JSON())
    # A host app may make it from a date and a time
    state_version: Named[int] = Column(BigInteger)

    # The last one that a dispatch or a rescue gave
    fencing_token: Named[int] = Column(BigInteger, server_default=text("0"))

    # The progress summary. Both counts of done work are null when the job definition reports none.
    finished_iterations_count: Named[int] = Column(BigInteger, server_default=text("0"))
    procrastinate_jobs_count: Named[int] = Column(BigInteger, server_default=text("0"))
    last_checkpoint_at: Named[datetime | None] = Column(DateTime(timezone=True))
    done_count: Named[int | None] = Column(BigInteger)
    total_count: Named[int | None] = Column(BigInteger)

    # What the limits and the log line of the end read
    external_calls_count: Named[int] = Column(BigInteger, server_default=text("0"))
    temporary_errors_count: Named[int] = Column(server_default=text("0"))
    runs_without_progress_count: Named[int] = Column(server_default=text("0"))
    rescues_count: Named[int] = Column(server_default=text("0"))
    running_time_seconds: Named[float] = Column(Double, server_default=text("0"))
    last_error_kind: Named[str | None] = Column(Text)
    last_error_outcome: Named[str | None] = Column(Text)

    # Only with a terminal status, as `JobEnding` has them
    end_cause: Named[str | None] = Column(Text)
    end_reason: Named[str | None] = Column(Text)
    end_item_name: Named[str | None] = Column(Text)
    end_outcome: Named[str | None] = Column(Text)
    end_limit_name: Named[str | None] = Column(Text)
    end_details: Named[Mapping[str, object] | None] = Column(JSON(none_as_null=True))
    end_saved_state_version: Named[int | None] = Column(BigInteger)


job_records = Table(
    "procrastinate_iteration_job_records",
    metadata,
    JobRecordColumns,
    PrimaryKeyConstraint("id", name="procrastinate_iteration_job_records_pkey"),
)
"""One row per submitted job."""

# Without the target: an index entry has a largest size, and a target has none
Index(
    "procrastinate_iteration_job_records_unfinished_tenant_idx",
    job_records.c.tenant,
    job_records.c.job_definition_name,
    postgresql_where=job_records.c.status.in_(UNFINISHED_STATUSES),
)
Index(
    "procrastinate_iteration_job_records_unfinished_time_idx",
    job_records.c.submitted_at,
    job_records.c.id,
    postgresql_where=job_records.c.status.in_(UNFINISHED_STATUSES),
)


class WaitingEntryColumns(TypedColumns):
    job_id: Named[UUID]
    tenant: Named[str] = Column(Text)
    kind: Named[str] = Column(Text)
    entered_at: Named[datetime] = Column(DateTime(timezone=True))
    # The time of the entry when it does not have to wait
    due_at: Named[datetime] = Column(DateTime(timezone=True))


waiting_entries = Table(
    "procrastinate_iteration_waiting_entries",
    metadata,
    WaitingEntryColumns,
    PrimaryKeyConstraint("job_id", name="procrastinate_iteration_waiting_entries_pkey"),
    ForeignKeyConstraint(["job_id"], [job_records.c.id], name="procrastinate_iteration_waiting_entries_job_id_fkey"),
    # For a run of the dispatcher over all tenants
    Index("procrastinate_iteration_waiting_entries_due_at_idx", "due_at", "job_id"),
    # For a run for one tenant, and for its next wake-up
    Index("procrastinate_iteration_waiting_entries_tenant_due_at_idx", "tenant", "due_at", "job_id"),
)
"""The waiting lists of all tenants.

The primary key keeps a submitted job to one entry.
"""


class PermitColumns(TypedColumns):
    job_id: Named[UUID]
    tenant: Named[str] = Column(Text)
    kind: Named[str] = Column(Text)
    procrastinate_job_id: Named[int] = Column(BigInteger)
    fencing_token: Named[int] = Column(BigInteger)


permits = Table(
    "procrastinate_iteration_permits",
    metadata,
    PermitColumns,
    PrimaryKeyConstraint("job_id", name="procrastinate_iteration_permits_pkey"),
    ForeignKeyConstraint(["job_id"], [job_records.c.id], name="procrastinate_iteration_permits_job_id_fkey"),
    UniqueConstraint("procrastinate_job_id", name="procrastinate_iteration_permits_procrastinate_job_id_key"),
)
"""The permits that are held, each with its holder: the Procrastinate job and its fencing token."""


class WakeUpColumns(TypedColumns):
    tenant: Named[str] = Column(Text)
    due_at: Named[datetime] = Column(DateTime(timezone=True))
    # Null only inside the transaction that writes the row, before the Procrastinate job is deferred
    procrastinate_job_id: Named[int | None] = Column(BigInteger)


wake_ups = Table(
    "procrastinate_iteration_wake_ups",
    metadata,
    WakeUpColumns,
    PrimaryKeyConstraint("tenant", name="procrastinate_iteration_wake_ups_pkey"),
)
"""The one pending wake-up of each tenant that has one."""
