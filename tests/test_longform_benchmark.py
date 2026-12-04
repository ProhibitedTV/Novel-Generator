from __future__ import annotations

from novel_generator.schemas import ManuscriptQaReport
from novel_generator.services.ending_debt import compile_ending_debt_audit
from novel_generator.services.longform_benchmark import build_synthetic_longform_run, run_longform_benchmark
from novel_generator.services.manuscript_qa_context import compile_manuscript_qa_capsules
from novel_generator.services.publication_guard_runtime import compile_publication_blockers


def test_longform_benchmark_passes_all_architecture_checks() -> None:
    report = run_longform_benchmark(32)

    assert report["passed"] is True
    assert report["score"] == "9/9"
    assert all(report["checks"].values())
    assert 4 in report["observations"]["recall_chapters"]
    assert report["observations"]["tarin_last_touched_chapter"] == 5
    assert report["observations"]["tarin_dormant_for_chapters"] >= 5
    assert report["observations"]["adaptive_target_words"] > 1800
    assert report["observations"]["ending_phase"] == "resolution_priority"
    assert report["observations"]["memory_output_chars"] <= 6000
    assert report["observations"]["developmental_context_chars"] <= 30000
    assert report["observations"]["qa_context_chars"] <= 30000
    assert report["observations"]["forward_motion_quality_delta"] <= -1.25
    assert report["observations"]["late_book_length_delta_percent"] <= -25
    assert report["observations"]["quality_risk_flags"]


def test_synthetic_longform_final_qa_retains_prose_and_exposes_publication_blockers() -> None:
    run = build_synthetic_longform_run(32)
    qa_capsules = compile_manuscript_qa_capsules(run.chapters, max_chars=30_000)
    debt = compile_ending_debt_audit(run, run.chapters).payload
    blockers = compile_publication_blockers(run, ManuscriptQaReport())

    assert len(qa_capsules.chapters) == len(run.chapters)
    assert qa_capsules.output_chars <= 30_000
    assert all(row.get("final_prose_closing_excerpt") for row in qa_capsules.chapters)
    assert debt["_ending_debt_audit"]["central_candidate_count"] >= 1
    assert any("ending promise" in blocker for blocker in blockers)
    assert any("materially under target" in blocker for blocker in blockers)


def test_synthetic_64_chapter_benchmark_exercises_feasible_behind_pace_case() -> None:
    run = build_synthetic_longform_run(64)
    report = run_longform_benchmark(64)

    assert run.target_word_count == 160_000
    assert run.min_words_per_chapter * 64 <= run.target_word_count <= run.max_words_per_chapter * 64
    assert report["observations"]["pace_status"] == "behind"
    assert report["observations"]["pace_delta_words"] == -6_900
    assert report["observations"]["adaptive_target_words"] == 2_669
    assert report["observations"]["target_reachable_with_configured_max"] is True
    assert report["score"] == "9/9"


def test_synthetic_pacing_fixture_metadata_matches_actual_prose_length() -> None:
    for size in (32, 64):
        run = build_synthetic_longform_run(size)
        assert run.chapters[0].word_count == 2_200
        assert run.chapters[-1].word_count == 1_600
        assert all(chapter.word_count == len(chapter.content.split()) for chapter in run.chapters)



def test_24_chapter_fixture_places_the_callback_at_the_tested_beat() -> None:
    run = build_synthetic_longform_run(24)
    assert "obsidian witness key" in run.chapters[3].content
    assert "obsidian witness key" in run.outline[20]["objective"]
    assert run.chapters[3].word_count == len(run.chapters[3].content.split())
    report = run_longform_benchmark(24)
    assert report["checks"]["buried_callback_recalled"]
    assert report["score"] == "9/9"
