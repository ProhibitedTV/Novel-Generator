from datetime import datetime, timedelta

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import (
    begin_stage_attempt, claim_next_queued_run, complete_stage_attempt, get_run, recover_running_runs,
)
from novel_generator.services.provider_errors import ProviderTransportError
from novel_generator.services.run_diagnostics import read_status
from novel_generator.services.run_recovery import release_provider_retries, schedule_provider_retry
from novel_generator.services.worker_heartbeat import publish_heartbeat
from novel_generator.settings import get_settings
from test_autonomous_editorial import make_run


def test_interrupted_run_keeps_checkpoint_through_cooldown_and_reclaim(configured_environment):
    factory = get_session_factory()
    with factory() as session:
        run = make_run(session, chapters=2)
        run.quality_profile = "autonomous"
        run.status = RunStatus.QUEUED
        run_id = run.id
        stored_prose = [chapter.content for chapter in run.chapters]
        session.commit()

    with factory() as session:
        run = claim_next_queued_run(session, "worker-a")
        assert run.id == run_id
        metrics = dict(provider_name="ollama", model_name="synthetic")
        saved = begin_stage_attempt(session, run, chapter_number=1, stage="chapter_draft", **metrics)
        complete_stage_attempt(session, saved, "SYNTHETIC SAVED STAGE OUTPUT")
        interrupted = begin_stage_attempt(session, run, chapter_number=2, stage="chapter_draft", **metrics)
        saved_id, interrupted_id = saved.id, interrupted.id
        run.last_heartbeat_at = datetime.utcnow() - timedelta(minutes=5)
        session.commit()

    with factory() as session:
        assert recover_running_runs(session, stale_after_seconds=60) == 1
        session.commit()
        assert claim_next_queued_run(session, "worker-b").id == run_id
        session.commit()
    assert not publish_heartbeat(factory, run_id, "worker-a", recovery_count=0)

    now = datetime.utcnow()
    with factory() as session:
        run = get_run(session, run_id)
        assert schedule_provider_retry(session, run, get_settings(), ProviderTransportError("Synthetic outage"), now=now)
    with factory() as session:
        status = read_status(session, run_id, stale_after_seconds=60)
        assert status["step"] == "provider_wait" and status["retry_at_utc"]
        assert release_provider_retries(session, now=now + timedelta(seconds=29)) == 0
        assert claim_next_queued_run(session, "worker-c") is None
        assert release_provider_retries(session, now=now + timedelta(seconds=30)) == 1
        assert claim_next_queued_run(session, "worker-c").id == run_id
        session.commit()
    assert publish_heartbeat(factory, run_id, "worker-c", recovery_count=2)
    assert not publish_heartbeat(factory, run_id, "worker-b", recovery_count=1)

    with factory() as session:
        run = get_run(session, run_id)
        assert run.status == RunStatus.RUNNING and run.worker_id == "worker-c"
        assert run.recovery_count == 2
        assert [chapter.content for chapter in run.chapters] == stored_prose
        attempts = {attempt.id: attempt for attempt in run.stage_attempts}
        assert attempts[saved_id].status == "success"
        assert attempts[interrupted_id].status == "interrupted" and attempts[interrupted_id].duration_ms is None
        event_types = [event.event_type for event in run.events]
        for event_type in ("run_requeued", "provider_retry_scheduled", "provider_retry_ready"):
            assert event_types.count(event_type) == 1
