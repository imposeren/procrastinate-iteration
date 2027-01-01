"""Tests of the checks that the settings object makes.

Docs: architecture/setup.md#allowed-values
"""

import re

import pytest
from pydantic import ValidationError

from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.testing import SettingsForTests

LOWEST_VALUES = {
    "job_iteration_timeout_seconds": 1,
    "job_single_run_timeout_seconds": 1,
    "job_checkpoint_iterations": 1,
    "job_checkpoint_seconds": 1,
    "job_retry_first_delay_seconds": 0,
    "job_retry_delay_growth": 1,
    "job_retry_max_delay_seconds": 0,
    "job_retry_max_jitter_seconds": 0,
    "job_max_temporary_errors": 1,
    "job_max_runs_without_progress": 1,
    "job_max_rescues": 1,
    "latency_sensitive_job_max_wait_seconds": 1,
    "lock_wait_timeout_seconds": 1,
    "usage_guard_timeout_seconds": 1,
    "recovery_publishing_hook_timeout_seconds": 1,
    "recovery_max_delay_seconds": 0,
    "recovery_batch_size": 1,
    "recovery_max_rows_per_run": 1,
    "worker_shutdown_timeout_seconds": 1,
    "worker_slots": 1,
    "worker_poll_interval_seconds": 1,
}


def make_refusal_message(problem: str) -> str:
    """Make the message that Pydantic gives for one problem that the check across the settings finds."""
    return f"Value error, These settings are refused: {problem}"


# ---- Main cases ----


@pytest.mark.main_case
def test_default_settings_are_allowed():
    settings = JobSchedulerSettings()

    assert settings.served_queues == (
        "procrastinate_iteration.batch",
        "procrastinate_iteration.latency",
        "procrastinate_iteration.system",
    )


@pytest.mark.main_case
@pytest.mark.parametrize(
    "refused_setting",
    [
        pytest.param({"recovery_schedule": "secret * * * *"}, id="schedule"),
        pytest.param({"served_queues": "secret"}, id="queues"),
    ],
)
def test_message_of_refused_setting_does_not_show_its_value(refused_setting: dict[str, object]):
    with pytest.raises(ValidationError) as error_info:
        JobSchedulerSettings.model_validate(refused_setting)

    assert "secret" not in str(error_info.value)


# ---- Side cases ----


@pytest.mark.side_case
def test_default_settings_for_tests_are_allowed():
    settings = SettingsForTests()

    assert settings.job_retry_first_delay_seconds == 0


# A stopping worker would otherwise abort job iterations that are still within their time.
@pytest.mark.side_case
def test_job_iteration_timeout_equal_to_shutdown_timeout_is_refused():
    with pytest.raises(ValidationError) as error_info:
        JobSchedulerSettings(job_iteration_timeout_seconds=30, worker_shutdown_timeout_seconds=30)

    assert [error["msg"] for error in error_info.value.errors()] == [
        make_refusal_message("`job_iteration_timeout_seconds` is not below `worker_shutdown_timeout_seconds`")
    ]


@pytest.mark.side_case
def test_recovery_schedule_of_five_fields_with_next_time_is_allowed():
    settings = JobSchedulerSettings(recovery_schedule="*/5 0-6 * * mon")

    assert settings.recovery_schedule == "*/5 0-6 * * mon"


@pytest.mark.side_case
@pytest.mark.parametrize("schedule", ["@hourly", "* * * * * *"])
def test_recovery_schedule_without_exactly_five_fields_is_refused(schedule: str):
    with pytest.raises(ValidationError) as error_info:
        JobSchedulerSettings(recovery_schedule=schedule)

    assert [error["msg"] for error in error_info.value.errors()] == [
        make_refusal_message("`recovery_schedule` does not have exactly five fields")
    ]


@pytest.mark.side_case
def test_malformed_recovery_schedule_is_refused():
    with pytest.raises(ValidationError) as error_info:
        JobSchedulerSettings(recovery_schedule="61 * * * *")

    assert [error["msg"] for error in error_info.value.errors()] == [
        make_refusal_message("`recovery_schedule` is not a valid cron expression")
    ]


@pytest.mark.side_case
def test_lowest_values_are_allowed():
    # Both of these stay above the job iteration timeout, so their own lowest value cannot be used.
    values = LOWEST_VALUES | {"job_single_run_timeout_seconds": 2, "worker_shutdown_timeout_seconds": 2}

    settings = JobSchedulerSettings.model_validate(values)

    assert settings.model_dump(include=set(values)) == values


@pytest.mark.side_case
@pytest.mark.parametrize(("setting_name", "lowest_value"), LOWEST_VALUES.items())
def test_value_below_lowest_one_is_refused(setting_name: str, lowest_value: int):
    with pytest.raises(ValidationError, match=f"{setting_name}\n.*greater than or equal to {lowest_value}"):
        JobSchedulerSettings.model_validate({setting_name: lowest_value - 1})


@pytest.mark.side_case
def test_text_in_place_of_number_is_refused():
    with pytest.raises(ValidationError, match="job_checkpoint_iterations\n.*valid integer"):
        JobSchedulerSettings.model_validate({"job_checkpoint_iterations": "30"})


@pytest.mark.side_case
def test_unknown_setting_is_refused():
    with pytest.raises(ValidationError, match="job_max_rescue\n.*Extra inputs are not permitted"):
        JobSchedulerSettings.model_validate({"job_max_rescue": 3})


@pytest.mark.side_case
def test_one_error_names_every_refused_setting():
    whole_message = (
        "Value error, These settings are refused:"
        " `job_retry_first_delay_seconds` is above `job_retry_max_delay_seconds`;"
        " `recovery_batch_size` is above `recovery_max_rows_per_run`;"
        " `job_iteration_timeout_seconds` is not below `job_single_run_timeout_seconds`;"
        " `job_iteration_timeout_seconds` is not below `worker_shutdown_timeout_seconds`;"
        " `served_queues` lacks `procrastinate_iteration.system`;"
        " `recovery_schedule` has no next time"
    )

    with pytest.raises(ValidationError, match=re.escape(whole_message)):
        JobSchedulerSettings(
            job_retry_first_delay_seconds=61,
            recovery_batch_size=1001,
            job_iteration_timeout_seconds=120,
            served_queues=(),
            recovery_schedule="0 0 31 2 *",
        )
