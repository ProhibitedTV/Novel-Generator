import json

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.models import ChapterStatus, GenerationRun
from novel_generator.repositories import record_event
from novel_generator.services.continuity_evidence import source_digest
from novel_generator.services.narrative_checkpoints import (
    EVENT_TYPE, load_narrative_checkpoint_state, save_adjudicated_checkpoint,
)
from novel_generator.services.narrative_state import ObjectEvent
from test_autonomous_editorial import make_run

BURN = "The original deed burned into ash."
RETURN = "Tessa brought the intact original deed into court."


def save(session, run, number, text, state, identity="orchard-deed", expected=None):
    return save_adjudicated_checkpoint(
        session, run, chapter_number=number, expected_source_sha256=expected or source_digest(text),
        accepted_events=[ObjectEvent(kind="object", object_id=identity, state=state, excerpt=text)],
    )


def test_checkpoint_survives_restart_and_rejects_stale_prose(configured_environment):
    factory = get_session_factory()
    with factory() as session:
        run = make_run(session, chapters=3)
        key = run.id
        run.chapters[0].content = BURN
        run.chapters[2].content = RETURN
        assert save(session, run, 1, BURN, "destroyed")
        assert not save(session, run, 1, BURN, "destroyed")
        assert save(session, run, 3, RETURN, "present")
        session.commit()
    with factory() as session:
        run = session.get(GenerationRun, key)
        stored = [item.payload for item in run.events if item.event_type == EVENT_TYPE]
        assert len(stored) == 2
        assert BURN not in json.dumps(stored)
        assert RETURN not in json.dumps(stored)
        snapshot = load_narrative_checkpoint_state(run)
        [conflict] = snapshot.conflicts
        assert conflict.previous.event.excerpt == BURN
        assert conflict.current.event.excerpt == RETURN
        assert not load_narrative_checkpoint_state(run, through_chapter=2).conflicts

        revised = "Tessa brought the intact certified copy into court."
        run.chapters[2].content = revised
        assert load_narrative_checkpoint_state(run).ignored_chapters == (3,)
        with pytest.raises(ValueError, match="source has changed"):
            save(session, run, 3, revised, "present", expected=source_digest(RETURN))
        assert save(session, run, 3, revised, "present", identity="certified-copy")
        result = load_narrative_checkpoint_state(run)
        assert not result.ignored_chapters and not result.conflicts
        assert {event.event.object_id for event in result.objects} == {"orchard-deed", "certified-copy"}


def test_checkpoint_rejects_competing_verdict_and_unfinished_chapter(configured_environment):
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        run.chapters[0].content = BURN
        run.chapters[1].content = RETURN
        run.chapters[1].status = ChapterStatus.PENDING
        assert save(session, run, 1, BURN, "destroyed")
        with pytest.raises(ValueError, match="different adjudicated checkpoint"):
            save(session, run, 1, BURN, "present")
        with pytest.raises(ValueError, match="completed chapter"):
            save(session, run, 2, RETURN, "present")


def test_corrupted_range_does_not_become_current_evidence(configured_environment):
    with get_session_factory()() as session:
        run = make_run(session)
        run.chapters[0].content = BURN + " " + RETURN
        assert save(session, run, 1, BURN, "destroyed", expected=source_digest(run.chapters[0].content))
        good = next(item.payload for item in run.events if item.event_type == EVENT_TYPE)
        corrupted = json.loads(json.dumps(good))
        corrupted["events"][0]["offset"] = len(BURN) + 1
        record_event(session, run, EVENT_TYPE, corrupted)
        state = load_narrative_checkpoint_state(run)
        assert state.ignored_chapters == (1,)
        assert not state.objects
