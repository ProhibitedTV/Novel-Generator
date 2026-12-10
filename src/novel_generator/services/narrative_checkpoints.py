"""Persist adjudicated narrative events without storing a second copy of quoted prose."""
from __future__ import annotations

from collections.abc import Iterable

from pydantic import ValidationError
from sqlalchemy.orm import Session

from ..models import ChapterStatus, GenerationRun
from ..repositories import record_event
from .continuity_evidence import source_digest
from .narrative_state import (
    ChapterEventBatch,
    NarrativeEvent,
    NarrativeSnapshot,
    bind_chapter_events,
    replay_narrative_state,
)

EVENT_TYPE = "adjudicated_narrative_checkpoint"


def _current_prose(run: GenerationRun, through_chapter: int | None = None) -> dict[int, str]:
    return {
        chapter.chapter_number: chapter.content
        for chapter in run.chapters
        if chapter.status == ChapterStatus.COMPLETED and (chapter.content or "").strip()
        and (through_chapter is None or chapter.chapter_number <= through_chapter)
    }


def _serialized(batch: ChapterEventBatch) -> dict:
    return {
        "version": 1,
        "chapter": batch.chapter,
        "sha256": batch.sha256,
        "events": [{
            "offset": row.source.offset,
            "length": len(row.event.excerpt),
            "excerpt_sha256": source_digest(row.event.excerpt),
            "event": row.event.model_dump(exclude={"excerpt"}),
        } for row in batch.events],
    }


def save_adjudicated_checkpoint(
    session: Session,
    run: GenerationRun,
    *,
    chapter_number: int,
    expected_source_sha256: str,
    accepted_events: Iterable[NarrativeEvent],
) -> bool:
    """Stage one accepted checkpoint in the caller's transaction.

    Only the owning worker or an exclusive offline editor may call this. It is
    not a model callback; raw extraction candidates and dialogue cannot promote
    themselves. Return false for an identical retry. A different adjudication
    for the same edition requires deliberate reconciliation, not last-write-wins.
    """
    prose = _current_prose(run, chapter_number).get(chapter_number)
    if prose is None:
        raise ValueError("Narrative checkpoints require a completed chapter in this run.")
    if source_digest(prose) != expected_source_sha256:
        raise ValueError("Narrative adjudication source has changed; review the current prose again.")
    batch = bind_chapter_events(chapter_number, prose, accepted_events)
    payload = _serialized(batch)
    current = [
        row.payload for row in run.events
        if row.event_type == EVENT_TYPE and isinstance(row.payload, dict)
        and row.payload.get("chapter") == chapter_number
        and row.payload.get("sha256") == expected_source_sha256
    ]
    if current:
        if all(existing == payload for existing in current):
            return False
        raise ValueError("This chapter revision already has a different adjudicated checkpoint.")
    record_event(session, run, EVENT_TYPE, payload)
    return True


def _restore(row: dict, prose: str) -> ChapterEventBatch:
    if type(row["version"]) is not int or row["version"] != 1:
        raise ValueError("Unknown narrative checkpoint version.")
    serialized_events = row["events"]
    if not isinstance(serialized_events, list) or len(serialized_events) > 32:
        raise ValueError("Invalid narrative checkpoint event count.")
    events = []
    for item in serialized_events:
        offset, length = item["offset"], item["length"]
        if (type(offset) is not int or type(length) is not int or not 12 <= length <= 320
                or offset < 0 or offset + length > len(prose)):
            raise ValueError("Invalid narrative checkpoint source range.")
        if "excerpt" in item["event"]:
            raise ValueError("Stored checkpoints cannot override manuscript evidence.")
        excerpt = prose[offset:offset + length]
        if source_digest(excerpt) != item["excerpt_sha256"]:
            raise ValueError("Narrative checkpoint evidence does not match its anchor.")
        events.append({
            "source": {"chapter": row["chapter"], "offset": offset, "sha256": row["sha256"]},
            "event": {**item["event"], "excerpt": excerpt},
        })
    return ChapterEventBatch.model_validate({**row, "events": events})


def load_narrative_checkpoint_state(
    run: GenerationRun, *, through_chapter: int | None = None,
) -> NarrativeSnapshot:
    """Rebuild the current, committed prefix; ignore stale or malformed checkpoints."""
    rows = [
        item.payload for item in run.events
        if item.event_type == EVENT_TYPE and isinstance(item.payload, dict)
        and type(item.payload.get("chapter")) is int and item.payload["chapter"] > 0
        and (through_chapter is None or item.payload["chapter"] <= through_chapter)
    ]
    if not rows:
        return replay_narrative_state({}, ())
    chapters = _current_prose(run, through_chapter)
    # Hash a chapter once even if it has many archived adjudications.
    digests = {number: source_digest(chapters[number])
               for number in {row["chapter"] for row in rows} if number in chapters}
    bad, has_current, batches = set(), set(), []
    for row in rows:
        number = row["chapter"]
        if number not in digests or row.get("sha256") != digests[number]:
            continue
        has_current.add(number)
        try:
            batches.append(_restore(row, chapters[number]))
        except (ValidationError, KeyError, TypeError, ValueError):
            bad.add(number)
    snapshot = replay_narrative_state(chapters, (batch for batch in batches if batch.chapter not in bad))
    ignored = ({row["chapter"] for row in rows} - has_current) | bad | set(snapshot.ignored_chapters)
    return snapshot.model_copy(update={"ignored_chapters": tuple(sorted(ignored))})
