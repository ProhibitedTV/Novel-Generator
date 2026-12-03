import json
from types import SimpleNamespace

from novel_generator.services.longform_runtime import _rewrite_manuscript_qa
from novel_generator.services.manuscript_qa_context import compile_manuscript_qa_capsules


def test_extreme_qa_packet_preserves_endings_inside_serialized_budget():
    chapters = [
        SimpleNamespace(
            chapter_number=number,
            title='\\\"' * 85,
            summary='\\\"' * 375,
            content=('\\\"' * 900) + f" Ending {number}.",
            word_count=200,
        )
        for number in range(1, 161)
    ]
    packet = compile_manuscript_qa_capsules(chapters, max_chars=30_000)

    serialized = json.dumps(packet.chapters, ensure_ascii=False, separators=(",", ":"))
    assert len(serialized) == packet.output_chars <= 30_000
    assert [row["chapter_number"] for row in packet.chapters] == list(range(1, 161))
    assert all(
        row["final_prose_closing_excerpt"].endswith(f"Ending {row['chapter_number']}.")
        for row in packet.chapters
    )


def test_qa_prompt_discloses_when_even_the_chapter_index_does_not_fit():
    chapters = [SimpleNamespace(chapter_number=n, content="The bell rang.") for n in range(1, 2001)]
    messages = [{
        "role": "user",
        "content": "Chapter summaries and QA notes:\n[]\n\nReturn a JSON object with exactly these keys:",
    }]
    packet = compile_manuscript_qa_capsules(chapters, max_chars=30_000)
    rewritten = _rewrite_manuscript_qa(messages, chapters, max_chars=30_000)[0]["content"]

    assert packet.output_chars <= 30_000
    assert 0 < packet.omitted_chapters == 2000 - len(packet.chapters)
    assert packet.chapters[-1]["chapter_number"] == 2000
    assert str(packet.omitted_chapters) + " chapter records were omitted" in rewritten
    assert "not a complete manuscript audit" in rewritten
