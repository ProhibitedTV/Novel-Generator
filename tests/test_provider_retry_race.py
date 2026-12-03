from datetime import datetime, timedelta

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import get_run, record_event
from novel_generator.services.provider_errors import ProviderTransportError
from novel_generator.services.run_recovery import release_provider_retries, schedule_provider_retry
from novel_generator.services.state import request_run_cancellation
from novel_generator.settings import get_settings
from test_autonomous_editorial import PROSE, make_run


@pytest.mark.parametrize("change", ["released", "canceled", "rescheduled"])
def test_worker_cannot_release_a_stale_provider_retry(configured_environment, monkeypatch, change):
    start = datetime(2026, 12, 3, 12)
    due = start + timedelta(minutes=10)
    factory = get_session_factory()
    with factory() as setup:
        run = make_run(setup)
        run_id = run.id
        assert schedule_provider_retry(setup, run, get_settings(), ProviderTransportError("offline"), now=start)

    with factory() as delayed, factory() as first:
        original = delayed.scalar
        interleaved = False

        def read_then_change(*args, **kwargs):
            nonlocal interleaved
            observed = original(*args, **kwargs)
            if not interleaved:
                interleaved = True
                if change == "released":
                    assert release_provider_retries(first, now=due) == 1
                elif change == "canceled":
                    request_run_cancellation(first, get_run(first, run_id))
                else:
                    current = get_run(first, run_id)
                    assert schedule_provider_retry(
                        first, current, get_settings(), ProviderTransportError("still offline"), now=due
                    )
                first.commit()
            return observed

        monkeypatch.setattr(delayed, "scalar", read_then_change)
        assert release_provider_retries(delayed, now=due) == 0
        delayed.commit()
        assert interleaved

    with factory() as check:
        result = get_run(check, run_id)
        assert result.chapters[0].content == PROSE
        events = [event for event in result.events if event.event_type == "provider_retry_ready"]
        assert len(events) == (1 if change == "released" else 0)
        if change == "canceled":
            assert result.status == RunStatus.CANCELED
        if change == "rescheduled":
            assert result.current_step == "provider_wait"


@pytest.mark.parametrize(("retry_at", "attempt"), [
    ("0001-01-01T00:00:00+14:00", 1),
    ("2026-12-03T18:30:00", True),
    ("2026-12-03T18:30:00", 0),
    ("2026-12-03T18:30:00", -2),
])
def test_bad_schedule_does_not_stop_other_ready_runs(configured_environment, retry_at, attempt):
    factory = get_session_factory()
    with factory() as session:
        bad = make_run(session)
        bad.status, bad.current_step = RunStatus.QUEUED, "provider_wait"
        recorded_prose = bad.chapters[0].content
        record_event(session, bad, "provider_retry_scheduled", {"retry_at": retry_at, "attempt": attempt})

        good = make_run(session)
        good.status, good.current_step = RunStatus.QUEUED, "provider_wait"
        record_event(session, good, "provider_retry_scheduled", {
            "retry_at": "2026-12-03T18:30:00+00:00", "attempt": 1,
        })
        session.commit()
        assert release_provider_retries(session, now=datetime(2026, 12, 3, 19)) == 1
        session.commit()
        assert bad.status == RunStatus.FAILED and bad.current_step == "failed"
        assert bad.chapters[0].content == recorded_prose
        assert [ev.event_type for ev in bad.events].count("provider_retry_invalid") == 1
        assert good.status == RunStatus.QUEUED and good.current_step == "queued"
        assert [ev.event_type for ev in good.events].count("provider_retry_ready") == 1
