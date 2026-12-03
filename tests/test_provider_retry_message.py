from datetime import datetime, timedelta

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import get_run
from novel_generator.services.ollama import OllamaClient
from novel_generator.services.provider_errors import ProviderTransportError
from novel_generator.services.run_recovery import schedule_provider_retry
from novel_generator.settings import get_settings
from test_api import create_project_and_run


@pytest.mark.parametrize("detail, marker", [
    ("Bearer FIXTURE_ACCESS_VALUE refused", "FIXTURE_ACCESS_VALUE"),
    ("proxy https://account:FIXTURE_PASSWORD@provider.invalid cannot connect", "FIXTURE_PASSWORD"),
    ("backend rejected request: api_key=FIXTURE_API_KEY", "FIXTURE_API_KEY"),
])
def test_cooldown_persists_a_redacted_operator_message(client, monkeypatch, detail, marker):
    monkeypatch.setattr(OllamaClient, "list_models", lambda self: ["test-model"])
    _, run_id = create_project_and_run(client, quality_profile="autonomous")
    now = datetime(2030, 1, 2)
    with get_session_factory()() as session:
        run = get_run(session, run_id)
        run.status = RunStatus.RUNNING
        session.commit()
        assert schedule_provider_retry(session, run, get_settings(), ProviderTransportError(detail), now=now)
        assert run.status == RunStatus.QUEUED and run.current_step == "provider_wait"
        event = next(e for e in run.events if e.event_type == "provider_retry_scheduled")
        assert event.payload["retry_at"] == (now + timedelta(seconds=30)).isoformat()
        for message in (run.error_message, event.payload["message"]):
            assert marker not in message
            assert "[redacted]" in message
            assert "automatic retry" in message

    for endpoint in (f"/api/runs/{run_id}", f"/api/runs/{run_id}/event-history"):
        response = client.get(endpoint)
        assert response.status_code == 200
        assert marker not in response.text
        assert "[redacted]" in response.text
