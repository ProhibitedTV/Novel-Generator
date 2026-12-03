from datetime import datetime, timedelta

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import get_run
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
