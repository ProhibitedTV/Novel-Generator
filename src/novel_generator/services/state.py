from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from ..models import GenerationRun, RunStatus
from ..repositories import record_event


def request_run_cancellation(session: Session, run: GenerationRun) -> GenerationRun:
    if run.status in {RunStatus.QUEUED, RunStatus.AWAITING_APPROVAL}:
        run.status = RunStatus.CANCELED
        run.current_step = "canceled"
        run.completed_at = datetime.utcnow()
        record_event(session, run, "run_canceled", {"message": "Run canceled before processing started."})
    elif run.status == RunStatus.RUNNING:
        run.cancel_requested = True
        record_event(session, run, "cancel_requested", {"message": "Cancellation requested."})
    return run


def approve_outline_review(session: Session, run: GenerationRun) -> GenerationRun:
    if run.status != RunStatus.AWAITING_APPROVAL:
        raise ValueError("Only runs waiting for outline approval can be approved.")
    run.status = RunStatus.QUEUED
    run.current_step = "queued"
    run.pause_after_outline = False
    run.cancel_requested = False
    record_event(session, run, "outline_approved", {"message": "Outline approved. Run re-queued for drafting."})
    return run


def resume_failed_run(session: Session, run: GenerationRun) -> GenerationRun:
    if run.status != RunStatus.FAILED:
        raise ValueError("Only failed runs can be resumed from checkpoint.")
    # A stale request may be racing another resume, an active claim, or a
    # newer failure. Reserve the exact failed state before changing anything.
    resumed = session.execute(
        GenerationRun.__table__.update()
        .where(
            GenerationRun.id == run.id,
            GenerationRun.status == RunStatus.FAILED,
            GenerationRun.updated_at == run.updated_at,
            GenerationRun.recovery_count == run.recovery_count,
        )
        .values(
            status=RunStatus.QUEUED,
            current_step="queued",
            error_message=None,
            completed_at=None,
            cancel_requested=False,
            worker_id=None,
            last_heartbeat_at=None,
            recovery_count=GenerationRun.recovery_count + 1,
        )
    )
    if resumed.rowcount != 1:
        raise ValueError("Run state changed before it could be resumed. Refresh and check its current status.")
    session.refresh(run)
    record_event(
        session,
        run,
        "run_resume_queued",
        {
            "message": "Run queued to resume from the latest saved checkpoint.",
            "recovery_count": run.recovery_count,
        },
    )
    return run
