from __future__ import annotations

from types import SimpleNamespace

from novel_generator.services.chapter_recall import compile_chapter_recall
from novel_generator.services.recall_runtime import _wrap_builder


def _chapter(number: int, summary: str, consequence: str) -> SimpleNamespace:
    return SimpleNamespace(
        chapter_number=number,
        title=f"Chapter {number}",
        outline_summary=summary,
        summary=summary,
        continuity_update={
            "story_turn": {
                "irreversible_change": consequence,
                "protagonist_choice": f"Choice {number}",
                "permanent_consequence": consequence,
                "state_after": f"State {number}",
            }
        },
    )


def _run() -> SimpleNamespace:
    chapters = [
        _chapter(1, "Iris discovers a red cipher key in the abandoned observatory.", "The red cipher key is now in Iris's possession."),
        _chapter(2, "Iris hides the red cipher key from Tarin and leaves the observatory.", "Tarin does not know Iris kept the key."),
        _chapter(3, "The council imposes ration controls after a transit failure.", "Ration controls divide the district."),
        _chapter(4, "Mara negotiates with the dockworkers over fuel access.", "Mara owes the dockworkers a favor."),
        _chapter(5, "Iris survives a public hearing about the archive breach.", "The hearing makes Iris publicly accountable."),
        _chapter(6, "Iris and Mara repair their political alliance.", "Their alliance becomes conditional."),
        _chapter(7, "The Directorate searches the lower district for contraband.", "Search teams now control the lower district."),
        _chapter(8, "Iris evades the search teams and reaches Tarin.", "Iris and Tarin are reunited."),
    ]
    run = SimpleNamespace(chapters=chapters)
    for chapter in chapters:
        chapter.run = run
    return run


def test_chapter_recall_keeps_recent_context_and_retrieves_old_callback() -> None:
    packet = compile_chapter_recall(
        _run(),
        9,
        focus={
            "objective": "Use the red cipher key to unlock the observatory transmission before the Directorate arrives.",
            "reveal": "Tarin learns Iris kept the cipher key from him.",
        },
        max_chars=9_000,
        recent_chapters=2,
        relevant_chapters=3,
    ).payload

    numbers = [row["chapter_number"] for row in packet["chapters"]]
    assert 7 in numbers and 8 in numbers
    assert 1 in numbers or 2 in numbers
    callback_rows = [row for row in packet["chapters"] if row["selection"] == "relevant_callback"]
    assert any(row["chapter_number"] in {1, 2} for row in callback_rows)
    assert packet["_chapter_recall"]["relevant_callback_count"] >= 1


def test_recall_wrapper_injects_selected_old_chapter_without_full_history() -> None:
    run = _run()
    chapter = SimpleNamespace(
        chapter_number=9,
        title="The Cipher Opens",
        outline_summary="Iris uses the red cipher key while Tarin discovers she kept it secret.",
        summary="",
        run=run,
    )

    def build_chapter_plan_messages(run: object, chapter: object, outline_entry: dict) -> list[dict[str, str]]:
        return [
            {"role": "system", "content": "Plan the chapter."},
            {"role": "user", "content": "Current chapter outline:\n{}"},
        ]

    wrapped = _wrap_builder(
        build_chapter_plan_messages,
        max_chars=9_000,
        recent_chapters=2,
        relevant_chapters=3,
    )
    messages = wrapped(
        run,
        chapter,
        {
            "objective": "Use the red cipher key to unlock the observatory transmission.",
            "reveal": "Tarin learns Iris kept the key.",
        },
    )
    prompt = messages[-1]["content"]

    assert "Long-range chapter recall" in prompt
    assert "red cipher key" in prompt
    assert '"chapter_number":1' in prompt or '"chapter_number":2' in prompt
    assert '"chapter_number":7' in prompt and '"chapter_number":8' in prompt


def test_long_range_recall_retrieves_fact_omitted_from_outline_and_summary():
    run = _run()
    run.chapters[0].content = "The wind rose.\n\nIris burned the original orchard deed in the stove.\n\nShe left."
    run.chapters[0].summary = "Iris left the house."
    run.chapters[0].outline_summary = "Iris left the house."
    run.chapters[0].continuity_update = {}
    run.chapters[7].content = "The meeting ended."
    packet = compile_chapter_recall(run, 9, focus={"goal": "Find the original orchard deed"},
                                    recent_chapters=1, relevant_chapters=1)
    old = next(row for row in packet.payload["chapters"] if row["chapter_number"] == 1)
    assert old["actual_source_excerpts"] == [{
        "paragraph_number": 2, "excerpt": "Iris burned the original orchard deed in the stove.", "truncated": False}]
    assert "burned" not in old["summary"]
    assert all(row["chapter_number"] < 9 for row in packet.payload["chapters"])


def test_recall_excerpts_are_bounded_exact_and_do_not_evict_base_rows():
    run = _run()
    source = "Iris found the cipher key. " + "The lantern glowed. " * 80
    for chapter in run.chapters:
        chapter.content = source
    packet = compile_chapter_recall(run, 9, focus="Iris cipher key", max_chars=3000,
                                    recent_chapters=2, relevant_chapters=1)
    assert packet.output_chars <= 3000
    assert {7, 8} <= {row["chapter_number"] for row in packet.payload["chapters"]}
    for row in packet.payload["chapters"]:
        for excerpt in row.get("actual_source_excerpts", []):
            assert excerpt["excerpt"] == source[:600]
            assert excerpt["truncated"] is True


def test_recall_evidence_window_includes_late_callback_from_a_64_chapter_manuscript():
    rows = [_chapter(n, f"Idle scene {n}.", "The wind rose.") for n in range(1, 65)]
    evidence = "Iris burned the original orchard deed in the stove."
    prose = "Original. " + "The lantern glowed. " * 55 + evidence + " " + "The wind rose. " * 40
    rows[3].content = prose
    packet = compile_chapter_recall(
        SimpleNamespace(chapters=rows), 64, focus="original orchard deed",
        max_chars=3000, recent_chapters=2, relevant_chapters=1,
    )
    callback = next(row for row in packet.payload["chapters"] if row["chapter_number"] == 4)
    excerpt = callback["actual_source_excerpts"][0]
    assert evidence in excerpt["excerpt"]
    assert excerpt["excerpt"] in prose
    assert excerpt["paragraph_number"] == 1
    assert len(excerpt["excerpt"]) <= 600 and excerpt["truncated"]
    assert packet.output_chars <= 3000
    assert {62, 63} <= {row["chapter_number"] for row in packet.payload["chapters"]}


def test_recall_does_not_label_an_excerpt_as_evidence_when_matches_are_too_far_apart():
    run = _run()
    run.chapters[0].content = "Orchard. " + "The mist swirled. " * 60 + "Deed."
    packet = compile_chapter_recall(
        run, 9, focus="orchard deed", recent_chapters=0, relevant_chapters=1,
    )
    callback = next(row for row in packet.payload["chapters"] if row["chapter_number"] == 1)
    assert callback["matched_terms"] == ["deed", "orchard"]
    assert "actual_source_excerpts" not in callback


def test_long_range_recall_keeps_completed_prose_only_chapters_not_partial_drafts() -> None:
    from novel_generator.models import ChapterStatus

    evidence = "Iris burned the original orchard deed in the stove."
    rows = [
        _chapter(number, f"Unrelated incident {number}.", f"Consequence {number}.")
        for number in range(1, 65)
    ]
    for number, status in [
        (4, ChapterStatus.COMPLETED),
        (54, ChapterStatus.PENDING),
        (55, ChapterStatus.FAILED),
        (56, None),
        (64, ChapterStatus.COMPLETED),
    ]:
        row = rows[number - 1]
        row.summary = ""
        row.outline_summary = ""
        row.continuity_update = {}
        row.status = status
        row.content = "The wind rose.\n\n" + evidence

    packet = compile_chapter_recall(
        SimpleNamespace(chapters=rows), 64, focus="Find the original orchard deed",
        max_chars=3000, recent_chapters=2, relevant_chapters=4,
    )

    assert packet.output_chars <= 3000
    callbacks = [item for item in packet.payload["chapters"] if item["selection"] == "relevant_callback"]
    assert [item["chapter_number"] for item in callbacks] == [4]
    assert callbacks[0]["actual_source_excerpts"] == [{
        "paragraph_number": 2, "excerpt": evidence, "truncated": False,
    }]
    assert {row["chapter_number"] for row in packet.payload["chapters"]} == {4, 62, 63}
