import pytest
from pydantic import ValidationError

from novel_generator.services.narrative_state import (
    BeliefEvent, ChapterEventBatch, KnowledgeEvent, ObjectEvent,
    bind_chapter_events, replay_narrative_state,
)


def object_event(state, excerpt, object_id="original-deed"):
    return ObjectEvent(kind="object", object_id=object_id, state=state, excerpt=excerpt)


def knowledge(action, excerpt, character_id="felicity"):
    return KnowledgeEvent(kind="knowledge", character_id=character_id, fact_id="vault-code", action=action,
                          excerpt=excerpt)


@pytest.mark.parametrize("end", (32, 64))
def test_distant_reappearance_does_not_overwrite_destruction(end):
    burn = "The original deed crumbled into ash."
    returns = "She dropped the intact original deed on the desk."
    copy = "She held the certified copy of the deed."
    before = bind_chapter_events(1, burn, [object_event("destroyed", burn)])
    after = bind_chapter_events(end, f"{returns} {copy}",
                                [object_event("present", copy, "certified-copy"), object_event("present", returns)])
    chapters = {1: burn, end: f"{returns} {copy}"}
    snapshot = replay_narrative_state(chapters, [after, before, before])
    assert snapshot == replay_narrative_state(chapters, [before, after])
    assert [row.event.state for row in snapshot.objects] == ["present", "destroyed"]
    [conflict] = snapshot.conflicts
    assert conflict.code == "destroyed_object_reappears"
    assert (conflict.previous.source.chapter, conflict.current.source.chapter) == (1, end)
    assert conflict.current.event.excerpt == returns
    assert not replay_narrative_state(chapters, [after, before], through_chapter=end - 1).conflicts


def test_belief_is_not_world_state_and_later_discovery_allows_use():
    unknown = "Felicity had never seen any digits of the code."
    believes = "Felicity assumed the code was hidden in the letter."
    discovers = "June showed Felicity each handwritten digit."
    uses = "Felicity entered the code and opened the vault."
    b1 = bind_chapter_events(1, f"{unknown} {believes}", [
        knowledge("does_not_know", unknown),
        BeliefEvent(kind="belief", character_id="felicity", fact_id="vault-code", believes=True, excerpt=believes),
    ])
    b2 = bind_chapter_events(2, f"{discovers} {uses}", [knowledge("uses", uses), knowledge("learns", discovers)])
    ch = {1: f"{unknown} {believes}", 2: f"{discovers} {uses}"}
    state = replay_narrative_state(ch, [b2, b1])
    assert not state.conflicts
    assert state.knowledge[0].event.action == "learns"
    assert state.beliefs[0].event.believes is True
    bad = replay_narrative_state({1: ch[1], 2: uses}, [b1, bind_chapter_events(2, uses, [knowledge("uses", uses)])])
    assert bad.conflicts[0].code == "knowledge_used_before_acquisition"
    assert bad.knowledge[0].event.action == "does_not_know"


def test_unknown_is_not_inferred_from_missing_evidence_or_another_character():
    other = "June had never seen the digits of the code."
    uses = "Felicity entered the code and opened the vault."
    result = replay_narrative_state({1: other, 2: uses}, [
        bind_chapter_events(1, other, [knowledge("does_not_know", other, "june")]),
        bind_chapter_events(2, uses, [knowledge("uses", uses)]),
    ])
    assert not result.conflicts
    assert [row.event.character_id for row in result.knowledge] == ["june"]


def test_revision_invalidates_old_facts_even_if_excerpt_still_occurs():
    burn = "The original deed crumbled into ash."
    revised = f"{burn} She woke from the dream."
    old = bind_chapter_events(1, burn, [object_event("destroyed", burn)])
    assert ChapterEventBatch.model_validate_json(old.model_dump_json()) == old
    stale = replay_narrative_state({1: revised}, [old])
    assert stale.ignored_chapters == (1,)
    assert not stale.objects
    replacement = bind_chapter_events(1, revised, [])
    current = replay_narrative_state({1: revised}, [replacement, old])
    assert not current.ignored_chapters
    assert not current.objects


def test_wrong_anchor_or_competing_current_checkpoint_is_not_applied():
    burn = "The original deed crumbled into ash."
    clean = bind_chapter_events(1, burn, [object_event("destroyed", burn)])
    forged = clean.model_dump()
    forged["events"][0]["source"]["offset"] = 1
    result = replay_narrative_state({1: burn}, [ChapterEventBatch.model_validate(forged)])
    assert result.ignored_chapters == (1,)
    assert not result.objects
    assert replay_narrative_state({1: burn}, [clean, bind_chapter_events(1, burn, [])]).ignored_chapters == (1,)


def test_refuse_duplicate_quote_absent_quote_unordered_slot_and_future_version():
    burn = "The original deed crumbled into ash."
    event = object_event("destroyed", burn)
    for invalid_prose in ("A completely different scene.", f"{burn} {burn}"):
        with pytest.raises(ValueError, match="exactly once"):
            bind_chapter_events(1, invalid_prose, [event])
    with pytest.raises(ValueError, match="ambiguous source position"):
        bind_chapter_events(1, burn, [event, object_event("present", burn)])
    raw = bind_chapter_events(1, burn, [event]).model_dump()
    raw["version"] = 2
    with pytest.raises(ValidationError):
        ChapterEventBatch.model_validate(raw)
