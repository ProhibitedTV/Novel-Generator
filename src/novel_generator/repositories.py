from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from .models import (
    Artifact,
    ChapterDraft,
    ChapterStatus,
    GenerationRun,
    Project,
    ProviderConfig,
    RunEvent,
    RunStageAttempt,
    RunStatus,
)
from .schemas import ProjectCreate, ProjectUpdate, ProviderConfigUpdate, RunCreate
from .services.prompts import outline_summary_from_entry
from .services.providers import PROVIDER_DEFINITIONS, provider_definition
from .settings import Settings

TERMINAL_RUN_STATUSES = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELED}


def _normalized_task_routing(raw_routing) -> dict:
    if raw_routing is None:
        return {}
    if hasattr(raw_routing, "model_dump"):
        return raw_routing.model_dump(exclude_none=True)
    return dict(raw_routing)


def _provider_seed_defaults(settings: Settings, provider_name: str) -> dict[str, object]:
    definition = provider_definition(provider_name)
    if provider_name == "ollama":
        return {
            "provider_name": "ollama",
            "base_url": settings.ollama_base_url,
            "default_model": settings.default_model,
            "api_key": None,
            "is_enabled": True,
        }
    return {
        "provider_name": definition.name,
        "base_url": settings.openai_compatible_base_url,
        "default_model": settings.openai_compatible_default_model,
        "api_key": settings.openai_compatible_api_key or None,
        "is_enabled": False,
    }


def ensure_provider_config(session: Session, settings: Settings, provider_name: str = "ollama") -> ProviderConfig:
    config = session.scalar(select(ProviderConfig).where(ProviderConfig.provider_name == provider_name))
    if config is None:
        config = ProviderConfig(**_provider_seed_defaults(settings, provider_name))
        session.add(config)
        session.flush()
    return config


def ensure_provider_configs(session: Session, settings: Settings) -> list[ProviderConfig]:
    configs = [ensure_provider_config(session, settings, provider_name) for provider_name in PROVIDER_DEFINITIONS]
    session.flush()
    return sorted(configs, key=lambda item: (0 if item.provider_name == "ollama" else 1, item.provider_name))


def update_provider_config(
    session: Session,
    settings: Settings,
    provider_name: str,
    payload: ProviderConfigUpdate,
) -> ProviderConfig:
    config = ensure_provider_config(session, settings, provider_name)
    config.base_url = payload.base_url.rstrip("/")
    config.default_model = payload.default_model.strip()
    if payload.api_key is not None:
        config.api_key = payload.api_key or None
    config.is_enabled = payload.is_enabled
    config.updated_at = datetime.utcnow()
    session.flush()
    return config


def list_projects(session: Session) -> list[Project]:
    stmt = (
        select(Project)
        .options(
            selectinload(Project.runs).selectinload(GenerationRun.artifacts),
            selectinload(Project.runs).selectinload(GenerationRun.chapters),
        )
        .order_by(Project.created_at.desc())
    )
    return list(session.scalars(stmt).unique())


def get_project(session: Session, project_id: str) -> Project | None:
    stmt = (
        select(Project)
        .where(Project.id == project_id)
        .options(
            selectinload(Project.runs).selectinload(GenerationRun.artifacts),
            selectinload(Project.runs).selectinload(GenerationRun.chapters),
            selectinload(Project.runs).selectinload(GenerationRun.events),
        )
    )
    return session.scalar(stmt)


def create_project(session: Session, payload: ProjectCreate) -> Project:
    project = Project(**payload.model_dump())
    session.add(project)
    session.flush()
    return project


def update_project(session: Session, project: Project, payload: ProjectUpdate) -> Project:
    updates = payload.model_dump(exclude_unset=True)
    if "notes" in updates and updates["notes"] == "":
        updates["notes"] = None
    for key, value in updates.items():
        setattr(project, key, value)
    project.updated_at = datetime.utcnow()
    session.flush()
    return project


def get_run(session: Session, run_id: str) -> GenerationRun | None:
    stmt = (
        select(GenerationRun)
        .where(GenerationRun.id == run_id)
        .options(
            selectinload(GenerationRun.project),
            selectinload(GenerationRun.chapters),
            selectinload(GenerationRun.artifacts),
            selectinload(GenerationRun.events),
            selectinload(GenerationRun.stage_attempts),
        )
    )
    return session.scalar(stmt)


def list_recent_runs(session: Session, limit: int = 6) -> list[GenerationRun]:
    stmt = (
        select(GenerationRun)
        .options(
            selectinload(GenerationRun.project),
            selectinload(GenerationRun.artifacts),
            selectinload(GenerationRun.chapters),
        )
        .order_by(GenerationRun.created_at.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt).unique())


def get_run_minimal(session: Session, run_id: str) -> GenerationRun | None:
    return session.scalar(select(GenerationRun).where(GenerationRun.id == run_id))


def get_run_for_processing(session: Session, run_id: str) -> GenerationRun | None:
    stmt = (
        select(GenerationRun)
        .where(GenerationRun.id == run_id)
        .options(
            selectinload(GenerationRun.project),
            selectinload(GenerationRun.chapters),
            selectinload(GenerationRun.artifacts),
            selectinload(GenerationRun.stage_attempts),
        )
    )
    return session.scalar(stmt)


def get_artifact(session: Session, artifact_id: str) -> Artifact | None:
    return session.scalar(select(Artifact).where(Artifact.id == artifact_id))


def create_run(session: Session, project: Project, payload: RunCreate) -> GenerationRun:
    provider_name = (payload.provider_name or project.preferred_provider_name or "ollama").strip()
    model_name = (payload.model_name or project.preferred_model).strip()
    target_word_count = payload.target_word_count or project.desired_word_count
    requested_chapters = payload.requested_chapters or project.requested_chapters
    min_words_per_chapter = payload.min_words_per_chapter or project.min_words_per_chapter
    max_words_per_chapter = payload.max_words_per_chapter or project.max_words_per_chapter
    task_routing = _normalized_task_routing(payload.task_routing) if payload.task_routing is not None else deepcopy(project.task_routing or {})
    quality_profile = payload.quality_profile or "balanced"
    is_publication_profile = quality_profile == "publication"
    developmental_rewrite_enabled = payload.developmental_rewrite_enabled or quality_profile in {"strict", "publication"}
    pause_after_outline = True if is_publication_profile else payload.pause_after_outline
    if quality_profile == "autonomous":
        pause_after_outline = False
        developmental_rewrite_enabled = True
        if not requested_chapters * min_words_per_chapter <= target_word_count <= requested_chapters * max_words_per_chapter:
            raise ValueError("Autonomous mode requires a word target reachable within the chapter count and word range.")

    if not provider_name:
        raise ValueError("A provider name is required.")
    if not model_name:
        raise ValueError("A model name is required.")
    if max_words_per_chapter < min_words_per_chapter:
        raise ValueError("Max words per chapter must be greater than or equal to min words per chapter.")

    run = GenerationRun(
        project_id=project.id,
        provider_name=provider_name,
        model_name=model_name,
        target_word_count=target_word_count,
        requested_chapters=requested_chapters,
        min_words_per_chapter=min_words_per_chapter,
        max_words_per_chapter=max_words_per_chapter,
        pipeline_version=2,
        pause_after_outline=pause_after_outline,
        developmental_rewrite_enabled=developmental_rewrite_enabled,
        quality_profile=quality_profile,
        task_routing=task_routing,
        status=RunStatus.QUEUED,
        current_step="queued",
        source_run_id=payload.source_run_id,
        resume_from_chapter=payload.resume_from_chapter,
    )
    session.add(run)
    session.flush()

    if payload.source_run_id and payload.resume_from_chapter:
        source_run = get_run(session, payload.source_run_id)
        if source_run is None:
            raise ValueError("Source run was not found.")
        if source_run.project_id != project.id:
            raise ValueError("Source run must belong to the same project.")
        if source_run.pipeline_version >= 2:
            if not source_run.outline:
                raise ValueError("Source run does not have a reusable outline.")
            run.pause_after_outline = False
            if payload.resume_from_chapter > requested_chapters:
                raise ValueError("Resume chapter exceeds the new run's chapter count.")
            if not payload.rebuild_outline and requested_chapters != source_run.requested_chapters:
                raise ValueError("Changing a continuation's chapter count requires rebuilding its outline.")
            if payload.rebuild_outline:
                if not source_run.story_bible:
                    raise ValueError("Rebuilding an outline requires a saved story bible.")
                completed_prefix = {chapter.chapter_number for chapter in source_run.chapters
                    if chapter.status == ChapterStatus.COMPLETED and chapter.content
                    and chapter.summary and chapter.continuity_update}
                if not set(range(1, payload.resume_from_chapter)) <= completed_prefix:
                    raise ValueError("Every preserved chapter requires completed prose, a summary, and a continuity checkpoint.")
            run.outline = None if payload.rebuild_outline else deepcopy(source_run.outline)
            run.story_bible = deepcopy(source_run.story_bible)
            for source_chapter in source_run.chapters:
                if source_chapter.chapter_number > requested_chapters:
                    continue
                cloned = ChapterDraft(
                    run=run,
                    chapter_number=source_chapter.chapter_number,
                    title=source_chapter.title,
                    outline_summary=source_chapter.outline_summary,
                )
                session.add(cloned)
                if source_chapter.chapter_number < payload.resume_from_chapter:
                    cloned.plan = source_chapter.plan
                    cloned.content = source_chapter.content
                    cloned.summary = source_chapter.summary
                    cloned.continuity_update = deepcopy(source_chapter.continuity_update)
                    cloned.qa_notes = deepcopy(source_chapter.qa_notes)
                    cloned.status = source_chapter.status
                    cloned.word_count = source_chapter.word_count

            prior_chapters = [
                chapter
                for chapter in source_run.chapters
                if chapter.chapter_number < payload.resume_from_chapter and chapter.continuity_update
            ]
            if prior_chapters:
                latest = prior_chapters[-1].continuity_update or {}
                run.continuity_ledger = {
                    "current_patch_status": latest.get("current_patch_status", ""),
                    "character_states": deepcopy(latest.get("character_states", {})),
                    "world_state": latest.get("world_state", ""),
                    "open_threads": deepcopy(latest.get("open_threads", [])),
                    "resolved_threads": deepcopy(latest.get("resolved_threads", [])),
                    "timeline": deepcopy(latest.get("timeline", [])),
                    "active_entities": deepcopy((source_run.continuity_ledger or {}).get("active_entities", [])),
                    "entity_state_changes": deepcopy(latest.get("entity_state_changes", {})),
                    "open_promises_by_name": deepcopy(latest.get("open_promises_by_name", {})),
                    "ideology_state_by_character": deepcopy(latest.get("ideology_state_by_character", {})),
                    "memory_damage": deepcopy(latest.get("memory_damage", {})),
                    "trust_fractures": deepcopy(latest.get("trust_fractures", {})),
                    "civilian_pressure_points": deepcopy(latest.get("civilian_pressure_points", [])),
                    "emotional_open_loops": deepcopy(latest.get("emotional_open_loops", {})),
                    "genre_state": deepcopy(latest.get("genre_state", {})),
                }
            session.flush()
            if payload.rebuild_outline:
                record_event(session, run, "outline_rebuild_requested", {
                    "message": "Preserve completed prefix chapters and regenerate the remaining outline before drafting.",
                    "source_run_id": source_run.id, "resume_from_chapter": payload.resume_from_chapter,
                })
        else:
            if payload.rebuild_outline:
                raise ValueError("Rebuilding an outline requires a source run with chapter checkpoints (pipeline version 2 or later).")
            run.source_run_id = None
            run.resume_from_chapter = None

    return run


def record_event(session: Session, run: GenerationRun, event_type: str, payload: dict) -> RunEvent:
    next_sequence = (
        session.scalar(
            select(func.coalesce(func.max(RunEvent.sequence), 0) + 1).where(RunEvent.run_id == run.id)
        )
        or 1
    )
    # Keep an already-loaded event history coherent without refreshing the
    # entire parent run (which can discard pending chapter/canon changes).
    event = RunEvent(run=run, sequence=next_sequence, event_type=event_type, payload=payload)
    session.add(event)
    session.flush()
    return event


def begin_stage_attempt(
    session: Session,
    run: GenerationRun,
    *,
    stage: str,
    chapter_number: int | None,
    provider_name: str,
    model_name: str,
    metadata: dict | None = None,
) -> RunStageAttempt:
    next_attempt = (
        session.scalar(
            select(func.coalesce(func.max(RunStageAttempt.attempt_number), 0) + 1).where(
                RunStageAttempt.run_id == run.id,
                RunStageAttempt.stage == stage,
                RunStageAttempt.chapter_number.is_(chapter_number)
                if chapter_number is None
                else RunStageAttempt.chapter_number == chapter_number,
            )
        )
        or 1
    )
    attempt = RunStageAttempt(
        run=run,
        stage=stage,
        chapter_number=chapter_number,
        attempt_number=next_attempt,
        provider_name=provider_name,
        model_name=model_name,
        status="running",
        attempt_metadata=dict(metadata or {}),
        started_at=datetime.utcnow(),
    )
    session.add(attempt)
    session.flush()
    return attempt


class StageAttemptInterrupted(RuntimeError):
    """A stage result or progress update belongs to a superseded worker claim."""


def _finish_stage_attempt(session: Session, attempt: RunStageAttempt, **values) -> RunStageAttempt:
    # Recovery can interrupt the persisted attempt while this process waits
    # on a provider. An ORM object's cached status is not evidence of ownership.
    with session.no_autoflush:
        changed = session.execute(
            update(RunStageAttempt).where(
                RunStageAttempt.id == attempt.id,
                RunStageAttempt.status == "running",
            ).values(**values).execution_options(synchronize_session=False)
        )
    if changed.rowcount != 1:
        session.rollback()
        raise StageAttemptInterrupted("The saved stage attempt is no longer running.")
    session.refresh(attempt, attribute_names=list(values))
    return attempt


def complete_stage_attempt(session: Session, attempt: RunStageAttempt, output: str) -> RunStageAttempt:
    now = datetime.utcnow()
    return _finish_stage_attempt(
        session, attempt, status="success", completed_at=now,
        duration_ms=max(0, int((now - attempt.started_at).total_seconds() * 1000)),
        output_chars=len(output or ""), error_type=None, error_message=None,
    )


def fail_stage_attempt(session: Session, attempt: RunStageAttempt, exc: Exception) -> RunStageAttempt:
    now = datetime.utcnow()
    return _finish_stage_attempt(
        session, attempt, status="failed", completed_at=now,
        duration_ms=max(0, int((now - attempt.started_at).total_seconds() * 1000)),
        error_type=type(exc).__name__, error_message=str(exc),
    )


def list_stage_attempts(session: Session, run_id: str) -> list[RunStageAttempt]:
    stmt = (
        select(RunStageAttempt)
        .where(RunStageAttempt.run_id == run_id)
        .order_by(RunStageAttempt.started_at.asc(), RunStageAttempt.id.asc())
    )
    return list(session.scalars(stmt))


def list_events_after(session: Session, run_id: str, after_sequence: int) -> list[RunEvent]:
    stmt = (
        select(RunEvent)
        .where(RunEvent.run_id == run_id, RunEvent.sequence > after_sequence)
        .order_by(RunEvent.sequence.asc())
    )
    return list(session.scalars(stmt))


def replace_artifacts(session: Session, run: GenerationRun, artifacts: list[Artifact]) -> None:
    for artifact in list(run.artifacts):
        if artifact.kind != "reconstruction-plan" and not artifact.kind.startswith("image-") and not artifact.kind.startswith("cover-prompt-pack"):
            session.delete(artifact)
    session.flush()
    for artifact in artifacts:
        artifact.run_id = run.id
        session.add(artifact)
    session.flush()
    session.refresh(run, attribute_names=["artifacts"])


def delete_run(session: Session, run: GenerationRun) -> str:
    run_id = run.id
    session.delete(run)
    session.flush()
    return run_id


def delete_terminal_runs_for_project(session: Session, project: Project) -> list[str]:
    deleted_run_ids: list[str] = []
    for run in list(project.runs):
        if run.status in TERMINAL_RUN_STATUSES:
            deleted_run_ids.append(run.id)
            session.delete(run)
    session.flush()
    return deleted_run_ids


def delete_project(session: Session, project: Project) -> list[str]:
    run_ids = [run.id for run in project.runs]
    session.delete(project)
    session.flush()
    return run_ids


def create_chapters_from_outline(session: Session, run: GenerationRun) -> list[ChapterDraft]:
    existing = {chapter.chapter_number: chapter for chapter in run.chapters}
    created: list[ChapterDraft] = []
    for index, item in enumerate(run.outline or [], start=1):
        outline_summary = outline_summary_from_entry(item)
        chapter = existing.get(index)
        if chapter is None:
            chapter = ChapterDraft(
                run=run,
                chapter_number=index,
                title=item["title"],
                outline_summary=outline_summary,
                status=ChapterStatus.PENDING,
            )
            session.add(chapter)
            created.append(chapter)
        else:
            chapter.title = item["title"]
            chapter.outline_summary = outline_summary
    session.flush()
    session.refresh(run, attribute_names=["chapters"])
    return created


def claim_next_queued_run(session: Session, worker_id: str | None = None) -> GenerationRun | None:
    eligible = (
        GenerationRun.status == RunStatus.QUEUED,
        GenerationRun.cancel_requested.is_(False),
        GenerationRun.current_step != "provider_wait",
    )
    run_id = session.scalar(
        select(GenerationRun.id).where(*eligible)
        .order_by(GenerationRun.created_at.asc(), GenerationRun.id.asc())
        .limit(1)
    )
    if run_id is None:
        return None

    # Selection doesn't reserve the row. A competing worker or user
    # cancellation can win before the update; only the winner may start it.
    now = datetime.utcnow()
    claimed = session.execute(
        update(GenerationRun)
        .where(GenerationRun.id == run_id, *eligible)
        .values(
            status=RunStatus.RUNNING,
            current_step="starting",
            started_at=func.coalesce(GenerationRun.started_at, now),
            worker_id=worker_id,
            last_heartbeat_at=now,
            error_message=None,
        )
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        return None
    run = session.get(GenerationRun, run_id, populate_existing=True)
    if run is None:
        raise RuntimeError("Claimed run disappeared before writing its start event.")
    record_event(session, run, "run_started", {"message": "Worker claimed the run."})
    return run


def touch_run_heartbeat(session: Session, run: GenerationRun) -> None:
    if run.worker_id is not None:
        # Keep the claim locked until the caller commits pending progress.
        # Do not flush pending chapters before checking ownership.
        with session.no_autoflush:
            current = session.execute(
                update(GenerationRun).where(
                    GenerationRun.id == run.id,
                    GenerationRun.status == RunStatus.RUNNING,
                    GenerationRun.worker_id == run.worker_id,
                    GenerationRun.recovery_count == run.recovery_count,
                ).values(updated_at=GenerationRun.updated_at).execution_options(synchronize_session=False)
            )
        if current.rowcount != 1:
            session.rollback()
            raise StageAttemptInterrupted("The worker claim changed before progress could be saved.")
    run.last_heartbeat_at = datetime.utcnow()
    session.flush()


def interrupt_unsaved_editorial_repair(session: Session, run: GenerationRun, *, reason: str) -> bool:
    """Exclude only the latest unfinished repair, not prior rejected candidates."""
    latest = session.scalar(select(RunEvent).where(
        RunEvent.run_id == run.id,
        RunEvent.event_type.in_(["autonomous_repair_started", "autonomous_repair_completed", "autonomous_repair_interrupted"]),
    ).order_by(RunEvent.sequence.desc()).limit(1))
    if latest is None or latest.event_type != "autonomous_repair_started":
        return False
    if latest.payload.get("chapter_number") != run.current_chapter:
        return False
    record_event(session, run, "autonomous_repair_interrupted", {
        "message": "An interruption prevented saving the revision; preserve its editorial attempt budget.",
        "started_event_id": latest.id, "reason": reason,
    })
    return True


def recover_running_runs(
    session: Session,
    *,
    stale_after_seconds: int | None = None,
    reason: str = "worker_startup",
) -> int:
    stmt = select(GenerationRun).where(GenerationRun.status == RunStatus.RUNNING)
    if stale_after_seconds is not None:
        cutoff = datetime.utcnow() - timedelta(seconds=stale_after_seconds)
        stmt = stmt.where(
            (GenerationRun.last_heartbeat_at.is_(None)) | (GenerationRun.last_heartbeat_at < cutoff)
        )
    runs = list(session.scalars(stmt.order_by(GenerationRun.id)))
    recovered = 0
    for run in runs:
        # Fence the candidate before touching stage telemetry. The selection
        # can race a heartbeat, cancellation or another worker's transition.
        # A matching UPDATE locks the row through this transaction on both
        # SQLite and PostgreSQL without modifying its progress timestamp.
        claimed = session.execute(
            GenerationRun.__table__.update()
            .where(
                GenerationRun.id == run.id,
                GenerationRun.status == RunStatus.RUNNING,
                GenerationRun.worker_id == run.worker_id,
                GenerationRun.last_heartbeat_at == run.last_heartbeat_at,
                GenerationRun.cancel_requested == run.cancel_requested,
                GenerationRun.updated_at == run.updated_at,
            )
            .values(updated_at=GenerationRun.updated_at)
        )
        if claimed.rowcount != 1:
            continue
        recovered += 1
        # Only runs whose ownership is being recovered may have their calls closed.
        # A dead worker cannot finish these rows, and leaving them running makes
        # historical calls indistinguishable from the new owner's actual work.
        interrupted = list(session.scalars(select(RunStageAttempt).where(
            RunStageAttempt.run_id == run.id, RunStageAttempt.status == "running",
        )))
        for attempt in interrupted:
            attempt.status = "interrupted"
            attempt.completed_at = datetime.utcnow()
            # Recovery observes the interruption, not its exact time or outcome.
            # Do not count downtime as inference duration or claim provider failure.
            attempt.duration_ms = None
            attempt.error_type = "WorkerInterrupted"
            attempt.error_message = "Worker ownership was recovered before this call's outcome was saved."
            attempt.attempt_metadata = {**(attempt.attempt_metadata or {}), "recovery_reason": reason}
        if (run.current_step == "autonomous_revision"
                and any(attempt.stage == "autonomous_revision" and attempt.chapter_number == run.current_chapter
                        for attempt in interrupted)):
            interrupt_unsaved_editorial_repair(session, run, reason=reason)
        if run.cancel_requested:
            run.status = RunStatus.CANCELED
            run.current_step = "canceled"
            run.worker_id = None
            run.last_heartbeat_at = None
            run.completed_at = datetime.utcnow()
            record_event(session, run, "run_canceled", {
                "message": "Honored the saved cancellation request after worker interruption.",
                "recovery_reason": reason,
                "interrupted_stage_attempts": len(interrupted),
            })
            continue
        run.status = RunStatus.QUEUED
        run.current_step = "recovered"
        run.worker_id = None
        run.last_heartbeat_at = None
        run.recovery_count += 1
        record_event(
            session,
            run,
            "run_requeued",
            {
                "message": "Run was re-queued after an interrupted worker.",
                "recovery_reason": reason,
                "recovery_count": run.recovery_count,
                "interrupted_stage_attempts": len(interrupted),
            },
        )
    return recovered
