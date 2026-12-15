from datetime import datetime, timedelta
import subprocess
import sys
import time

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import RunStatus
from novel_generator.repositories import get_run, begin_stage_attempt, complete_stage_attempt
from novel_generator.services.runner import recover_incomplete_runs
from novel_generator.services.worker_lease import exclusive_worker_lease
from novel_generator.settings import get_settings, Settings
from test_autonomous_editorial import make_run


def test_exclusive_startup_recovers_fresh_checkpoint_without_changing_prose(configured_environment):
    settings = get_settings().model_copy(update={"worker_exclusive": True})
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        run.status = RunStatus.RUNNING
        run.worker_id = "exited-worker:1"
        run.last_heartbeat_at = datetime.utcnow()
        before = [(c.content, c.summary, c.qa_notes, c.status) for c in run.chapters]
        run_id = run.id
        session.commit()
    with exclusive_worker_lease(settings) as owner:
        assert owner
        recover_incomplete_runs(settings, exclusive_owner=owner)
    with get_session_factory()() as session:
        run = get_run(session, run_id)
        assert run.status == RunStatus.QUEUED and run.worker_id is None
        assert before == [(c.content, c.summary, c.qa_notes, c.status) for c in run.chapters]
        assert run.events[-1].payload["recovery_reason"] == "exclusive_worker_startup"


def test_default_startup_retains_fresh_other_owner_even_when_flag_is_set(configured_environment):
    settings = get_settings().model_copy(update={"worker_exclusive": True})
    with get_session_factory()() as session:
        run = make_run(session)
        run.status = RunStatus.RUNNING; run.worker_id = "live-other-worker:1"
        run.last_heartbeat_at = datetime.utcnow(); run_id = run.id; session.commit()
    # Configuration alone is insufficient: startup must actually acquire ownership.
    recover_incomplete_runs(settings)
    with get_session_factory()() as session:
        run = get_run(session, run_id)
        assert run.status == RunStatus.RUNNING and run.worker_id == "live-other-worker:1"


def test_competing_worker_cannot_lock_then_can_after_owner_exit(tmp_path):
    settings = Settings(database_url=f"sqlite:///{(tmp_path / 'book.db').as_posix()}", worker_exclusive=True)
    child_code = """
import sys
from novel_generator.settings import Settings
from novel_generator.services.worker_lease import exclusive_worker_lease
try:
    with exclusive_worker_lease(Settings(database_url=sys.argv[1],worker_exclusive=True)):
        print('owned',flush=True)
        sys.stdin.readline()
except RuntimeError:
    print('blocked',flush=True)
    sys.exit(23)
"""
    with exclusive_worker_lease(settings):
        child = subprocess.run([sys.executable,"-c",child_code,settings.database_url],input="\n",text=True,capture_output=True,timeout=15)
        assert child.returncode == 23 and "blocked" in child.stdout
    child = subprocess.Popen([sys.executable,"-c",child_code,settings.database_url],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        assert child.stdout.readline().strip() == "owned"
        with pytest.raises(RuntimeError,match="Another exclusive worker"):
            with exclusive_worker_lease(settings):
                pytest.fail("Stole live owner")
        child.kill(); child.wait(timeout=10)
        # Confirm eventual release after forced exit, not same-instant timing.
        # Under Windows load, a waitable exited process can still be followed by
        # a transient lock denial. Live-owner rejection above remains immediate.
        deadline = time.monotonic() + 5
        while True:
            try:
                with exclusive_worker_lease(settings) as owned:
                    assert owned
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    finally:
        if child.poll() is None:
            child.kill(); child.wait(timeout=10)
        child.stdin.close(); child.stdout.close(); child.stderr.close()


def test_disabled_ownership_creates_no_file_and_remote_database_is_rejected(tmp_path):
    settings=Settings(database_url=f"sqlite:///{(tmp_path / 'book.db').as_posix()}")
    with exclusive_worker_lease(settings) as owned:
        assert not owned
    assert not list(tmp_path.iterdir())
    for url in ("sqlite:///:memory:","postgresql://localhost/books", "sqlite:///file:book.db?uri=true"):
        with pytest.raises(RuntimeError,match="local SQLite"):
            with exclusive_worker_lease(Settings(database_url=url,worker_exclusive=True)):
                pytest.fail("Unsupported ownership")


def test_fresh_interrupted_cancellation_is_honored_instead_of_stranded(configured_environment):
    settings = get_settings().model_copy(update={"worker_exclusive": True})
    with get_session_factory()() as session:
        run = make_run(session)
        run.status = RunStatus.RUNNING; run.last_heartbeat_at = datetime.utcnow()
        run.cancel_requested = True; run_id = run.id; before = run.chapters[0].content; session.commit()
    with exclusive_worker_lease(settings) as owner:
        recover_incomplete_runs(settings, exclusive_owner=owner)
    with get_session_factory()() as session:
        run = get_run(session, run_id)
        assert run.status == RunStatus.CANCELED and run.current_step == "canceled"
        assert run.chapters[0].content == before and run.completed_at is not None


@pytest.mark.parametrize('mode', ['exclusive', 'stale', 'canceled', 'live_other_owner'])
def test_recovery_closes_only_abandoned_attempts_and_keeps_saved_results(configured_environment, mode):
    settings = get_settings()
    with get_session_factory()() as session:
        run = make_run(session)
        run.status = RunStatus.RUNNING
        run.last_heartbeat_at = datetime.utcnow() - timedelta(days=1) if mode == 'stale' else datetime.utcnow()
        run.cancel_requested = mode == 'canceled'
        kwargs = dict(stage='autonomous_review', chapter_number=1, provider_name='ollama', model_name='reviewer')
        saved = begin_stage_attempt(session, run, **kwargs)
        complete_stage_attempt(session, saved, 'saved verdict')
        pending = begin_stage_attempt(session, run, **kwargs, metadata={'source_hash': 'unchanged'})
        run_id = run.id
        saved_id, pending_id = saved.id, pending.id
        prose = run.chapters[0].content
        session.commit()
    recover_incomplete_runs(settings, exclusive_owner=mode in {'exclusive', 'canceled'})
    with get_session_factory()() as session:
        run = get_run(session, run_id)
        attempts = {a.id: a for a in run.stage_attempts}
        assert attempts[saved_id].status == 'success'
        assert attempts[saved_id].output_chars == len('saved verdict')
        pending = attempts[pending_id]
        assert run.chapters[0].content == prose
        if mode == 'live_other_owner':
            assert pending.status == 'running' and pending.completed_at is None
            assert run.status == RunStatus.RUNNING
        else:
            assert pending.status == 'interrupted' and pending.completed_at is not None
            assert pending.error_type == 'WorkerInterrupted' and pending.duration_ms is None
            assert pending.attempt_metadata['source_hash'] == 'unchanged'
            assert run.events[-1].payload['interrupted_stage_attempts'] == 1
            # Repeating recovery for an already queued/canceled run is a no-op.
            assert run.status == (RunStatus.CANCELED if mode == 'canceled' else RunStatus.QUEUED)
            finished_at = pending.completed_at
    recover_incomplete_runs(settings, exclusive_owner=True)
    if mode != 'live_other_owner':
        with get_session_factory()() as session:
            run = get_run(session, run_id)
            assert next(a for a in run.stage_attempts if a.id == pending_id).completed_at == finished_at


def test_worker_heartbeat_is_scoped_to_live_owner_and_preserves_run_content(configured_environment):
    from novel_generator.services.worker_heartbeat import publish_heartbeat
    factory = get_session_factory()
    now = datetime.utcnow()
    with factory() as session:
        run = make_run(session)
        run.status = RunStatus.RUNNING
        run.worker_id = "worker-a"
        run.last_heartbeat_at = now - timedelta(hours=2)
        run_id = run.id
        prose = run.chapters[0].content
        session.commit()
        updated_at = run.updated_at
    assert not publish_heartbeat(factory, run_id, "worker-b", recovery_count=0, now=now)
    assert publish_heartbeat(factory, run_id, "worker-a", recovery_count=0, now=now)
    with factory() as session:
        run = get_run(session, run_id)
        assert run.last_heartbeat_at == now
        assert run.updated_at == updated_at
        assert run.chapters[0].content == prose
        run.status = RunStatus.COMPLETED
        session.commit()
    assert not publish_heartbeat(factory, run_id, "worker-a", recovery_count=0, now=now + timedelta(seconds=30))
    with factory() as session:
        assert get_run(session, run_id).last_heartbeat_at == now


def test_worker_heartbeat_continues_while_processing_and_stops_on_exit(configured_environment, monkeypatch):
    from threading import Event
    from novel_generator.services import worker_heartbeat
    factory = get_session_factory()
    with factory() as session:
        run = make_run(session)
        run.status = RunStatus.RUNNING
        run.worker_id = "worker-a"
        run.last_heartbeat_at = datetime.utcnow() - timedelta(hours=2)
        run_id = run.id
        session.commit()
    pulsed = Event()
    real_publish = worker_heartbeat.publish_heartbeat
    def observe(*args, **kwargs):
        result = real_publish(*args, **kwargs)
        if result:
            pulsed.set()
        return result
    monkeypatch.setattr(worker_heartbeat, "publish_heartbeat", observe)
    with worker_heartbeat.maintain_worker_heartbeat(factory, run_id, "worker-a", recovery_count=0, interval_seconds=0.01):
        assert pulsed.wait(5)
        # A slow inference with no new model output still has a fresh owner.
        with factory() as session:
            assert get_run(session, run_id).last_heartbeat_at > datetime.utcnow() - timedelta(seconds=10)
    with factory() as session:
        saved = get_run(session, run_id).last_heartbeat_at
    time.sleep(0.05)
    with factory() as session:
        assert get_run(session, run_id).last_heartbeat_at == saved
