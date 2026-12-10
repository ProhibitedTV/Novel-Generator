from __future__ import annotations

import json
from types import SimpleNamespace

from novel_generator.services.chapter_recall import compile_chapter_recall
from novel_generator.services.prompts import parse_continuity_update
from novel_generator.services.recall_runtime import _wrap_builder


PROSE = "Tessa fed the parchment into the stove. Even the wax seal vanished into ash."
EXCERPT = "Tessa fed the parchment into the stove."
OBSERVED = {
    "kind": "object",
    "subject": "orchard deed",
    "claim": "The original orchard deed was destroyed.",
    "excerpt": EXCERPT,
}


def _update(*facts, text=PROSE):
    raw = json.dumps({
        "chapter_outcome": "Tessa rejects the claim.",
        "current_patch_status": "",
        "world_state": "Winter continues.",
        "timeline_entry": "The ownership dispute escalates.",
        "source_evidence": facts,
        "source_evidence_sha256": "model-invented",
    })
    return parse_continuity_update(raw, source_text=text)


def _chapter(number, *, content, update=None, summary=""):
    return SimpleNamespace(chapter_number=number, status="completed", title=f"Chapter {number}",
                           outline_summary=summary, summary=summary, content=content,
                           continuity_update=update)


def test_grounding_ignores_forged_provenance_and_drops_unquoted_or_malformed_entries():
    phantom = {**OBSERVED, "excerpt": "Tessa burned a second deed in the courtyard."}
    malformed = {**OBSERVED, "kind": "guess"}
    update = _update(phantom, malformed, OBSERVED, OBSERVED)
    assert [row.model_dump() for row in update.source_evidence] == [OBSERVED]
    assert len(update.source_evidence_sha256) == 64
    assert not _update(OBSERVED, text=None).source_evidence
    assert not _update(OBSERVED, text="").source_evidence


def test_orchard_callback_reaches_actual_drafting_prompt_even_if_summary_omits_it():
    original = _chapter(16, content=PROSE, update=_update(OBSERVED).model_dump(exclude_unset=True))
    recent = _chapter(23, content="A storm filled the valley.", summary="The valley flooded.")
    run = SimpleNamespace(chapters=[original, recent])
    target = _chapter(24, content="", summary="The orchard deed decides the claim.")
    target.run = run

    def build_chapter_draft_messages(run, chapter, outline_entry):
        return [{"role": "user", "content": "Chapter outline:\n{}"}]

    wrapped = _wrap_builder(build_chapter_draft_messages, max_chars=3000, recent_chapters=1, relevant_chapters=1)
    prompt = wrapped(run, target, {"objective": "Resolve the orchard deed dispute."})[0]["content"]
    assert '"chapter_number":16' in prompt
    assert '"source_backed_notes":' in prompt
    assert EXCERPT in prompt
    assert "tentative interpretations" in prompt


def test_stale_context_and_unrelated_fact_are_not_injected():
    note = _update(OBSERVED).model_dump(exclude_unset=True)
    current = _chapter(16, content=PROSE, update=note, summary="orchard deed")
    changed = _chapter(16, content="This was a dream. " + PROSE, update=note, summary="orchard deed")

    def recall(chapter, focus):
        p = compile_chapter_recall(SimpleNamespace(chapters=[chapter]), 24, focus=focus)
        return p.payload["chapters"][0]

    # The quote still exists, but the prose revision is different.
    assert "source_backed_notes" not in recall(changed, "orchard deed")
    assert "source_backed_notes" not in recall(current, "orchard moonlight")
    assert recall(current, "orchard deed")["source_backed_notes"] == [OBSERVED]


def test_legacy_checkpoint_and_tight_budget_remain_valid():
    old = _chapter(1, content="Sentence one.", summary="orchard deed")
    candidate = _chapter(16, content=PROSE, update=_update(OBSERVED).model_dump(exclude_unset=True),
                         summary="orchard deed")
    packet = compile_chapter_recall(SimpleNamespace(chapters=[old, candidate]), 24,
                                    focus="orchard deed", max_chars=3000)
    assert packet.output_chars <= 3000
    assert "source_backed_notes" not in packet.payload["chapters"][0]
    assert packet.payload["chapters"][1]["source_backed_notes"] == [OBSERVED]
