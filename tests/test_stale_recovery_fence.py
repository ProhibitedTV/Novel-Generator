from datetime import datetime, timedelta

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import begin_stage_attempt, get_run, recover_running_runs
from novel_generator.services.worker_heartbeat import publish_heartbeat
from test_autonomous_editorial import make_run


@pytest.mark.parametrize("transition", ["heartbeat", "new_owner", "completed", "cancel_requested"])
def test_recovery_leaves_a_changed_candidate_untouched(configured_environment, monkeypatch, transition):
    factory = get_session_factory()
    current = datetime.utcnow()
    with factory() as session:
        run = make_run(session)
        run.status = RunStatus.RUNNING
        run.worker_id = "original"
        run.last_heartbeat_at = current - timedelta(days=1)
        attempt = begin_stage_attempt(
            session, run, stage="draft", chapter_number=1, provider_name="ollama", model_name="fixture",
        )
        run_id, attempt_id = run.id, attempt.id
        session.commit()

    with factory() as recovery:
        real_scalars = recovery.scalars
        fired = False

        def interleave(stmt, *args, **kwargs):
            nonlocal fired
            rows = real_scalars(stmt, *args, **kwargs)
            if fired:
                return rows
            fired = True
            candidates = list(rows)
            assert [row.id for row in candidates] == [run_id]
            if transition == "heartbeat":
                assert publish_heartbeat(factory, run_id, "original", recovery_count=0, now=current)
            else:
                with factory() as other:
                    run = get_run(other, run_id)
                    if transition == "new_owner":
                        run.worker_id = "replacement"
                    elif transition == "completed":
                        run.status = RunStatus.COMPLETED
                    else:
                        run.cancel_requested = True
                    other.commit()
            return iter(candidates)

        with monkeypatch.context() as patch:
            patch.setattr(recovery, "scalars", interleave)
            assert recover_running_runs(recovery, stale_after_seconds=60) == 0
            recovery.commit()
        assert fired

    with factory() as session:
        run = get_run(session, run_id)
        assert run.status == (RunStatus.COMPLETED if transition == "completed" else RunStatus.RUNNING)
        assert run.worker_id == ("replacement" if transition == "new_owner" else "original")
        assert run.cancel_requested == (transition == "cancel_requested")
        assert run.recovery_count == 0
        assert next(a for a in run.stage_attempts if a.id == attempt_id).status == "running"
        assert not any(e.event_type == "run_requeued" for e in run.events)

    if transition == "cancel_requested":
        with factory() as recovery:
            assert recover_running_runs(recovery, stale_after_seconds=60) == 1
            recovery.commit()
        with factory() as session:
            assert get_run(session, run_id).status == RunStatus.CANCELED
