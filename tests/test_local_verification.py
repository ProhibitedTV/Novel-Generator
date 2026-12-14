from types import SimpleNamespace
import json
import pytest
from datetime import datetime

from novel_generator.models import ChapterStatus, RunStatus
from novel_generator.services.local_verification import verification_report
from novel_generator.services.autonomous_editorial import _hash
from novel_generator.services.local_verification import load_project_spec
from novel_generator.services.exports import render_markdown, render_docx


def _run(tmp_path):
    artifacts = []
    for kind in ("markdown", "docx", "qa-report"):
        (tmp_path / kind).write_text("test artifact", encoding="utf-8")
        artifacts.append(SimpleNamespace(kind=kind, relative_path=kind))
    run = SimpleNamespace(
        id="test-run", model_name="local-model", status=RunStatus.COMPLETED, error_message=None,
        project=SimpleNamespace(title='Synthetic test book',story_brief={}),
        requested_chapters=2, target_word_count=1000, min_words_per_chapter=5, max_words_per_chapter=8, artifacts=artifacts,
        events=[SimpleNamespace(event_type="summary_fallback", payload={"chapter_number": 1}, sequence=1, created_at=datetime.utcnow())],
        stage_attempts=[],
        chapters=[SimpleNamespace(chapter_number=number, title=f'Turn {number}', status=ChapterStatus.COMPLETED,
                                  content=f"Some actual prose for section {number}.", summary="Summary", continuity_update={"world_state": "Known"},
                                  qa_notes={}) for number in (1, 2)],
    )
    (tmp_path/'markdown').write_text(render_markdown(run.project,run.chapters),encoding='utf-8')
    render_docx(run.project,run.chapters,tmp_path/'docx')
    return run


def _event(run, kind, payload):
    run.events.append(SimpleNamespace(event_type=kind, payload=payload,
        sequence=len(run.events) + 1, created_at=datetime.utcnow()))


def _accept(run):
    # The synthetic accepted manuscript contains twelve words.
    run.target_word_count = 12
    hashes = {str(c.chapter_number): _hash(c.content) for c in run.chapters}
    def review(scope, numbers, context=None):
        _event(run, 'autonomous_review_completed', {'scope': scope,
            'source_hashes': {str(n): hashes[str(n)] for n in numbers},
            'context_source_hashes': context or {},
            'review': {'reviewed_chapters': numbers, 'plot_coherent': True, 'canon_consistent': True,
                'prose_clean': True, 'ending_complete': True, 'issues': []}})
    for number in (1, 2):
        for scope in ('final_chapter', 'canon_identity', 'developmental_chapter'):
            review(scope, [number], hashes if scope == 'developmental_chapter' else None)
    review('adjacent_chapters', [1, 2])
    review('whole_book', [1, 2])
    _event(run, 'autonomous_quality_passed', {
        'manuscript_hash': _hash([(c.chapter_number, c.content) for c in run.chapters]), 'acceptance_contract': 2})


def test_completion_report_retains_quality_and_length_limits(tmp_path):
    report = verification_report(_run(tmp_path), tmp_path)
    assert report["pipeline_complete"]
    assert report["actual_words"] == 12
    assert report["target_words"] == 1000
    assert report["fallback_events"][0]["type"] == "summary_fallback"
    assert "not proof of logical consistency" in report["quality_note"]


def test_completion_report_rejects_missing_checkpoint_or_chapter(tmp_path):
    run = _run(tmp_path)
    run.chapters[0].continuity_update = None
    assert not verification_report(run, tmp_path)["pipeline_complete"]
    run.chapters.pop(0)
    assert not verification_report(run, tmp_path)["pipeline_complete"]


def test_completion_report_requires_all_export_formats(tmp_path):
    run = _run(tmp_path)
    (tmp_path / "docx").unlink()
    assert not verification_report(run, tmp_path)["pipeline_complete"]
    run.artifacts = [artifact for artifact in run.artifacts if artifact.kind != "docx"]
    assert not verification_report(run, tmp_path)["pipeline_complete"]


def test_automatic_acceptance_must_match_current_manuscript(tmp_path):
    run = _run(tmp_path)
    _accept(run)
    assert verification_report(run, tmp_path)["autonomous_checks_passed"]
    run.chapters[0].content = "A different ending."
    assert not verification_report(run, tmp_path)["autonomous_checks_passed"]


def test_later_current_source_concerns_revoke_qualification_success(tmp_path):
    run = _run(tmp_path)
    _accept(run)
    _event(run, 'editorial_concerns_recorded', {
        'manuscript_hash': _hash([(c.chapter_number, c.content) for c in run.chapters]),
        'message': 'Synthetic source inconsistency requires revision.'})
    report = verification_report(run, tmp_path)
    assert report['pipeline_complete']
    assert not report['autonomous_checks_passed']
    assert not report['editorial_coverage']['accepted']
    assert report['current_source_concerns'] == 1


@pytest.mark.parametrize('missing_scope', ['final_chapter','canon_identity','developmental_chapter','adjacent_chapters','whole_book'])
def test_pass_event_cannot_replace_missing_current_source_audits(tmp_path,missing_scope):
    run = _run(tmp_path)
    _accept(run)
    run.events = [e for e in run.events if e.payload.get('scope') != missing_scope]
    assert not verification_report(run,tmp_path)['autonomous_checks_passed']


def test_old_concerns_for_different_source_do_not_revoke_new_acceptance(tmp_path):
    run = _run(tmp_path)
    _event(run,'editorial_concerns_recorded',{'manuscript_hash':'old-source'})
    _accept(run)
    report=verification_report(run,tmp_path)
    assert report['autonomous_checks_passed'] and report['current_source_concerns']==0


def test_legacy_acceptance_is_retained_but_cannot_qualify_current_gate(tmp_path):
    run=_run(tmp_path)
    _accept(run)
    run.events[-1].payload['acceptance_contract']=1
    run.events=[e for e in run.events if e.payload.get('scope') not in {'canon_identity','developmental_chapter'}]
    report=verification_report(run,tmp_path)
    assert report['editorial_coverage']['accepted']
    assert report['editorial_coverage']['acceptance_contract']==1
    assert not report['autonomous_checks_passed']


@pytest.mark.parametrize('format',['markdown','docx'])
def test_export_qualification_rejects_stale_or_truncated_content(tmp_path,format):
    run=_run(tmp_path)
    _accept(run)
    shortened=run.chapters[:1]
    if format=='markdown':
        (tmp_path/format).write_text(render_markdown(run.project,shortened),encoding='utf-8')
    else:
        render_docx(run.project,shortened,tmp_path/format)
    report=verification_report(run,tmp_path)
    assert report['editorial_coverage']['accepted']
    assert not report['export_integrity'][format]['matches_current_source']
    assert not report['pipeline_complete'] and not report['autonomous_checks_passed']


@pytest.mark.parametrize('format',['markdown','docx'])
def test_export_qualification_requires_current_chapter_order(tmp_path,format):
    run=_run(tmp_path)
    chapters=list(reversed(run.chapters))
    if format=='markdown':
        (tmp_path/format).write_text(render_markdown(run.project,chapters),encoding='utf-8')
    else:
        render_docx(run.project,chapters,tmp_path/format)
    assert not verification_report(run,tmp_path)['export_integrity'][format]['matches_current_source']


def test_unreadable_word_file_is_failed_evidence_instead_of_report_crash(tmp_path):
    run=_run(tmp_path)
    (tmp_path/'docx').write_bytes(b'not a Word ZIP file')
    report=verification_report(run,tmp_path)
    assert not report['pipeline_complete']
    assert report['export_integrity']['docx']['error']


def test_word_inline_formatting_and_table_cells_are_checked_without_zip_metadata(tmp_path):
    from docx import Document
    run=_run(tmp_path)
    run.chapters[0].content='A **bold** step and *quiet* reply.\n\n| Item | Count |\n| --- | --- |\n| Pears | 3 |'
    (tmp_path/'markdown').write_text(render_markdown(run.project,run.chapters),encoding='utf-8')
    render_docx(run.project,run.chapters,tmp_path/'docx')
    document=Document(tmp_path/'docx')
    document.core_properties.author='Different export metadata'
    document.save(tmp_path/'docx')
    assert verification_report(run,tmp_path)['pipeline_complete']
    document.tables[0].cell(1,1).text='4'
    document.save(tmp_path/'docx')
    assert not verification_report(run,tmp_path)['export_integrity']['docx']['matches_current_source']


def test_word_line_breaks_are_content_for_poetry_and_code(tmp_path):
    from docx import Document
    run=_run(tmp_path)
    run.chapters[0].content='First line\nSecond line'
    (tmp_path/'markdown').write_text(render_markdown(run.project,run.chapters),encoding='utf-8')
    render_docx(run.project,run.chapters,tmp_path/'docx')
    assert verification_report(run,tmp_path)['pipeline_complete']
    document=Document(tmp_path/'docx')
    paragraph=next(p for p in document.paragraphs if 'First line' in p.text)
    paragraph.text=paragraph.text.replace('\n','')
    document.save(tmp_path/'docx')
    assert not verification_report(run,tmp_path)['export_integrity']['docx']['matches_current_source']


def test_custom_story_keeps_brief_and_targets_but_routes_only_to_ollama(tmp_path):
    path = tmp_path / "story.json"
    path.write_text(json.dumps({"title": "A Different Book", "premise": "A botanist negotiates peace between rival gardens.",
        "requested_chapters": 24, "desired_word_count": 60000, "min_words_per_chapter": 2000,
        "max_words_per_chapter": 3000, "preferred_provider_name": "openai",
        "story_brief": {"ending_target": "Both gardens survive; the botanist leaves."},
        "task_routing": {"chapter_draft": {"provider_name": "openai", "model_name": "remote"}}}))
    project = load_project_spec(path, "local-model")
    assert project.preferred_provider_name == "ollama"
    assert project.preferred_model == "local-model"
    assert project.desired_word_count == 60000
    assert project.story_brief.ending_target == "Both gardens survive; the botanist leaves."
    assert not any(project.task_routing.model_dump().values())


def test_custom_story_rejects_unreachable_length_before_startup(tmp_path):
    path = tmp_path / "story.json"
    path.write_text(json.dumps({"title": "Story", "premise": "A botanist saves a garden.",
        "requested_chapters": 2, "desired_word_count": 60000, "min_words_per_chapter": 100, "max_words_per_chapter": 200}))
    with pytest.raises(ValueError, match="unreachable"):
        load_project_spec(path, "local-model")


def test_outline_qualification_requires_current_progression_evidence(tmp_path):
    from novel_generator.services.local_verification import outline_verification_report
    from novel_generator.services.prompts import parse_outline, parse_story_bible
    from test_pipeline import _outline_json, _story_bible_json

    run = _run(tmp_path)
    run.status = RunStatus.AWAITING_APPROVAL
    run.story_bible = parse_story_bible(_story_bible_json()).model_dump()
    run.outline = parse_outline(_outline_json(2), 2, book_spec=run.story_bible.get("book_spec"))
    for chapter in run.chapters:
        chapter.content = None
        chapter.status = ChapterStatus.PENDING
    assert not outline_verification_report(run)["outline_checks_passed"]
    _event(run, "outline_progression_review_completed", {
        "source_outline_hash": _hash(run.outline),
        "review": {"reviewed_chapters": [1, 2], "progression_coherent": True, "issues": []},
    })
    report = outline_verification_report(run)
    assert report["outline_checks_passed"]
    assert not report["pipeline_complete"] and not report["autonomous_checks_passed"]
    run.outline[0]["title"] = "Altered after review"
    assert not outline_verification_report(run)["outline_checks_passed"]


def test_qualification_resume_requires_exact_manifest_and_existing_database(tmp_path):
    from novel_generator.services.local_verification import prepare_qualification_directory

    output = tmp_path / "probe"
    config = {"version": 1, "model": "local-model", "outline_only": True}
    prepare_qualification_directory(output, config, resume=False)
    with pytest.raises(ValueError, match="verification.db"):
        prepare_qualification_directory(output, config, resume=True)
    (output / "verification.db").touch()
    prepare_qualification_directory(output, config, resume=True)
    with pytest.raises(ValueError, match="differ"):
        prepare_qualification_directory(output, {**config, "model": "different"}, resume=True)
    with pytest.raises(FileExistsError):
        prepare_qualification_directory(output, config, resume=False)
    with pytest.raises(ValueError, match="manifest"):
        prepare_qualification_directory(tmp_path, config, resume=True)


def test_qualification_driver_waits_and_resumes_after_transport_failure(configured_environment, monkeypatch):
    from novel_generator.dependencies import get_session_factory
    from novel_generator.settings import get_settings
    from novel_generator.services import local_verification as verification
    from novel_generator.services.run_recovery import schedule_provider_retry
    from novel_generator.services.provider_errors import ProviderTransportError
    from test_autonomous_editorial import make_run, PROSE
    from datetime import timedelta
    factory = get_session_factory()
    settings = get_settings()
    calls, waits = [], []
    clock = [datetime.utcnow()]
    original_release = verification.release_provider_retries
    monkeypatch.setattr(verification, "release_provider_retries",
                        lambda session: original_release(session, now=clock[0]))
    monkeypatch.setattr(verification.time, "sleep",
                        lambda seconds: clock.__setitem__(0, clock[0] + timedelta(minutes=16)))
    def process(session, run, settings, provider):
        calls.append(run.id)
        assert run.chapters[0].content == PROSE
        if len(calls) == 1:
            assert schedule_provider_retry(session, run, settings, ProviderTransportError("offline"), now=clock[0])
        else:
            run.status = RunStatus.COMPLETED
            session.commit()
    monkeypatch.setattr(verification, "process_run_safe", process)
    with factory() as session:
        run = make_run(session)
        run.status = RunStatus.QUEUED
        run.current_step = "queued"
        session.commit()
        run_id = run.id
        finished = verification.drive_qualification(session, factory, run_id, settings, object(),
                                                      on_wait=lambda row: waits.append(row.error_message))
        assert finished.status == RunStatus.COMPLETED
        assert calls == [run_id, run_id]
        assert len(waits) == 1 and "automatic retry" in waits[0]
        assert finished.chapters[0].content == PROSE


@pytest.mark.parametrize("terminal", [RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELED, RunStatus.AWAITING_APPROVAL])
def test_qualification_driver_never_reclaims_terminal_or_paused_run(configured_environment, monkeypatch, terminal):
    from novel_generator.dependencies import get_session_factory
    from novel_generator.settings import get_settings
    from novel_generator.services import local_verification as verification
    from test_autonomous_editorial import make_run
    monkeypatch.setattr(verification, "process_run_safe", lambda *args: pytest.fail("Unexpected new inference"))
    factory = get_session_factory()
    with factory() as session:
        run = make_run(session)
        run.status = terminal
        session.commit()
        assert verification.drive_qualification(session, factory, run.id, get_settings(), object()).status == terminal


@pytest.mark.parametrize("scope", ["final_chapter", "canon_identity", "developmental_chapter", "adjacent_chapters", "whole_book"])
def test_current_acceptance_rejects_unbound_review_evidence(tmp_path, scope):
    run = _run(tmp_path)
    _accept(run)
    for event in run.events:
        if event.payload.get("scope") == scope:
            event.payload.pop("source_hashes")
    report = verification_report(run, tmp_path)
    assert report["pipeline_complete"]
    assert not report["editorial_coverage"]["accepted"]
    assert not report["autonomous_checks_passed"]


@pytest.mark.parametrize("failure", ["book_short", "book_long", "chapter_short", "chapter_long"])
def test_qualification_independently_rechecks_manuscript_length(tmp_path, failure):
    run = _run(tmp_path)
    _accept(run)
    if failure == "book_short":
        run.target_word_count = 1000
    elif failure == "book_long":
        run.target_word_count = 5
    elif failure == "chapter_short":
        run.min_words_per_chapter = 7
    else:
        run.max_words_per_chapter = 5
    report = verification_report(run, tmp_path)
    assert report["pipeline_complete"]
    assert report["editorial_coverage"]["accepted"]
    assert not report["autonomous_checks_passed"]
    assert not report["length_checks"]["total_within_target" if failure.startswith("book") else "chapters_within_range"]


def test_blank_chapter_cannot_be_accepted_even_with_matching_audit_hashes(tmp_path):
    run = _run(tmp_path)
    run.chapters[0].content = "   "
    _accept(run)
    report = verification_report(run, tmp_path)
    assert not report["editorial_coverage"]["accepted"]
    assert not report["pipeline_complete"]
    assert not report["autonomous_checks_passed"]


def test_qualification_evidence_aggregates_routes_wall_time_and_recovery(tmp_path):
    from datetime import timedelta, timezone
    run = _run(tmp_path)
    run.started_at = datetime(2026, 11, 24, 20)
    run.completed_at = run.started_at.replace(tzinfo=timezone.utc) + timedelta(hours=3)
    run.recovery_count = 2
    def attempt(stage, status, duration, metrics=None):
        return SimpleNamespace(stage=stage, provider_name="ollama", model_name="local-model",
                               status=status, duration_ms=duration,
                               attempt_metadata={"provider_metrics": metrics or {}})
    run.stage_attempts = [
        attempt("chapter_draft", "success", 5000, {"prompt_eval_count": 100, "eval_count": 200}),
        attempt("chapter_draft", "failed", 1000),
        attempt("autonomous_review", "interrupted", None),
    ]
    identity = {"provider": "ollama", "model": "local-model", "digest": "a" * 64, "verified": True}
    for _ in range(2):
        _event(run, "autonomous_review_completed", {"reviewer_identity": identity, "adjudicator_identity": identity})
    _event(run, "provider_retry_scheduled", {})
    _event(run, "autonomous_repair_completed", {})
    _event(run, "run_failed", {"failed_step": "chapter_draft", "chapter_number": 2,
                               "error_type": "ProviderError", "message": "Bearer private-token"})
    evidence = verification_report(run, tmp_path)["qualification_evidence"]
    assert evidence["wall_seconds"] == 10800
    assert evidence["recovery_count"] == 2
    assert evidence["event_counts"] == {"provider_retry_scheduled": 1, "autonomous_repair_completed": 1}
    assert evidence["observed_editorial_model_identities"] == [identity]
    draft, review = evidence["stages"]
    assert draft["status_counts"] == {"success": 1, "failed": 1}
    assert draft["recorded_duration_ms"] == 6000 and draft["timed_attempts"] == 2
    assert draft["token_metric_attempts"] == 1
    assert (draft["prompt_tokens"], draft["completion_tokens"]) == (100, 200)
    assert review["timed_attempts"] == 0 and review["status_counts"] == {"interrupted": 1}
    assert evidence["last_failure"]["chapter"] == 2
    assert "private-token" not in evidence["last_failure"]["message"]


def test_qualification_evidence_does_not_invent_missing_metrics(tmp_path):
    evidence = verification_report(_run(tmp_path), tmp_path)["qualification_evidence"]
    assert evidence["wall_seconds"] is None
    assert evidence["stages"] == []
    assert evidence["observed_editorial_model_identities"] == []
    assert evidence["last_failure"] is None


def test_inspection_reads_active_qualification_without_starting_or_mutating_it(configured_environment, tmp_path, monkeypatch, capsys):
    import sqlite3
    from novel_generator.dependencies import get_session_factory
    from novel_generator.settings import get_settings
    from novel_generator.services import local_verification as verification
    from sqlalchemy.engine import make_url
    from test_autonomous_editorial import make_run

    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        run.current_step = "chapter_draft"
        run.current_chapter = 2
        run.chapters[1].content = None
        run.chapters[1].status = ChapterStatus.PENDING
        session.commit()
        run_id = run.id
    output = tmp_path / "inspect-run"
    output.mkdir()
    (output / "qualification.json").write_text('{"version": 1}', encoding="utf-8")
    database = output / "verification.db"
    with sqlite3.connect(make_url(get_settings().database_url).database) as src, sqlite3.connect(database) as dest:
        src.backup(dest)
    before = database.read_bytes()
    def forbidden(*args, **kwargs):
        pytest.fail("Read-only inspection must not start a worker, migrate, or call a provider.")
    for name in ("run_migrations", "run_qualification", "exclusive_worker_lease", "ProviderManager"):
        monkeypatch.setattr(verification, name, forbidden)
    monkeypatch.setattr("sys.argv", ["local_verification", "--inspect", str(output)])
    assert verification.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["run_id"] == run_id
    assert report["inspection_only"] and not report["autonomous_checks_passed"]
    assert report["progress"] == {"current_step": "chapter_draft", "current_chapter": 2,
        "requested_chapters": 2, "chapters_with_saved_prose": 1, "completed_chapters": 1}
    assert database.read_bytes() == before
    assert not (output / "report.json").exists()


def test_inspection_does_not_create_missing_database(tmp_path):
    from novel_generator.services.local_verification import inspect_qualification
    with pytest.raises(ValueError, match="existing qualification"):
        inspect_qualification(tmp_path)
    assert not (tmp_path / "verification.db").exists()


def test_qualification_launch_records_nonsecret_settings_and_deduplicates_models():
    from novel_generator.settings import Settings
    from novel_generator.services.local_verification import qualification_launch_evidence
    from novel_generator.services.provider_errors import ProviderTransportError

    calls = []
    def identity(provider, model):
        calls.append((provider, model))
        if model == "review-model":
            raise ProviderTransportError("Bearer private-token")
        return {"verified": True, "digest": "a" * 64}
    provider = SimpleNamespace(model_identity=identity)
    args = SimpleNamespace(model="author-model", review_model="review-model", revision_model=None, resume=False)
    settings = Settings(secret_key="secret-value", openai_compatible_api_key="private-api-key")
    evidence = qualification_launch_evidence(args, settings, provider)
    assert calls == [("ollama", "author-model"), ("ollama", "review-model")]
    assert evidence["initial_model_observations"]["author-model"]["verified"]
    assert not evidence["initial_model_observations"]["review-model"]["verified"]
    assert evidence["controls"]["provider_recovery_attempts"] == settings.provider_recovery_attempts
    assert all(secret not in json.dumps(evidence) for secret in ("secret-value", "private-api-key", "private-token"))
    args.resume = True
    calls.clear()
    resumed = qualification_launch_evidence(args, settings, provider)
    assert resumed["manual_resume"] and resumed["initial_model_observations"] == {}
    assert calls == []


def test_qualification_report_distinguishes_explicit_resume_from_automatic_recovery(tmp_path):
    run = _run(tmp_path)
    _event(run, "qualification_launch", {"manual_resume": False})
    _event(run, "provider_retry_scheduled", {})
    evidence = verification_report(run, tmp_path)["qualification_evidence"]
    assert not evidence["explicit_resume_observed"]
    _event(run, "qualification_launch", {"manual_resume": True})
    evidence = verification_report(run, tmp_path)["qualification_evidence"]
    assert evidence["explicit_resume_observed"]
    assert len(evidence["qualification_launches"]) == 2


def test_qualification_report_ignores_malformed_optional_attempt_metrics(tmp_path):
    run = _run(tmp_path)
    _accept(run)
    def attempt(metadata):
        return SimpleNamespace(stage="chapter_draft", provider_name="ollama",
                               model_name="local-model", status="success", duration_ms=100,
                               attempt_metadata=metadata)
    valid = {"prompt_eval_count": 120, "eval_count": 240}
    invalid_counters = [
        {"prompt_eval_count": True, "eval_count": 2},
        {"prompt_eval_count": 10, "eval_count": -2},
        {"prompt_eval_count": "10", "eval_count": 2},
        {"prompt_eval_count": 10},
    ]
    run.stage_attempts = [
        attempt(["legacy"]), attempt("legacy"), attempt(42),
        attempt({"provider_metrics": ["legacy"]}),
        attempt({"provider_metrics": "legacy"}),
        attempt({"provider_metrics": None}),
        *[attempt({"provider_metrics": metrics}) for metrics in invalid_counters],
        attempt({"provider_metrics": valid}),
    ]
    report = verification_report(run, tmp_path)
    assert report["autonomous_checks_passed"]
    stage, = report["qualification_evidence"]["stages"]
    assert stage["attempts"] == 11 and stage["timed_attempts"] == 11
    assert stage["recorded_duration_ms"] == 1100
    assert stage["token_metric_attempts"] == 1
    assert (stage["prompt_tokens"], stage["completion_tokens"]) == (120, 240)
    assert report["provider_metrics"] == invalid_counters + [valid]


def test_qualification_token_metrics_preserve_measured_zero(tmp_path):
    run = _run(tmp_path)
    run.stage_attempts = [SimpleNamespace(
        stage="chapter_draft", provider_name="ollama", model_name="local-model",
        status="success", duration_ms=0,
        attempt_metadata={"provider_metrics": {"prompt_eval_count": 0, "eval_count": 0}},
    )]
    stage, = verification_report(run, tmp_path)["qualification_evidence"]["stages"]
    assert stage["token_metric_attempts"] == 1
    assert stage["prompt_tokens"] == stage["completion_tokens"] == 0
