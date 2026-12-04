from datetime import datetime, timedelta

import pytest
from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import (
    StageAttemptInterrupted, claim_next_queued_run, get_run, recover_running_runs, touch_run_heartbeat,
)
from novel_generator.services import pipeline
from novel_generator.services.provider_errors import ProviderTransportError
from novel_generator.settings import get_settings
from test_autonomous_editorial import make_run


@pytest.mark.parametrize("error", [ProviderTransportError("synthetic interruption"), RuntimeError("synthetic failure")])
@pytest.mark.parametrize("change", ["replacement", "same_worker_new_claim", "none"])
def test_worker_failure_matches_the_current_claim(configured_environment, monkeypatch, error, change):
    factory = get_session_factory()
    with factory() as owner:
        row = make_run(owner, chapters=2)
        row.quality_profile = "autonomous"
        row.status = RunStatus.RUNNING
        row.worker_id = "old-worker"
        row.current_step = "chapter_draft"
        owner.commit()
        row_id = row.id

        def interrupted(*args):
            if change != "none":
                with factory() as replacement:
                    live = get_run(replacement, row_id)
                    if change == "replacement":
                        live.worker_id = "replacement"
                    live.recovery_count += 1
                    replacement.commit()
            raise error

        monkeypatch.setattr(pipeline, "process_run", interrupted)
        pipeline.process_run_safe(owner, row, get_settings(), object())
    with factory() as session:
        live = get_run(session, row_id)
        if change == "none":
            assert live.worker_id is None
            assert live.status == (RunStatus.QUEUED if isinstance(error, ProviderTransportError) else RunStatus.FAILED)
        else:
            assert live.worker_id == ("replacement" if change == "replacement" else "old-worker")
            assert live.status == RunStatus.RUNNING
            assert live.recovery_count == 1
            assert not any(e.event_type in ("provider_retry_scheduled", "run_failed") for e in live.events)


@pytest.mark.parametrize("failure", [ProviderTransportError("late outage"), RuntimeError("late error")])
def test_failed_stale_worker_cannot_change_reclaimed_run(configured_environment, monkeypatch, failure):
    factory = get_session_factory()
    with factory() as session:
        run = make_run(session, chapters=2)
        run.quality_profile = "autonomous"
        run.status = RunStatus.QUEUED
        run_id = run.id
        session.commit()
        assert claim_next_queued_run(session, "old").id == run_id
        run.last_heartbeat_at = datetime.utcnow() - timedelta(minutes=5)
        session.commit()
        original = run.chapters[0].content
        def interrupted(*args):
            run.chapters[0].content = "Synthetic stale prose that must never be committed."
            with factory() as takeover:
                assert recover_running_runs(takeover, stale_after_seconds=60) == 1
                takeover.commit()
                assert claim_next_queued_run(takeover, "new").id == run_id
                takeover.commit()
            raise failure
        monkeypatch.setattr(pipeline, "process_run", interrupted)
        pipeline.process_run_safe(session, run, get_settings(), object())
    with factory() as session:
        run = get_run(session, run_id)
        assert run.status == RunStatus.RUNNING
        assert run.worker_id == "new"
        assert run.recovery_count == 1 and run.chapters[0].content == original
        assert not any(e.event_type in {"provider_retry_scheduled", "run_failed"} for e in run.events)

def test_processing_heartbeat_rolls_back_old_work_after_real_takeover(configured_environment):
    factory = get_session_factory()
    with factory() as old:
        run = make_run(old, chapters=2)
        run.status = RunStatus.QUEUED
        run_id, prose = run.id, run.chapters[0].content
        old.commit()
        assert claim_next_queued_run(old, "reused-worker").recovery_count == 0
        old.commit()
        run.chapters[0].content = "Synthetic unsaved prose from the stale worker."

        with factory() as replacement:
            assert recover_running_runs(replacement) == 1
            replacement.commit()
            newer = claim_next_queued_run(replacement, "reused-worker")
            expected_heartbeat = newer.last_heartbeat_at
            assert newer.recovery_count == 1
            replacement.commit()

        with pytest.raises(StageAttemptInterrupted):
            touch_run_heartbeat(old, run)
        old.commit()

    with factory() as session:
        final = get_run(session, run_id)
        assert final.recovery_count == 1
        assert final.last_heartbeat_at == expected_heartbeat
        assert final.chapters[0].content == prose
