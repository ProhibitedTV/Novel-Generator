"""Final prose edits must not add document wrappers in the middle of a chapter."""

from types import SimpleNamespace

import pytest

from novel_generator.services.publication_guard_runtime import guard_final_edit_regressions


_PROSE = "Mara secured the locked cabinet before the council arrived.\n\n" * 32


@pytest.mark.parametrize(
    ("before_prefix", "insertion", "expected"),
    [
        ("", "  ## Chapter 7: The Archive\n\n", "chapter heading"),
        ("# Chapter 1: Arrival\n\n", "# Chapter 8: The Archive\n\n", "chapter heading"),
        ("", "~~~text\nA replacement scene.\n~~~\n\n", "markdown fence"),
        ("\x60\x60\x60\nAn existing fragment.\n\x60\x60\x60\n\n", "\x60\x60\x60\nA new fragment.\n\x60\x60\x60\n\n", "markdown fence"),
        ("# Chapter 1: Arrival\n\n", "", None),
        ("", "Chapter 7 was the only chapter Mara remembered.\n\n", None),
        ("", "## Archive Notes\n\n", None),
    ],
)
def test_final_edit_only_rolls_back_new_chapter_wrappers(before_prefix, insertion, expected):
    before = before_prefix + _PROSE
    after = before.replace("Mara secured", "Mara latched", 1)
    after = after.replace("\n\nMara secured", "\n\n" + insertion + "Mara secured", 1)
    chapter = SimpleNamespace(chapter_number=1, content=after, word_count=len(after.split()))
    commits = []
    events = []

    rolled_back = guard_final_edit_regressions(
        SimpleNamespace(commit=lambda: commits.append(True)),
        SimpleNamespace(min_words_per_chapter=0, max_words_per_chapter=0),
        [chapter],
        {1: (before, len(before.split()))},
        pipeline_module=SimpleNamespace(record_event=lambda *args: events.append(args[-1])),
    )

    if expected:
        assert rolled_back == [1]
        assert chapter.content == before
        assert chapter.word_count == len(before.split())
        assert len(commits) == 1
        assert any(expected in reason for reason in events[0]["reasons"])
    else:
        assert rolled_back == []
        assert chapter.content == after
        assert not commits and not events
