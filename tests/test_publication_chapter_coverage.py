"""The publication gate requires an intact manuscript, not just enough words."""

from types import SimpleNamespace

import pytest

from novel_generator.schemas import ManuscriptQaReport
from novel_generator.services import pipeline
from novel_generator.services.publication_guard_runtime import _wrap_readiness_gate


def _run_with_32_chapters():
    chapters = [
        SimpleNamespace(
            chapter_number=number,
            content=f"At station {number}, Mara sealed the door just before dawn.",
            word_count=10,
            title=f"Station {number}",
        )
        for number in range(1, 33)
    ]
    return SimpleNamespace(
        quality_profile="publication",
        chapters=chapters,
        requested_chapters=32,
        target_word_count=320,
        min_words_per_chapter=0,
        max_words_per_chapter=25,
    )


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        ("missing", "Missing requested chapter(s): 32."),
        ("duplicate", "Duplicate chapter number(s): 31."),
        ("unexpected", "Chapter number(s) outside the requested range 1–32: 33."),
        ("blank", "Chapter(s) without manuscript prose: 32."),
        (None, None),
    ],
)
def test_real_gate_vetoes_incomplete_32_chapter_manuscripts(monkeypatch, damage, expected):
    run = _run_with_32_chapters()
    if damage == "missing":
        run.chapters.pop()
    elif damage == "duplicate":
        run.chapters[-1].chapter_number = 31
    elif damage == "unexpected":
        run.chapters[-1].chapter_number = 33
    elif damage == "blank":
        run.chapters[-1].content = " \n\t"
    events = []
    monkeypatch.setattr(pipeline, "record_event", lambda _, __, name, payload: events.append((name, payload)))
    gate = _wrap_readiness_gate(pipeline._apply_publication_readiness_gate, pipeline_module=pipeline)

    result = gate(SimpleNamespace(commit=lambda: None), run, ManuscriptQaReport())

    if expected is None:
        assert result.publication_readiness_label == "publication-ready"
        assert not any(name == "publication_readiness_guard_applied" for name, _ in events)
    else:
        assert result.publication_readiness_label == "needs editorial revision"
        assert result.publication_readiness_scores["publication_readiness"] < pipeline.PUBLICATION_READINESS_THRESHOLD
        assert f"Publication blocker: {expected}" in result.warnings
        assert events[-1][0] == "publication_readiness_guard_applied"
        assert expected in events[-1][1]["blockers"]
