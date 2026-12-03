import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import begin_stage_attempt, complete_stage_attempt, get_run, record_event
from novel_generator.services.ollama import OllamaClient
from test_api import create_project_and_run


@pytest.mark.parametrize("damage", ["attempt_metadata", "provider_metrics", "retry_payload", "causes", "cause_row", "none"])
def test_operational_endpoints_survive_optional_metadata_shape(client, monkeypatch, damage):
    monkeypatch.setattr(OllamaClient, "list_models", lambda self: ["test-model"])
    _, run_id = create_project_and_run(client)
    with get_session_factory()() as session:
        run = get_run(session, run_id)
        run.status = RunStatus.QUEUED
        run.current_step = "provider_wait"
        attempt = begin_stage_attempt(
            session, run, stage="outline", chapter_number=1, provider_name="ollama", model_name="fixture",
        )
        complete_stage_attempt(session, attempt, "SYNTHETIC_PROSE_NOT_FOR_DIAGNOSTICS")
        if damage == "attempt_metadata":
            attempt.attempt_metadata = ["legacy"]
        else:
            metrics = (["legacy"] if damage == "provider_metrics" else {
                "adaptive_policy": "fixture-policy", "effective_context_tokens": 8192,
                "ignored": "SYNTHETIC_PRIVATE_METADATA",
            })
            attempt.attempt_metadata = {"provider_metrics": metrics}
        retry = record_event(session, run, "provider_retry_scheduled", {"retry_at": "2030-01-01T00:00:00"})
        if damage == "retry_payload":
            retry.payload = ["legacy"]
        good_cause = {"type": "TimeoutError", "message": "Retry window open."}
        causes = {"legacy": True} if damage == "causes" else (
            [None, "legacy", good_cause] if damage == "cause_row" else [good_cause])
        record_event(session, run, "run_failed", {"message": "Synthetic outage.", "causes": causes})
        session.commit()

    status = client.get(f"/api/runs/{run_id}/live-status")
    assert status.status_code == 200 and status.headers["cache-control"] == "no-store"
    snapshot = status.json()
    assert snapshot["step"] == "provider_wait"
    if damage in {"attempt_metadata", "provider_metrics"}:
        assert snapshot["last_adaptive_inference"] is None
    else:
        assert snapshot["last_adaptive_inference"]["effective_context_tokens"] == 8192
    assert snapshot["retry_at_utc"] == (None if damage == "retry_payload" else "2030-01-01T00:00:00")
    report = client.get(f"/api/runs/{run_id}/diagnostics")
    assert report.status_code == 200 and report.headers["cache-control"] == "no-store"
    assert "Synthetic outage." in report.text and "SYNTHETIC_PROSE_NOT_FOR_DIAGNOSTICS" not in report.text
    assert "SYNTHETIC_PRIVATE_METADATA" not in report.text
    assert ("Retry window open." in report.text) == (damage != "causes")
