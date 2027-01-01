"""Create the job records, the waiting list, the permits and the wake-ups.

The revision imports nothing of the package, whose tables change after it.

Docs: architecture/migrations.md#the-revisions
"""

import sqlalchemy as sa
from alembic import op

revision = "procrastinate_iteration_0001"
down_revision = None
branch_labels = ("procrastinate_iteration",)
depends_on = None


def upgrade() -> None:
    """Create the four tables with their indexes."""
    is_unfinished = sa.text("status IN ('pending', 'running')")

    op.create_table(
        "procrastinate_iteration_job_records",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_definition_name", sa.Text(), nullable=False),
        sa.Column("tenant", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("queue", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("is_watched", sa.Boolean(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("pending_reason", sa.Text(), nullable=True),
        sa.Column("usage_guard_reason", sa.Text(), nullable=True),
        sa.Column("job_input", sa.JSON(), nullable=False),
        sa.Column("saved_state", sa.JSON(), nullable=False),
        sa.Column("state_version", sa.BigInteger(), nullable=False),
        sa.Column("fencing_token", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("finished_iterations_count", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("procrastinate_jobs_count", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_checkpoint_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("done_count", sa.BigInteger(), nullable=True),
        sa.Column("total_count", sa.BigInteger(), nullable=True),
        sa.Column("external_calls_count", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("temporary_errors_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("runs_without_progress_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("rescues_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("running_time_seconds", sa.Double(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_error_kind", sa.Text(), nullable=True),
        sa.Column("last_error_outcome", sa.Text(), nullable=True),
        sa.Column("end_cause", sa.Text(), nullable=True),
        sa.Column("end_reason", sa.Text(), nullable=True),
        sa.Column("end_item_name", sa.Text(), nullable=True),
        sa.Column("end_outcome", sa.Text(), nullable=True),
        sa.Column("end_limit_name", sa.Text(), nullable=True),
        sa.Column("end_details", sa.JSON(), nullable=True),
        sa.Column("end_saved_state_version", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="procrastinate_iteration_job_records_pkey"),
    )
    op.create_index(
        "procrastinate_iteration_job_records_unfinished_tenant_idx",
        "procrastinate_iteration_job_records",
        ["tenant", "job_definition_name"],
        postgresql_where=is_unfinished,
    )
    op.create_index(
        "procrastinate_iteration_job_records_unfinished_time_idx",
        "procrastinate_iteration_job_records",
        ["submitted_at", "id"],
        postgresql_where=is_unfinished,
    )

    op.create_table(
        "procrastinate_iteration_waiting_entries",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("tenant", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("entered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("job_id", name="procrastinate_iteration_waiting_entries_pkey"),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["procrastinate_iteration_job_records.id"],
            name="procrastinate_iteration_waiting_entries_job_id_fkey",
        ),
    )
    op.create_index(
        "procrastinate_iteration_waiting_entries_due_at_idx",
        "procrastinate_iteration_waiting_entries",
        ["due_at", "job_id"],
    )
    op.create_index(
        "procrastinate_iteration_waiting_entries_tenant_due_at_idx",
        "procrastinate_iteration_waiting_entries",
        ["tenant", "due_at", "job_id"],
    )

    op.create_table(
        "procrastinate_iteration_permits",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("tenant", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("procrastinate_job_id", sa.BigInteger(), nullable=False),
        sa.Column("fencing_token", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("job_id", name="procrastinate_iteration_permits_pkey"),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["procrastinate_iteration_job_records.id"],
            name="procrastinate_iteration_permits_job_id_fkey",
        ),
        sa.UniqueConstraint("procrastinate_job_id", name="procrastinate_iteration_permits_procrastinate_job_id_key"),
    )

    op.create_table(
        "procrastinate_iteration_wake_ups",
        sa.Column("tenant", sa.Text(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("procrastinate_job_id", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("tenant", name="procrastinate_iteration_wake_ups_pkey"),
    )


def downgrade() -> None:
    """Drop the four tables, with all job records."""
    op.drop_table("procrastinate_iteration_wake_ups")
    op.drop_table("procrastinate_iteration_permits")
    op.drop_table("procrastinate_iteration_waiting_entries")
    op.drop_table("procrastinate_iteration_job_records")
