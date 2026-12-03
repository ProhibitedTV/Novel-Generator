from __future__ import annotations

import json
from types import SimpleNamespace

from novel_generator.services.longform_runtime import _inject_quality_trend_audit
from novel_generator.services.quality_trends import compile_quality_trend_audit


def _chapter(number: int, *, score: float, words: int, mode: str, hook: str, warning: str = "") -> SimpleNamespace:
    warnings = [warning] if warning else []
    return SimpleNamespace(
        chapter_number=number,
        word_count=words,
        content="",
        plan=json.dumps({"chapter_mode": mode}),
        qa_notes={
            "forward_motion_score": score,
            "emotional_depth_score": score,
            "repetition_risk_score": score,
            "ending_hook_type": hook,
            "warnings": warnings,
            "revision_required": number == 9,
        },
    )


def _chapters() -> list[SimpleNamespace]:
    rows: list[SimpleNamespace] = []
    for number in range(1, 10):
        if number <= 3:
            rows.append(_chapter(number, score=9.0, words=2400, mode=f"mode_{number}", hook=f"hook_{number}"))
        elif number <= 6:
            rows.append(_chapter(number, score=8.0, words=2200, mode=f"mode_{number}", hook=f"hook_{number}"))
        else:
            rows.append(
                _chapter(
                    number,
                    score=6.5,
                    words=1600,
                    mode="investigation",
                    hook="document_reveal",
                    warning="Scenes are starting to resolve through repeated archive explanations.",
                )
            )
    return rows


def test_quality_trend_audit_detects_gradual_late_book_drift() -> None:
    audit = compile_quality_trend_audit(_chapters()).payload

    assert audit["length_trend"]["first_third_mean_words"] == 2400.0
    assert audit["length_trend"]["last_third_mean_words"] == 1600.0
    assert audit["length_trend"]["last_vs_first_percent"] == -33.3
    assert audit["score_trends"]["forward_motion_score"]["last_vs_first_delta"] == -2.5
    assert audit["score_trends"]["forward_motion_score"]["quality_direction_delta"] == -2.5
    assert audit["score_trends"]["repetition_risk_score"]["direction"] == "lower_is_better"
    assert audit["score_trends"]["repetition_risk_score"]["last_vs_first_delta"] == -2.5
    assert audit["score_trends"]["repetition_risk_score"]["quality_direction_delta"] == 2.5
    assert audit["structural_variety"]["longest_same_mode_run"] == {"mode": "investigation", "chapters": 3}
    assert audit["structural_variety"]["longest_same_ending_hook_run"] == {"type": "document_reveal", "chapters": 3}
    assert audit["revision_required_chapters"] == [9]
    assert audit["repeated_warnings"][0]["count"] == 3
    assert any("forward_motion_score drops" in flag for flag in audit["risk_flags"])
    assert not any("repetition_risk_score" in flag for flag in audit["risk_flags"])
    assert any("Average chapter length falls" in flag for flag in audit["risk_flags"])
    assert any("recur across multiple chapters" in flag for flag in audit["risk_flags"])


def test_quality_trend_audit_is_injected_into_manuscript_qa_prompt() -> None:
    messages = [
        {"role": "system", "content": "Return valid JSON only."},
        {"role": "user", "content": "Chapter summaries and QA notes:\n[]\n\nReturn a JSON object."},
    ]

    rewritten = _inject_quality_trend_audit(messages, _chapters())
    prompt = rewritten[-1]["content"]

    assert prompt.startswith("Whole-book quality trend audit")
    assert '"last_vs_first_percent":-33.3' in prompt
    assert '"revision_required_chapters":[9]' in prompt
    assert '"direction":"lower_is_better"' in prompt


def test_duplicate_severity_buckets_do_not_create_phantom_whole_book_warning() -> None:
    rows = [_chapter(n, score=8, words=2200, mode=f"mode_{n}", hook=f"hook_{n}") for n in range(1, 33)]
    row = rows[5]
    row.qa_notes.update({
        "warnings": ["Repeated exposition.", "Repeated exposition."],
        "soft_warnings": ["Repeated exposition."],
        "blocking_issues": ["Repeated exposition."],
    })

    audit = compile_quality_trend_audit(rows).payload

    assert audit["repeated_warnings"] == []
    assert not any("warnings recur across multiple chapters" in flag for flag in audit["risk_flags"])


def test_real_recurrence_records_distinct_chapters_despite_case_and_bucket_overlap() -> None:
    rows = [_chapter(n, score=8, words=2200, mode=f"mode_{n}", hook=f"hook_{n}") for n in range(1, 33)]
    rows[5].qa_notes["warnings"] = ["Repeated exposition.", "Repeated exposition."]
    rows[30].qa_notes["blocking_issues"] = ["  REPEATED   exposition.  "]
    # A duplicate saved row is not evidence of a second chapter.
    rows.append(rows[30])

    audit = compile_quality_trend_audit(rows).payload

    assert audit["repeated_warnings"] == [
        {"warning": "Repeated exposition.", "count": 2, "chapter_numbers": [6, 31]},
    ]
