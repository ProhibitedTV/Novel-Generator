"""Replay source-backed, editorially accepted facts in manuscript order.

An exact excerpt proves provenance, not interpretation. The caller must adjudicate
event semantics before binding them; raw model summaries and dialogue never become
world facts automatically. Version 1 covers forward-story passages only. A flashback
or nonlinear reveal needs an explicit story-time model before it can be admitted.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .continuity_evidence import source_digest

Identifier = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=96,
                                              pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]*$")]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Event(_Record):
    excerpt: Annotated[str, StringConstraints(strict=True, min_length=12, max_length=320)]


class ObjectEvent(_Event):
    kind: Literal["object"]
    object_id: Identifier
    state: Literal["present", "destroyed"]


class KnowledgeEvent(_Event):
    kind: Literal["knowledge"]
    character_id: Identifier
    fact_id: Identifier
    action: Literal["learns", "does_not_know", "uses"]


class BeliefEvent(_Event):
    kind: Literal["belief"]
    character_id: Identifier
    fact_id: Identifier
    believes: Annotated[bool, Field(strict=True)]


NarrativeEvent = Annotated[ObjectEvent | KnowledgeEvent | BeliefEvent, Field(discriminator="kind")]


class SourcePoint(_Record):
    chapter: Annotated[int, Field(strict=True, gt=0)]
    offset: Annotated[int, Field(strict=True, ge=0)]
    sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class SourceEvent(_Record):
    source: SourcePoint
    event: NarrativeEvent


class ChapterEventBatch(_Record):
    """JSON-serializable alongside existing chapter checkpoints; no database schema."""

    version: Literal[1] = 1
    chapter: Annotated[int, Field(strict=True, gt=0)]
    sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    events: Annotated[tuple[SourceEvent, ...], Field(max_length=32)]


class NarrativeConflict(_Record):
    code: Literal["destroyed_object_reappears", "knowledge_used_before_acquisition"]
    previous: SourceEvent
    current: SourceEvent


class NarrativeSnapshot(_Record):
    objects: tuple[SourceEvent, ...]
    knowledge: tuple[SourceEvent, ...]
    beliefs: tuple[SourceEvent, ...]
    conflicts: tuple[NarrativeConflict, ...]
    ignored_chapters: tuple[int, ...]


def _anchor(prose: str, excerpt: str) -> int:
    """Require one unique literal occurrence so replay cannot guess the chronology."""
    if not excerpt.strip():
        raise ValueError("Narrative evidence cannot be blank.")
    offset = prose.find(excerpt)
    if offset < 0 or prose.find(excerpt, offset + 1) >= 0:
        raise ValueError("Narrative evidence must occur exactly once in current chapter prose.")
    return offset


def _slot(event: NarrativeEvent) -> tuple[str, ...]:
    if isinstance(event, ObjectEvent):
        return ("object", event.object_id)
    return (event.kind, event.character_id, event.fact_id)


def _order(events: Iterable[SourceEvent]) -> tuple[SourceEvent, ...]:
    slots = {}
    for item in events:
        key = (item.source.offset, *_slot(item.event))
        old = slots.get(key)
        if old is not None and old != item:
            raise ValueError("Conflicting narrative events share an ambiguous source position.")
        slots[key] = item
    return tuple(slots[key] for key in sorted(slots))


def bind_chapter_events(
    chapter: int, prose: str, accepted_events: Iterable[NarrativeEvent],
) -> ChapterEventBatch:
    """Bind independently accepted events to a current chapter revision."""
    digest = source_digest(prose)
    events = []
    for item in accepted_events:
        if len(events) == 32:
            raise ValueError("A narrative checkpoint supports at most 32 events.")
        events.append(SourceEvent(
            source=SourcePoint(chapter=chapter, offset=_anchor(prose, item.excerpt), sha256=digest), event=item,
        ))
    return ChapterEventBatch(chapter=chapter, sha256=digest, events=_order(events))


def replay_narrative_state(
    chapters: Mapping[int, str], batches: Iterable[ChapterEventBatch], *, through_chapter: int | None = None,
) -> NarrativeSnapshot:
    """Reconstruct an edition prefix without reusing revised/missing source facts.

    Exact duplicate checkpoints are idempotent. Competing current checkpoints or
    structurally inconsistent evidence for the same chapter fail closed, leaving
    that chapter out of the derived state until it is re-adjudicated.
    """
    current = defaultdict(dict)
    ignored = set()
    for batch in batches:
        if through_chapter is not None and batch.chapter > through_chapter:
            continue
        prose = chapters.get(batch.chapter)
        if prose is None:
            ignored.add(batch.chapter)
            continue
        if batch.chapter not in current:
            current[batch.chapter] = {}
        if any(other.sha256 == batch.sha256 and other == batch for other in current[batch.chapter].values()):
            continue
        current[batch.chapter][len(current[batch.chapter])] = batch

    objects, knowledge, beliefs, conflicts = {}, {}, {}, []
    for chapter in sorted(current):
        prose = chapters[chapter]
        digest = source_digest(prose)
        candidates = [batch for batch in current[chapter].values() if batch.sha256 == digest]
        if len(candidates) != 1:
            ignored.add(chapter)
            continue
        try:
            events = _order(candidates[0].events)
            if any(item.source.chapter != chapter or item.source.sha256 != digest
                   or item.source.offset != _anchor(prose, item.event.excerpt) for item in events):
                raise ValueError("Narrative checkpoint has invalid source coordinates.")
        except ValueError:
            ignored.add(chapter)
            continue

        for item in events:
            event = item.event
            if isinstance(event, ObjectEvent):
                old = objects.get(event.object_id)
                if old and old.event.state == "destroyed" and event.state == "present":
                    conflicts.append(NarrativeConflict(
                        code="destroyed_object_reappears", previous=old, current=item,
                    ))
                else:
                    objects[event.object_id] = item
            elif isinstance(event, KnowledgeEvent):
                key = (event.character_id, event.fact_id)
                old = knowledge.get(key)
                if event.action == "uses":
                    if old and old.event.action == "does_not_know":
                        conflicts.append(NarrativeConflict(
                            code="knowledge_used_before_acquisition", previous=old, current=item,
                        ))
                    # Use neither proves how someone learned a fact nor creates knowledge.
                else:
                    knowledge[key] = item
            else:
                beliefs[event.character_id, event.fact_id] = item

    return NarrativeSnapshot(
        objects=tuple(objects[key] for key in sorted(objects)),
        knowledge=tuple(knowledge[key] for key in sorted(knowledge)),
        beliefs=tuple(beliefs[key] for key in sorted(beliefs)),
        conflicts=tuple(conflicts), ignored_chapters=tuple(sorted(ignored)),
    )
