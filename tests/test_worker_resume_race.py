from datetime import datetime

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import claim_next_queued_run, get_run
from novel_generator.routers import api
from novel_generator.services.ollama import OllamaClient
from novel_generator.services.state import resume_failed_run
from test_api import create_project_and_run


@pytest.mark.parametrize("next_state", ["already_queued", "claimed", "failed_again"])
def test_stale_api_resume_cannot_erase_a_newer_transition(client, monkeypatch, next_state):
    monkeypatch.setattr(OllamaClient, "list_models", lambda self: ["test-model"])
    _, run_id = create_project_and_run(client)
    factory = get_session_factory()
    with factory() as session:
        run = get_run(session, run_id)
        run.status = RunStatus.FAILED
        run.current_step = "failed"
        run.completed_at = datetime(2026, 12, 3, 8)
        run.error_message = "First failure"
        session.commit()

    def interleave_then_resume(session, stale):
        assert stale.status == RunStatus.FAILED
        with factory() as other:
            run = get_run(other, run_id)
            resume_failed_run(other, run)
            other.commit()
            if next_state != "already_queued":
                assert claim_next_queued_run(other, "another-worker").id == run_id
                other.commit()
            if next_state == "failed_again":
                run.status, run.current_step = RunStatus.FAILED, "failed"
                run.error_message = "Second failure"
                run.completed_at = datetime(2026, 12, 3, 9)
                other.commit()
        return resume_failed_run(session, stale)

    monkeypatch.setattr(api, "resume_failed_run", interleave_then_resume)
    response = client.post(f"/api/runs/{run_id}/resume")
    assert response.status_code == 409
    assert "changed" in response.json()["detail"]
    with factory() as session:
        run = get_run(session, run_id)
        assert [event.event_type for event in run.events].count("run_resume_queued") == 1
        assert run.recovery_count == 1
        assert run.status == {
            "already_queued": RunStatus.QUEUED, "claimed": RunStatus.RUNNING, "failed_again": RunStatus.FAILED,
        }[next_state]
        if next_state == "claimed":
            assert run.worker_id == "another-worker" and run.last_heartbeat_at is not None
        if next_state == "failed_again":
            assert run.error_message == "Second failure"
            assert run.completed_at == datetime(2026, 12, 3, 9)
