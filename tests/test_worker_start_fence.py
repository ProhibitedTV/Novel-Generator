import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import claim_next_queued_run, get_run, recover_running_runs
from novel_generator.services.worker_heartbeat import publish_heartbeat
from novel_generator.services import runner
from novel_generator.settings import get_settings
from test_autonomous_editorial import make_run


class StopPoll(Exception):
    pass


@pytest.mark.parametrize("transition", ["same_owner", "replacement", "canceled", "same_id_new_claim"])
def test_worker_checks_the_claim_is_current_before_inference(configured_environment, monkeypatch, transition):
    factory = get_session_factory()
    with factory() as session:
        run = make_run(session)
        run.status = RunStatus.QUEUED
        run_id = run.id
        original = [chapter.content for chapter in run.chapters]
        session.commit()
    real_claim = runner.claim_next_queued_run
    polls = []
    providers = []
    started = []

    def claim_once(session, worker_id):
        if polls:
            raise StopPoll()
        polls.append(worker_id)
        return real_claim(session, worker_id=worker_id)

    def provider_configs(session, settings):
        if transition != "same_owner":
            with factory() as other:
                run = get_run(other, run_id)
                assert run.status == RunStatus.RUNNING and run.worker_id == polls[0]
                if transition == "same_id_new_claim":
                    assert recover_running_runs(other) == 1
                    other.commit()
                    newest = claim_next_queued_run(other, polls[0])
                    assert newest.id == run_id and newest.recovery_count == 1
                    other.commit()
                    return {}
                run.worker_id = "replacement-worker" if transition == "replacement" else None
                if transition == "canceled":
                    run.status = RunStatus.CANCELED
                other.commit()
        return {}

    def fake_provider(settings, configs):
        providers.append(configs)
        return object()

    def fake_process(session, run, settings, client):
        started.append(run.id)

    monkeypatch.setattr(runner, "build_session_factory", lambda settings: factory)
    monkeypatch.setattr(runner, "install_generation_runtime", lambda: 0)
    monkeypatch.setattr(runner, "claim_next_queued_run", claim_once)
    monkeypatch.setattr(runner, "ensure_provider_configs", provider_configs)
    monkeypatch.setattr(runner, "ProviderManager", fake_provider)
    monkeypatch.setattr(runner, "process_run_safe", fake_process)

    with pytest.raises(StopPoll):
        runner.run_worker_loop(get_settings())

    assert started == ([run_id] if transition == "same_owner" else [])
    assert len(providers) == (1 if transition == "same_owner" else 0)
    with factory() as session:
        run = get_run(session, run_id)
        assert [chapter.content for chapter in run.chapters] == original
        if transition == "replacement":
            assert run.worker_id == "replacement-worker"
        if transition == "canceled":
            assert run.status == RunStatus.CANCELED


def test_pulse_rejects_an_old_claim_even_if_worker_id_was_reused(configured_environment):
    factory = get_session_factory()
    with factory() as session:
        run = make_run(session)
        run.status = RunStatus.QUEUED
        run_id = run.id
        session.commit()
        assert claim_next_queued_run(session, "reused").recovery_count == 0
        session.commit()
        assert recover_running_runs(session) == 1
        session.commit()
        claimed = claim_next_queued_run(session, "reused")
        assert claimed.recovery_count == 1
        expected_heartbeat = claimed.last_heartbeat_at
        session.commit()

    assert not publish_heartbeat(factory, run_id, "reused", recovery_count=0)
    with factory() as session:
        assert get_run(session, run_id).last_heartbeat_at == expected_heartbeat
    assert publish_heartbeat(factory, run_id, "reused", recovery_count=1)
