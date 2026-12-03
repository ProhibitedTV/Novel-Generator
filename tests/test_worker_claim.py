from datetime import datetime

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import claim_next_queued_run, get_run
from novel_generator.services.state import request_run_cancellation
from test_autonomous_editorial import PROSE, make_run


@pytest.mark.parametrize("interruption", ["next_worker", "user_cancel"])
def test_stale_queue_selection_cannot_take_back_run(configured_environment, monkeypatch, interruption):
    factory = get_session_factory()
    started = datetime(2026, 11, 30, 12)
    with factory() as setup:
        run = make_run(setup)
        run.status = RunStatus.QUEUED
        run.current_step = "recovered"
        run.started_at = started
        run_id = run.id
        setup.commit()

    with factory() as contender, factory() as first:
        select = contender.scalar
        intercepted = False

        def interleave(*args, **kwargs):
            nonlocal intercepted
            selected = select(*args, **kwargs)
            if not intercepted:
                # Commit a real second session immediately after the first
                # session has selected its candidate, before it changes it.
                intercepted = True
                if interruption == "next_worker":
                    assert claim_next_queued_run(first, "first").id == run_id
                else:
                    request_run_cancellation(first, get_run(first, run_id))
                first.commit()
            return selected

        monkeypatch.setattr(contender, "scalar", interleave)
        assert claim_next_queued_run(contender, "late") is None
        contender.commit()
        assert intercepted

    with factory() as check:
        final = get_run(check, run_id)
        assert final.started_at == started
        assert final.chapters[0].content == PROSE
        started_events = [event for event in final.events if event.event_type == "run_started"]
        if interruption == "next_worker":
            assert final.worker_id == "first" and final.status == RunStatus.RUNNING
            assert len(started_events) == 1
        else:
            assert final.status == RunStatus.CANCELED
            assert not started_events
