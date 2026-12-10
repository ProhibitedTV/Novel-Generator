from datetime import datetime, timedelta

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus, RunStageAttempt
from novel_generator.repositories import (
    StageAttemptInterrupted, begin_stage_attempt, claim_next_queued_run, complete_stage_attempt,
    fail_stage_attempt, recover_running_runs,
)
from test_autonomous_editorial import make_run


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_late_inference_cannot_replace_an_interrupted_checkpoint(configured_environment, outcome):
    factory = get_session_factory()
    with factory() as former_worker:
        run = make_run(former_worker, chapters=2)
        run.status = RunStatus.QUEUED
        run_id = run.id
        former_worker.commit()
        assert claim_next_queued_run(former_worker, "old").id == run_id
        now = datetime.utcnow()
        run.last_heartbeat_at = now - timedelta(minutes=5)
        attempt = begin_stage_attempt(former_worker, run, chapter_number=1, stage="chapter_draft", provider_name="ollama", model_name="synthetic")
        attempt_id = attempt.id
        former_worker.commit()

        with factory() as new_worker:
            assert recover_running_runs(new_worker, stale_after_seconds=60) == 1
            new_worker.commit()
            assert claim_next_queued_run(new_worker, "new").id == run_id
            new_worker.commit()
            assert new_worker.get(RunStageAttempt, attempt_id).status == "interrupted"

        with pytest.raises(StageAttemptInterrupted):
            if outcome == "success":
                complete_stage_attempt(former_worker, attempt, "late synthetic prose")
            else:
                fail_stage_attempt(former_worker, attempt, RuntimeError("late synthetic error"))
        former_worker.commit()

    with factory() as session:
        saved = session.get(RunStageAttempt, attempt_id)
        assert saved.status == "interrupted" and saved.duration_ms is None
        assert saved.error_type == "WorkerInterrupted"
