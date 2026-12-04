import pytest
from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import get_run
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
