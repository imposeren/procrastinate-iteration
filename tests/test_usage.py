"""Tests of the values that a usage guard gets, and of the call recorders that note them.

Docs: architecture/usage-guard.md
Docs: architecture/jobs/loop.md#the-call-recorder
"""

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from procrastinate_iteration._internal.loop.call_recording import JobIterationCallRecorder
from procrastinate_iteration.errors import CallOutcome, PermanentError, TemporaryError
from procrastinate_iteration.usage_guard import CallRecorder, NotNow, RecordedCall

CUT_TIMEOUT_S = 0.02


def assert_cut_by_loop(call: RecordedCall) -> None:
    assert isinstance(call.error, TemporaryError)
    assert call.error.outcome is CallOutcome.UNKNOWN
    assert not call.has_unknown_result


# ---- Main cases ----


@pytest.mark.main_case
def test_recorder_notes_calls_in_their_order():
    recorder = CallRecorder()

    with recorder.record("crm.contacts_page"):
        pass
    with recorder.record("crm.notes_page"):
        pass

    assert recorder.calls == (
        RecordedCall(operation_code="crm.contacts_page"),
        RecordedCall(operation_code="crm.notes_page"),
    )


@pytest.mark.main_case
def test_open_call_is_noted_with_unknown_result():
    recorder = CallRecorder()

    with recorder.record("crm.contacts_page"):
        calls_during_call = recorder.calls

    assert calls_during_call == (RecordedCall(operation_code="crm.contacts_page", has_unknown_result=True),)


@pytest.mark.main_case
def test_typed_error_is_noted_and_passes_through():
    recorder = CallRecorder()
    error = PermanentError(reason="contact-deleted")

    with pytest.raises(PermanentError) as error_info, recorder.record("crm.contact"):
        raise error

    assert error_info.value is error
    assert recorder.calls == (RecordedCall(operation_code="crm.contact", error=error),)


@pytest.mark.main_case
def test_other_exception_is_noted_as_unknown_result_and_passes_through():
    recorder = CallRecorder()

    with pytest.raises(KeyError), recorder.record("crm.contact"):
        raise KeyError("id")

    assert recorder.calls == (RecordedCall(operation_code="crm.contact", has_unknown_result=True),)


@pytest.mark.main_case
def test_cut_by_loop_is_noted_for_each_gathered_call_that_it_cancelled():
    async def run_job_iteration() -> tuple[RecordedCall, ...]:
        timeout = asyncio.timeout(CUT_TIMEOUT_S)
        recorder = JobIterationCallRecorder(timeout)

        async def call_too_long(operation_code: str) -> None:
            with recorder.record(operation_code):
                await asyncio.Event().wait()

        with pytest.raises(TimeoutError):
            async with timeout:
                with recorder.record("crm.account"):
                    pass
                await asyncio.gather(call_too_long("crm.contacts_page"), call_too_long("crm.notes_page"))
        return recorder.calls

    finished_call, *cut_calls = asyncio.run(run_job_iteration())

    assert finished_call == RecordedCall(operation_code="crm.account")
    for call, operation_code in zip(cut_calls, ["crm.contacts_page", "crm.notes_page"], strict=True):
        assert call.operation_code == operation_code
        assert_cut_by_loop(call)


# ---- Side cases ----


@pytest.mark.side_case
def test_recorded_call_with_unknown_result_has_no_typed_error():
    with pytest.raises(ValueError, match="A call with a typed error has no unknown result"):
        RecordedCall(
            operation_code="crm.contacts_page",
            error=TemporaryError(outcome=CallOutcome.UNKNOWN),
            has_unknown_result=True,
        )


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("arguments", "error_text"),
    [
        pytest.param(
            {"retry_at": 1767225600, "reason": "low-budget"},
            "`retry_at` has to be of the type `datetime`, not `int`",
            id="retry-time",
        ),
        pytest.param(
            {"retry_at": datetime(2026, 1, 1, tzinfo=UTC), "reason": None},
            "`reason` has to be of the type `str`, not `NoneType`",
            id="reason",
        ),
    ],
)
def test_not_now_refuses_argument_of_wrong_type(arguments: dict[str, Any], error_text: str):
    with pytest.raises(TypeError) as error_info:
        NotNow(**arguments)

    assert str(error_info.value) == error_text


@pytest.mark.side_case
def test_not_now_refuses_retry_time_without_time_zone():
    with pytest.raises(ValueError) as error_info:
        NotNow(retry_at=datetime(2026, 1, 1), reason="low-budget")

    assert str(error_info.value) == "`retry_at` has to have a time zone"


@pytest.mark.side_case
def test_new_recorder_holds_no_call():
    recorder = CallRecorder()

    assert recorder.calls == ()


@pytest.mark.side_case
def test_cancelled_call_outside_job_scheduler_has_unknown_result():
    recorder = CallRecorder()

    async def call_too_long() -> None:
        async with asyncio.timeout(CUT_TIMEOUT_S):
            with recorder.record("crm.contact"):
                await asyncio.Event().wait()

    with pytest.raises(TimeoutError):
        asyncio.run(call_too_long())

    assert recorder.calls == (RecordedCall(operation_code="crm.contact", has_unknown_result=True),)


@pytest.mark.side_case
def test_call_still_open_after_cut_by_loop_is_noted_as_cut():
    async def run_job_iteration() -> tuple[RecordedCall, ...]:
        timeout = asyncio.timeout(CUT_TIMEOUT_S)
        recorder = JobIterationCallRecorder(timeout)
        may_end = asyncio.Event()

        async def call_in_own_task() -> None:
            with recorder.record("crm.contacts_page"):
                await may_end.wait()

        with pytest.raises(TimeoutError):
            async with timeout:
                call_task = asyncio.create_task(call_in_own_task())
                # The shield keeps the timeout's cancellation from the call, so the call stays open.
                await asyncio.shield(call_task)
        # Read while the call is still open
        calls = recorder.calls
        may_end.set()
        await call_task
        return calls

    (call,) = asyncio.run(run_job_iteration())

    assert_cut_by_loop(call)


@pytest.mark.side_case
def test_call_cancelled_before_cut_by_loop_keeps_unknown_result():
    async def run_job_iteration() -> tuple[RecordedCall, ...]:
        timeout = asyncio.timeout(None)
        recorder = JobIterationCallRecorder(timeout)
        with pytest.raises(TimeoutError):
            async with timeout:
                # A shorter timeout inside the job iteration cancels the call, while the loop's has not expired.
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(0):
                        with recorder.record("crm.contacts_page"):
                            await asyncio.Event().wait()
                # Only now does the loop's timeout expire.
                timeout.reschedule(asyncio.get_running_loop().time())
                await asyncio.Event().wait()
        return recorder.calls

    calls = asyncio.run(run_job_iteration())

    assert calls == (RecordedCall(operation_code="crm.contacts_page", has_unknown_result=True),)


@pytest.mark.side_case
def test_call_cancelled_from_outside_has_unknown_result():
    async def cancel_job_iteration() -> tuple[RecordedCall, ...]:
        timeout = asyncio.timeout(60)
        recorder = JobIterationCallRecorder(timeout)
        call_started = asyncio.Event()

        async def run_job_iteration() -> None:
            async with timeout:
                with recorder.record("crm.contacts_page"):
                    call_started.set()
                    await asyncio.Event().wait()

        task = asyncio.create_task(run_job_iteration())
        await call_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return recorder.calls

    calls = asyncio.run(cancel_job_iteration())

    assert calls == (RecordedCall(operation_code="crm.contacts_page", has_unknown_result=True),)
