from __future__ import annotations

import logging
import os
import socket
import time

from ..db import build_session_factory
from ..repositories import claim_next_queued_run, ensure_provider_configs, get_run_for_processing, recover_running_runs
from ..settings import Settings
from .adaptive_length_runtime import install_adaptive_length_runtime
from .context_headroom_runtime import install_context_headroom_runtime
from .context_runtime import install_context_compiler
from .continuity_lifecycle import install_continuity_lifecycle
from .editorial_reconciliation_runtime import install_editorial_reconciliation_runtime
from .longform_runtime import install_longform_runtime
from .pipeline import process_run_safe
from .providers import ProviderManager
from .run_recovery import release_provider_retries
from .worker_heartbeat import maintain_worker_heartbeat, publish_heartbeat
from .publication_guard_runtime import install_publication_guard_runtime
from .recall_runtime import install_recall_runtime
from .structured_schema_runtime import install_structured_schema_runtime
from .truncation_runtime import install_truncation_runtime

logger = logging.getLogger(__name__)


def recover_incomplete_runs(settings: Settings, *, exclusive_owner: bool = False) -> None:
    session_factory = build_session_factory(settings)
    with session_factory() as session:
        count = recover_running_runs(
            session,
            stale_after_seconds=None if exclusive_owner else settings.run_stale_after_seconds,
            reason="exclusive_worker_startup" if exclusive_owner else "worker_startup",
        )
        session.commit()
        if count:
            logger.info("Recovered %s interrupted runs.", count)


def install_generation_runtime() -> int:
    """Install the same generation safeguards for workers and one-shot verification runs."""
    # Install schema shaping before telemetry. The telemetry wrapper therefore measures the actual
    # chat messages rather than counting the private JSON-schema marker that provider clients strip
    # and translate into their native structured-output controls.
    runtime_transforms = install_structured_schema_runtime()
    runtime_transforms += install_context_compiler()
    runtime_transforms += install_longform_runtime()
    runtime_transforms += install_recall_runtime()
    runtime_transforms += install_adaptive_length_runtime()
    runtime_transforms += install_continuity_lifecycle()
    # Reconciliation is installed after live continuity lifecycle semantics so its ledger replay
    # can genuinely retire resolved promises/threads instead of resurrecting append-only ghost debt.
    runtime_transforms += install_editorial_reconciliation_runtime()
    # Publication guards run after reconciliation and wrap the final editing/readiness stages only.
    # They are deterministic and add no inference calls.
    runtime_transforms += install_publication_guard_runtime()
    # Headroom wraps the supervised call outside telemetry, so prompt-size telemetry measures the
    # actual post-shedding message set that reaches the provider.
    runtime_transforms += install_context_headroom_runtime()
    # Install last so continuation attempts pass through the same headroom + telemetry stack.
    runtime_transforms += install_truncation_runtime()
    if runtime_transforms:
        logger.info(
            "Installed %s long-form context, headroom, pacing, continuity, editorial-reconciliation, publication-guard, structured-output, telemetry, and truncation-recovery runtime transforms.",
            runtime_transforms,
        )
    return runtime_transforms


def run_worker_loop(settings: Settings) -> None:
    install_generation_runtime()

    session_factory = build_session_factory(settings)
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    while True:
        with session_factory() as session:
            release_provider_retries(session)
            stale_count = recover_running_runs(
                session,
                stale_after_seconds=settings.run_stale_after_seconds,
                reason="stale_heartbeat",
            )
            if stale_count:
                logger.warning("Recovered %s stale running runs.", stale_count)
            run = claim_next_queued_run(session, worker_id=worker_id)
            run_id = run.id if run is not None else None
            claim_recovery_count = run.recovery_count if run is not None else None
            session.commit()

        if run_id is None:
            if settings.ollama_model_maintenance != "off":
                from .model_maintenance import maintain
                try:
                    maintain(session_factory, settings)
                except Exception:
                    # Maintenance is opportunistic, never a prerequisite for writing.
                    logger.exception("Optional model maintenance could not run")
            time.sleep(settings.worker_poll_interval_seconds)
            continue

        with session_factory() as session:
            run = get_run_for_processing(session, run_id)
            if run is None:
                continue
            provider_configs = ensure_provider_configs(session, settings)
            session.commit()
            try:
                # Provider setup commits separately from claiming. Confirm
                # ownership and pulse before starting any model work.
                if not publish_heartbeat(session_factory, run_id, worker_id, recovery_count=claim_recovery_count):
                    logger.info("Skipping run %s before inference: claim is no longer current.", run_id)
                    continue
                client = ProviderManager(settings, provider_configs)
                with maintain_worker_heartbeat(
                    session_factory, run_id, worker_id, recovery_count=claim_recovery_count,
                    interval_seconds=min(30.0, settings.run_stale_after_seconds / 3),
                ):
                    process_run_safe(session, run, settings, client)
            except Exception:
                # Ordinary provider and quality failures are handled in the
                # pipeline. If persistence itself fails, let the supervisor
                # restart and recover committed checkpoints instead of
                # leaving a fresh RUNNING orphan in this process.
                logger.exception("Worker failed while processing run %s; restart required", run_id)
                raise
