from __future__ import annotations

import json
from types import SimpleNamespace

from novel_generator.services.context_runtime import _rewrite_manuscript_chapters, _wrap_developmental_rewrite
from novel_generator.services.manuscript_context import compile_manuscript_capsules


def _chapters(count: int = 64) -> list[SimpleNamespace]:
    chapters: list[SimpleNamespace] = []
    for index in range(1, count + 1):
        chapters.append(
            SimpleNamespace(
                chapter_number=index,
                title=f"Chapter {index}",
                outline_summary=(f"Iris pursues objective {index} while Tarin complicates it. " * 20).strip(),
                summary=(f"Chapter {index} permanently changes leverage around the vault. " * 30).strip(),
                word_count=2_500,
                content=(f"Opening scene material for chapter {index}. " * 300)
                + (f" Closing consequence for chapter {index}." * 300),
                continuity_update={
                    "story_turn": {
                        "irreversible_change": f"Irreversible change {index}. " * 8,
                        "protagonist_choice": f"Iris chooses route {index}.",
                        "choice_alternatives": [f"Alternative {index}."],
                        "permanent_consequence": f"Permanent consequence {index}. " * 8,
                        "why_this_chapter_cannot_be_cut": f"Structural reason {index}.",
                        "state_before": f"State before {index}.",
                        "state_after": f"State after {index}. " * 8,
                    }
                },
                qa_notes={
                    "revision_required": index % 3 == 0,
                    "forward_motion_score": 7,
                    "repetition_risk_score": 4,
                    "warnings": [f"Warning {index} about repeated mechanics."],
                    "focus": [f"Focus {index} on human consequence."],
                },
            )
        )
    return chapters


def test_manuscript_capsules_keep_every_chapter_inside_budget() -> None:
    chapters = _chapters()

    packet = compile_manuscript_capsules(chapters, max_chars=30_000)

    assert len(packet.chapters) == 64
    assert packet.output_chars <= 30_000
    assert [item["chapter_number"] for item in packet.chapters] == list(range(1, 65))
    assert packet.mode in {"detailed", "compact", "minimal"}


def test_developmental_prompt_rewrite_removes_full_manuscript_prose() -> None:
    chapters = _chapters(8)
    original_payload = [
        {
            "chapter_number": chapter.chapter_number,
            "title": chapter.title,
            "content": chapter.content,
        }
        for chapter in chapters
    ]
    messages = [
        {
            "role": "user",
            "content": (
                "Create a developmental plan.\n\n"
                "Full manuscript chapters:\n"
                + json.dumps(original_payload, indent=2)
                + "\n\nReturn a JSON object with exactly these keys:\n{\"chapter_actions\": []}"
            ),
        }
    ]

    rewritten = _rewrite_manuscript_chapters(messages, chapters, max_chars=30_000)
    content = rewritten[0]["content"]

    assert len(content) < len(messages[0]["content"])
    assert "opening_excerpt" in content or "closing_excerpt" in content or "story_turn" in content
    assert chapters[0].content not in content
    assert "Return a JSON object with exactly these keys:" in content


def test_developmental_capsules_are_not_misrepresented_as_full_source():
    messages = [{"role": "user", "content":
        "Full manuscript chapters:\n[]\n\nReturn a JSON object with exactly these keys:\n{}"}]
    rewritten = _rewrite_manuscript_chapters(messages, _chapters(2), max_chars=30000)
    assert "NOT full chapter prose" in rewritten[0]["content"]
    assert "Full manuscript chapters:" not in rewritten[0]["content"]



def test_many_chapter_developmental_map_uses_the_real_serialized_budget():
    chapters = _chapters(256)
    packet = compile_manuscript_capsules(chapters, max_chars=30_000)
    assert packet.output_chars == len(json.dumps(packet.chapters, ensure_ascii=False, separators=(",", ":")))
    assert packet.output_chars <= 30_000
    assert len(packet.chapters) == 256
    assert packet.omitted_chapters == 0


def test_developmental_prompt_reports_missing_chapters_when_index_cannot_fit():
    chapters = [SimpleNamespace(chapter_number=n, title="Dense title") for n in range(1, 1501)]
    packet = compile_manuscript_capsules(chapters, max_chars=30_000)
    assert packet.mode == "index" and packet.output_chars <= 30_000
    assert packet.chapters[0]["chapter_number"] == 1
    assert packet.chapters[-1]["chapter_number"] == 1500
    assert packet.omitted_chapters == 1500 - len(packet.chapters) > 0
    messages = [{"role": "user", "content": "Full manuscript chapters:\n[]\n\nReturn a JSON object with exactly these keys:\n{}"}]
    rewritten = _rewrite_manuscript_chapters(messages, chapters, max_chars=30_000)
    assert f"{packet.omitted_chapters} chapter records were omitted" in rewritten[0]["content"]
    assert "do not infer those chapters were reviewed" in rewritten[0]["content"]



def test_wrapped_developmental_builder_discloses_missing_chapter_level_evidence():
    from novel_generator.services.prompts import build_developmental_rewrite_messages

    builder = _wrap_developmental_rewrite(build_developmental_rewrite_messages, max_chars=30_000)
    chapters = _chapters(256)
    packet = compile_manuscript_capsules(chapters, max_chars=30_000)
    assert packet.mode == "minimal"
    messages = builder(
        project=SimpleNamespace(title="Synthetic full-length novel"),
        story_bible={},
        continuity_ledger={},
        qa_report=SimpleNamespace(model_dump=lambda: {"summary": "Separate QA report"}),
        chapters=chapters,
    )

    content = messages[-1]["content"]
    assert "Chapter excerpts and per-chapter QA notes are absent." in content
    assert "Separate QA report" in content
    assert "Opening scene material for chapter" not in content
    assert "Return a JSON object with exactly these keys:" in content
    assert '"chapter_number":256' in content
