from __future__ import annotations

import functools
import inspect
import re
from collections import Counter
from itertools import islice
from typing import Any, Callable, Iterable

from .editorial import ABSTRACT_ENDING_PATTERNS, META_LANGUAGE_PATTERNS
from .ending_debt import compile_ending_debt_audit


_INSTALLED = False
_INTENTIONAL_CLOSURE_MARKERS = (
    "intentional aftermath",
    "intentional sequel",
    "intentionally unresolved",
    "deliberate sequel",
    "deliberately unresolved",
    "purposefully left open",
    "resolved on page",
    "paid off on page",
    "transformed into aftermath",
)
_NEGATION_RE = re.compile(r"\b(?:not|never|isn't|wasn't|isnt|wasnt|without)\b", re.IGNORECASE)
_UNCERTAIN_CLOSURE_RE = re.compile(
    r"\b(?:whether|unclear|uncertain|doubt|unknown|unconfirmed|unverified|possibly|maybe|might|could|may|"
    r"appears?|seems?|needs?\s+(?:review|verification)|not\s+established|should|would|proposed|unless|provided\s+that)\b",
    re.IGNORECASE,
)
_CONDITIONAL_CLOSURE_RE = re.compile(r"^(?:if|assuming)\b", re.IGNORECASE)
_DISAVOWED_CLOSURE_RE = re.compile(
    r"\b(?:but|however|yet)\b.*\b(?:never\s+(?:shows?|depicts?|demonstrates?)|"
    r"not\s+(?:shown|depicted|demonstrated|supported|earned)|no\s+(?:on-page\s+)?evidence)\b",
    re.IGNORECASE,
)
_CLOSURE_CLAUSES_RE = re.compile(r"[^.!?;]+(?:[.!?;]+|$)")
# Keep the historical first-line plain-heading check, but only treat explicit
# Markdown syntax as a heading later in the prose.
_CHAPTER_HEADING_RE = re.compile(
    r"(?:\A\s*(?:#{1,6}[ \t]*)?|^[ \t]{0,3}#{1,6}[ \t]+)chapter[ \t]+\d+\b",
    re.IGNORECASE | re.MULTILINE,
)
_MARKDOWN_FENCE_RE = re.compile(r"^[ \t]*(?:```|~~~)", re.MULTILINE)
_CLASSIFICATION_TERM_RE = re.compile(r"[a-z0-9][a-z0-9_\-']{2,}")
_CLASSIFICATION_STOP = {
    "about",
    "after",
    "again",
    "being",
    "book",
    "central",
    "chapter",
    "ending",
    "final",
    "from",
    "have",
    "into",
    "live",
    "open",
    "promise",
    "story",
    "still",
    "that",
    "their",
    "there",
    "these",
    "they",
    "this",
    "thread",
    "with",
}


def _word_count(chapter: Any) -> int:
    """Use final prose as the source of truth; stored metadata is only a no-content fallback."""

    content = getattr(chapter, "content", None)
    if content is not None:
        return len(str(content).split())
    stored = getattr(chapter, "word_count", None)
    try:
        value = int(stored or 0)
    except (TypeError, ValueError):
        value = 0
    return max(0, value)


def _chapters(run: Any) -> list[Any]:
    return sorted(
        list(getattr(run, "chapters", None) or []),
        key=lambda chapter: int(getattr(chapter, "chapter_number", 0) or 0),
    )


def _positive_classification_note(note: str) -> bool:
    lowered = " ".join(str(note or "").lower().split())
    if (not lowered or "?" in lowered or _UNCERTAIN_CLOSURE_RE.search(lowered)
            or _CONDITIONAL_CLOSURE_RE.search(lowered)):
        return False
    for marker in _INTENTIONAL_CLOSURE_MARKERS:
        start = lowered.find(marker)
        if start < 0:
            continue
        prefix = lowered[max(0, start - 32) : start]
        remainder = lowered[start + len(marker) :]
        if not _NEGATION_RE.search(prefix) and not _DISAVOWED_CLOSURE_RE.search(remainder):
            return True
    return False


def _classification_terms(value: Any) -> set[str]:
    return {
        term
        for term in _CLASSIFICATION_TERM_RE.findall(str(value or "").lower())
        if term not in _CLASSIFICATION_STOP
    }


def _unclassified_central_debt(debt: dict[str, Any], qa_report: Any) -> list[dict[str, Any]]:
    """Require explicit candidate-specific closure instead of accepting one unrelated positive note."""

    raw_candidates = debt.get("central_ending_debt_candidates", []) if isinstance(debt, dict) else []
    candidates = [item for item in raw_candidates if isinstance(item, dict)]
    # A candidate must overlap the part of the note that actually makes a
    # positive classification, not an adjacent question about another arc.
    positive_notes = [
        clause
        for note in list(getattr(qa_report, "ending_coherence_notes", None) or [])
        for clause in _CLOSURE_CLAUSES_RE.findall(" ".join(str(note or "").split()))
        if _positive_classification_note(clause)
    ]
    if not candidates:
        return []
    if not positive_notes:
        return candidates

    note_terms = [_classification_terms(note) for note in positive_notes]
    unclassified: list[dict[str, Any]] = []
    for candidate in candidates:
        candidate_terms = _classification_terms(candidate.get("text", ""))
        if not candidate_terms:
            unclassified.append(candidate)
            continue
        matched = False
        for terms in note_terms:
            overlap = len(candidate_terms & terms)
            coverage = overlap / max(1, len(candidate_terms))
            if overlap >= 2 and coverage >= 0.35:
                matched = True
                break
        if not matched:
            unclassified.append(candidate)
    return unclassified


def _pattern_hits(text: str, patterns: list[str]) -> set[str]:
    return {
        pattern
        for pattern in patterns
        if re.search(pattern, text or "", flags=re.IGNORECASE)
    }


def _new_final_edit_semantic_regressions(before: str, after: str) -> list[str]:
    """Detect deterministic editorial failures introduced by the final edit itself."""

    reasons: list[str] = []
    before_meta = _pattern_hits(before, META_LANGUAGE_PATTERNS)
    after_meta = _pattern_hits(after, META_LANGUAGE_PATTERNS)
    introduced_meta = after_meta - before_meta
    if introduced_meta:
        reasons.append("final edit introduced meta/outlining language")

    before_ending = before[-1_400:]
    after_ending = after[-1_400:]
    before_abstract = _pattern_hits(before_ending, ABSTRACT_ENDING_PATTERNS)
    after_abstract = _pattern_hits(after_ending, ABSTRACT_ENDING_PATTERNS)
    introduced_abstract = after_abstract - before_abstract
    if introduced_abstract:
        reasons.append("final edit introduced a new abstract/outline-summary ending pattern")

    if len(_CHAPTER_HEADING_RE.findall(after)) > len(_CHAPTER_HEADING_RE.findall(before)):
        reasons.append("final edit introduced a chapter heading despite prose-only instructions")
    if len(_MARKDOWN_FENCE_RE.findall(after)) > len(_MARKDOWN_FENCE_RE.findall(before)):
        reasons.append("final edit introduced a markdown fence into manuscript prose")
    return reasons


def _chapter_coverage_blockers(run: Any, chapters: list[Any]) -> list[str]:
    """Check chapter identity and saved prose independently of the word budget."""
    counts = Counter(int(getattr(chapter, "chapter_number", 0) or 0) for chapter in chapters)
    try:
        requested = int(getattr(run, "requested_chapters", 0) or 0)
    except (TypeError, ValueError):
        requested = 0

    blockers: list[str] = []

    def add(prefix: str, numbers: Iterable[int], *, count: int | None = None) -> None:
        first = list(islice(numbers, 13))
        if first:
            suffix = ""
            if len(first) > 12:
                suffix = f" (and {count - 12} more)" if count is not None else " (and more)"
            blockers.append(f"{prefix}: " + ", ".join(map(str, first[:12])) + suffix + ".")

    add("Duplicate chapter number(s)", (number for number, count in counts.items() if count > 1))
    if requested > 0:
        valid_count = sum(1 <= number <= requested for number in counts)
        if valid_count < requested:
            add(
                "Missing requested chapter(s)",
                (number for number in range(1, requested + 1) if number not in counts),
                count=requested - valid_count,
            )
        add(f"Chapter number(s) outside the requested range 1–{requested}",
            (number for number in counts if not 1 <= number <= requested))

    blank = sorted({
        int(getattr(chapter, "chapter_number", 0) or 0)
        for chapter in chapters
        if not str(getattr(chapter, "content", "") or "").strip()
    })
    add("Chapter(s) without manuscript prose", blank)
    return blockers


def compile_publication_blockers(run: Any, qa_report: Any) -> list[str]:
    """Return deterministic conditions that should veto a publication-ready label.

    The guard intentionally does not fail the run. It only prevents a finished manuscript from being
    mislabeled publication-ready when book-scale requirements are visibly unmet.
    """

    chapters = _chapters(run)
    if not chapters:
        return ["No completed chapters were available to the publication-readiness guard."]
    blockers = _chapter_coverage_blockers(run, chapters)

    total_words = sum(_word_count(chapter) for chapter in chapters)
    try:
        target_words = int(getattr(run, "target_word_count", 0) or 0)
    except (TypeError, ValueError):
        target_words = 0
    if target_words > 0:
        ratio = total_words / target_words
        if ratio < 0.90:
            blockers.append(
                f"Final manuscript is materially under target at {total_words:,} words versus {target_words:,} ({ratio:.0%})."
            )
        elif ratio > 1.15:
            blockers.append(
                f"Final manuscript is materially over target at {total_words:,} words versus {target_words:,} ({ratio:.0%})."
            )

    try:
        minimum = int(getattr(run, "min_words_per_chapter", 0) or 0)
    except (TypeError, ValueError):
        minimum = 0
    try:
        maximum = int(getattr(run, "max_words_per_chapter", 0) or 0)
    except (TypeError, ValueError):
        maximum = 0

    if minimum > 0:
        severe_low = [
            int(getattr(chapter, "chapter_number", 0) or 0)
            for chapter in chapters
            if _word_count(chapter) < max(1, int(minimum * 0.85))
        ]
        if severe_low:
            blockers.append(
                "Severely under-length final chapter(s): " + ", ".join(str(number) for number in severe_low[:12]) + "."
            )
    if maximum > 0:
        severe_high = [
            int(getattr(chapter, "chapter_number", 0) or 0)
            for chapter in chapters
            if _word_count(chapter) > int(maximum * 1.25)
        ]
        if severe_high:
            blockers.append(
                "Severely over-length final chapter(s): " + ", ".join(str(number) for number in severe_high[:12]) + "."
            )

    debt = compile_ending_debt_audit(run, chapters).payload
    candidates = list(debt.get("central_ending_debt_candidates", []) or []) if isinstance(debt, dict) else []
    unclassified = _unclassified_central_debt(debt, qa_report)
    if unclassified:
        blockers.append(
            f"{len(unclassified)} of {len(candidates)} live story-debt candidate(s) overlapping the story-bible ending promise lack a candidate-specific final-QA classification as resolved or intentional aftermath/sequel residue."
        )

    return blockers


def guard_final_edit_regressions(
    session: Any,
    run: Any,
    chapters: list[Any],
    before: dict[int, tuple[str, int]],
    *,
    pipeline_module: Any,
) -> list[int]:
    """Rollback catastrophic length or semantic regressions introduced by the final line edit."""

    try:
        minimum = int(getattr(run, "min_words_per_chapter", 0) or 0)
    except (TypeError, ValueError):
        minimum = 0
    try:
        maximum = int(getattr(run, "max_words_per_chapter", 0) or 0)
    except (TypeError, ValueError):
        maximum = 0

    rolled_back: list[int] = []
    for chapter in chapters:
        number = int(getattr(chapter, "chapter_number", 0) or 0)
        if number not in before:
            continue
        old_content, old_words = before[number]
        new_content = str(getattr(chapter, "content", "") or "")
        new_words = len(new_content.split()) if new_content.strip() else 0
        if old_words <= 0 or old_content == new_content:
            continue

        reasons: list[str] = []
        if new_words <= 0:
            reasons.append("final edit produced empty prose")
        else:
            ratio = new_words / old_words
            if ratio < 0.72:
                reasons.append(f"final edit retained only {ratio:.0%} of the prior chapter length")
            elif ratio > 1.35:
                reasons.append(f"final edit expanded to {ratio:.0%} of the prior chapter length")
            if minimum > 0 and old_words >= minimum and new_words < int(minimum * 0.90):
                reasons.append("final edit pushed a previously compliant chapter materially below the configured minimum")
            if maximum > 0 and old_words <= maximum and new_words > int(maximum * 1.20):
                reasons.append("final edit pushed a previously compliant chapter materially above the configured maximum")
            reasons.extend(_new_final_edit_semantic_regressions(old_content, new_content))

        if not reasons:
            continue

        chapter.content = old_content
        chapter.word_count = old_words
        rolled_back.append(number)
        recorder = getattr(pipeline_module, "record_event", None)
        if callable(recorder):
            recorder(
                session,
                run,
                "final_chapter_edit_guard_rollback",
                {
                    "message": f"Rolled back final edit for chapter {number} because it violated line-edit integrity bounds.",
                    "chapter_number": number,
                    "before_word_count": old_words,
                    "rejected_word_count": new_words,
                    "reasons": list(dict.fromkeys(reasons)),
                },
            )

    if rolled_back:
        session.commit()
    return rolled_back


def _wrap_final_editing_pass(final_edit: Callable[..., None], *, pipeline_module: Any) -> Callable[..., None]:
    signature = inspect.signature(final_edit)

    @functools.wraps(final_edit)
    def wrapped(*args: Any, **kwargs: Any) -> None:
        bound = signature.bind_partial(*args, **kwargs)
        chapters = list(bound.arguments.get("chapters") or [])
        before = {
            int(getattr(chapter, "chapter_number", 0) or 0): (
                str(getattr(chapter, "content", "") or ""),
                len(str(getattr(chapter, "content", "") or "").split()) or _word_count(chapter),
            )
            for chapter in chapters
        }
        final_edit(*args, **kwargs)
        try:
            guard_final_edit_regressions(
                bound.arguments["session"],
                bound.arguments["run"],
                chapters,
                before,
                pipeline_module=pipeline_module,
            )
        except Exception:
            # The guard must never turn a successfully edited manuscript into a failed run.
            return

    setattr(wrapped, "_novel_final_edit_guard_wrapped", True)
    return wrapped


def _wrap_readiness_gate(readiness_gate: Callable[..., Any], *, pipeline_module: Any) -> Callable[..., Any]:
    signature = inspect.signature(readiness_gate)

    @functools.wraps(readiness_gate)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        bound = signature.bind_partial(*args, **kwargs)
        run = bound.arguments.get("run")
        if run is None or not pipeline_module._is_publication_run(run):
            return readiness_gate(*args, **kwargs)

        completion_recorder = getattr(pipeline_module, "_record_publication_readiness_completed", None)
        defer_completion = "record_completion" in signature.parameters and callable(completion_recorder)
        record_completion = defer_completion and bound.arguments.get("record_completion", True)
        if defer_completion:
            # Do not publish a preliminary label: the guard can overturn it.
            bound.arguments["record_completion"] = False
        gated = readiness_gate(*bound.args, **bound.kwargs)
        session = bound.arguments.get("session")
        blockers = compile_publication_blockers(run, gated)
        if not blockers:
            if record_completion and session is not None:
                completion_recorder(session, run, gated)
                session.commit()
            return gated

        threshold = int(getattr(pipeline_module, "PUBLICATION_READINESS_THRESHOLD", 7) or 7)
        scores = dict(getattr(gated, "publication_readiness_scores", None) or {})
        current_score = int(scores.get("publication_readiness", 10) or 0)
        scores["publication_readiness"] = min(current_score, max(0, threshold - 1))
        warnings = list(getattr(gated, "warnings", None) or [])
        warnings.extend(f"Publication blocker: {item}" for item in blockers)
        dedupe = getattr(pipeline_module, "_dedupe", None)
        if callable(dedupe):
            warnings = dedupe(warnings)

        summary = (
            "Final QA did not pass the publication-readiness guard: "
            + " ".join(blockers)
        )
        updated = gated.model_copy(
            update={
                "warnings": warnings,
                "publication_readiness_scores": scores,
                "publication_readiness_label": "needs editorial revision",
                "publication_readiness_summary": summary,
            }
        )

        if record_completion and session is not None:
            completion_recorder(session, run, updated)
        recorder = getattr(pipeline_module, "record_event", None)
        if callable(recorder) and session is not None:
            recorder(
                session,
                run,
                "publication_readiness_guard_applied",
                {
                    "message": summary,
                    "blocker_count": len(blockers),
                    "blockers": blockers,
                    "publication_readiness_score": scores["publication_readiness"],
                    "threshold": threshold,
                },
            )
        if session is not None and (callable(recorder) or record_completion):
            session.commit()
        return updated

    setattr(wrapped, "_novel_publication_readiness_guard_wrapped", True)
    return wrapped


def install_publication_guard_runtime() -> int:
    """Install deterministic final-edit and publication-readiness safeguards."""

    global _INSTALLED
    if _INSTALLED:
        return 0

    from . import pipeline

    patched = 0
    final_edit = getattr(pipeline, "_run_final_editing_pass", None)
    if final_edit is not None and not getattr(final_edit, "_novel_final_edit_guard_wrapped", False):
        setattr(
            pipeline,
            "_run_final_editing_pass",
            _wrap_final_editing_pass(final_edit, pipeline_module=pipeline),
        )
        patched += 1

    readiness_gate = getattr(pipeline, "_apply_publication_readiness_gate", None)
    if readiness_gate is not None and not getattr(readiness_gate, "_novel_publication_readiness_guard_wrapped", False):
        setattr(
            pipeline,
            "_apply_publication_readiness_gate",
            _wrap_readiness_gate(readiness_gate, pipeline_module=pipeline),
        )
        patched += 1

    _INSTALLED = True
    return patched
