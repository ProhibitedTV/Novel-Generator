from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any

from .continuity_evidence import read_source_evidence


_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_\-']{2,}", re.IGNORECASE | re.ASCII)
_STOP = {
    "about", "after", "again", "before", "being", "chapter", "could", "from", "have", "into",
    "more", "must", "only", "other", "should", "story", "than", "that", "their", "there", "these",
    "they", "this", "through", "what", "when", "where", "which", "while", "with", "would",
}


@dataclass(frozen=True, slots=True)
class ChapterRecall:
    payload: dict[str, Any]
    output_chars: int


def _as_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump()
        return dumped if isinstance(dumped, dict) else {}
    return {}


def _clip(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _flatten(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(f"{key} {_flatten(item)}" for key, item in value.items())
    if isinstance(value, (list, tuple, set)):
        return " ".join(_flatten(item) for item in value)
    return str(value or "")


def _terms(value: Any) -> set[str]:
    return {
        token
        for token in _TOKEN_RE.findall(_flatten(value).lower())
        if token not in _STOP
    }


def _story_turn(chapter: Any) -> dict[str, str]:
    continuity = _as_dict(getattr(chapter, "continuity_update", None))
    turn = _as_dict(continuity.get("story_turn"))
    return {
        key: _clip(turn.get(key, ""), 320)
        for key in ("irreversible_change", "protagonist_choice", "permanent_consequence", "state_after")
        if turn.get(key)
    }


def _candidate_text(chapter: Any) -> str:
    return " ".join(
        [
            str(getattr(chapter, "title", "") or ""),
            str(getattr(chapter, "outline_summary", "") or ""),
            str(getattr(chapter, "summary", "") or ""),
            _flatten(_story_turn(chapter)),
        ]
    )


def _evidence_window(paragraph: str, focus_terms: set[str], limit: int = 600) -> tuple[str, set[str]] | None:
    # Find the first window with the most distinct terms, not the most
    # repetitions of a name. Use original character offsets for exact slicing.
    hits = [
        (match.start(), match.end(), match.group().lower())
        for match in _TOKEN_RE.finditer(paragraph)
        if match.group().lower() in focus_terms and match.end() - match.start() <= limit
    ]
    prefix_matches = {token for _, end, token in hits if end <= limit}
    if prefix_matches == focus_terms:
        return paragraph[:limit], prefix_matches
    counts: dict[str, int] = {}
    left = best_start = best_end = 0
    best_terms: set[str] = set()
    for _, end, token in hits:
        counts[token] = counts.get(token, 0) + 1
        while end - hits[left][0] > limit:
            expired = hits[left][2]
            counts[expired] -= 1
            if not counts[expired]:
                del counts[expired]
            left += 1
        if len(counts) > len(best_terms):
            best_start, best_end, best_terms = hits[left][0], end, set(counts)
    if len(best_terms) < 2:
        return None
    # Leave some preceding prose where the match span has room for it.
    start = max(0, best_end - limit, min(best_start - 96, len(paragraph) - limit))
    return paragraph[start:start + limit], best_terms


def _source_matches(chapter: Any, focus_terms: set[str]) -> list[dict[str, Any]]:
    """Retrieve exact, bounded excerpts from saved prose, never from the outline."""
    if not focus_terms:
        return []
    ranked = []
    for number, paragraph in enumerate(
        (p for p in re.split(r"\n\s*\n", str(getattr(chapter, "content", "") or "")) if p.strip()), 1
    ):
        overlap = _terms(paragraph) & focus_terms
        # A single common name is insufficient to select an evidentiary excerpt.
        if len(overlap) < 2:
            continue
        excerpt = _evidence_window(paragraph.strip(), overlap)
        if excerpt:
            text, matched_terms = excerpt
            score = len(matched_terms) * 10 + sum(2 for token in matched_terms if len(token) >= 7)
            ranked.append((score, number, text, len(paragraph.strip()) > len(text)))
    ranked.sort(key=lambda row: (-row[0], row[1]))
    return [
        {"paragraph_number": number, "excerpt": text, "truncated": truncated}
        for _, number, text, truncated in ranked[:2]
    ]


def _row(chapter: Any, *, selection: str, overlap: set[str]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "chapter_number": int(getattr(chapter, "chapter_number", 0) or 0),
        "title": _clip(getattr(chapter, "title", ""), 160),
        "summary": _clip(getattr(chapter, "summary", ""), 760),
        "selection": selection,
    }
    outline_summary = _clip(getattr(chapter, "outline_summary", ""), 460)
    if outline_summary:
        payload["outline_summary"] = outline_summary
    turn = _story_turn(chapter)
    if turn:
        payload["story_turn"] = turn
    if overlap:
        payload["matched_terms"] = sorted(overlap)[:10]
    return payload


def _json_chars(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def compile_chapter_recall(
    run: Any,
    chapter_number: int,
    *,
    focus: Any,
    max_chars: int = 9_000,
    recent_chapters: int = 2,
    relevant_chapters: int = 4,
) -> ChapterRecall:
    """Retrieve bounded older chapter memory using deterministic lexical relevance plus recency."""

    if run is None or chapter_number <= 1:
        return ChapterRecall(payload={}, output_chars=2)

    budget = max(3_000, int(max_chars))
    recent_count = min(4, max(0, int(recent_chapters)))
    relevant_count = min(8, max(0, int(relevant_chapters)))
    prior = [
        chapter
        for chapter in list(getattr(run, "chapters", None) or [])
        if int(getattr(chapter, "chapter_number", 0) or 0) < chapter_number
        and (
            getattr(chapter, "summary", None)
            or getattr(chapter, "continuity_update", None)
            # Recovered or imported chapters can have finished prose but no
            # derived notes. Use that evidence only when completion is known.
            or (
                getattr(chapter, "status", None) == "completed"
                and str(getattr(chapter, "content", "") or "").strip()
            )
        )
    ]
    prior.sort(key=lambda chapter: int(getattr(chapter, "chapter_number", 0) or 0))
    if not prior:
        return ChapterRecall(payload={}, output_chars=2)

    focus_terms = _terms(focus)
    # A distinctive multi-word subject ties a fact to the new scene. A
    # coincidentally shared first name is not enough to inject distant notes.
    anchors_by_number = {}
    for chapter in prior:
        evidence = read_source_evidence(
            _as_dict(getattr(chapter, "continuity_update", None)),
            str(getattr(chapter, "content", "") or ""),
        )
        matches = [(fact, _terms(fact.subject)) for fact in evidence]
        anchors_by_number[chapter.chapter_number] = [
            (fact, terms) for fact, terms in matches if len(terms) >= 2 and terms <= focus_terms
        ][:3]
    recent = prior[-recent_count:] if recent_count else []
    recent_numbers = {int(getattr(chapter, "chapter_number", 0) or 0) for chapter in recent}

    ranked: list[tuple[int, int, Any, set[str]]] = []
    for chapter in prior:
        number = int(getattr(chapter, "chapter_number", 0) or 0)
        if number in recent_numbers:
            continue
        candidate_terms = _terms(_candidate_text(chapter))
        # The actual manuscript may contain important object or relationship
        # facts absent from its summary and plan.
        source_terms = _terms(getattr(chapter, "content", "") or "")
        source_overlap = source_terms & focus_terms
        anchors = anchors_by_number[number]
        anchored_terms = set().union(*(terms for _, terms in anchors))
        overlap = (candidate_terms & focus_terms) | (source_overlap if len(source_overlap) >= 2 else set()) | anchored_terms
        if not overlap:
            continue
        # Prefer strong semantic overlap, then more recent old chapters when scores tie.
        score = len(overlap) * 10 + sum(2 for token in overlap if len(token) >= 7)
        score += 5 * len(source_overlap) if len(source_overlap) >= 2 else 0
        if anchors:
            score += 50
        ranked.append((score, number, chapter, overlap))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    relevant = ranked[:relevant_count]

    selected: list[dict[str, Any]] = []
    for chapter in recent:
        overlap = _terms(_candidate_text(chapter)) & focus_terms
        selected.append(_row(chapter, selection="recent", overlap=overlap))
    for _, _, chapter, overlap in relevant:
        selected.append(_row(chapter, selection="relevant_callback", overlap=overlap))
    selected.sort(key=lambda item: item["chapter_number"])

    payload: dict[str, Any] = {
        "_chapter_recall": {
            "chapter_number": chapter_number,
            "recent_requested": recent_count,
            "relevant_requested": relevant_count,
            "note": "Bounded read-only recall of completed chapters. Omitted chapters remain canon.",
        },
        "rules": [
            "Use an older recalled chapter only when it genuinely informs the current scene; do not recap it for the reader.",
            "Preserve recalled irreversible consequences and knowledge state instead of replaying or rediscovering them.",
            "A callback should create new meaning, leverage, emotion, or consequence rather than repeat the original beat.",
            "Actual source excerpts are read-only evidence; prefer them over conflicting summaries or plans. An excerpt may be incomplete, so do not infer facts absent from it.",
        ],
        "chapters": [],
    }
    for row in selected:
        candidate = {**payload, "chapters": [*payload["chapters"], row]}
        if _json_chars(candidate) > budget:
            continue
        payload["chapters"].append(row)

    # Add primary-source evidence after selecting the base rows, so excerpts
    # cannot crowd out an already selected chapter. Retain the same total budget.
    chapter_by_number = {int(getattr(chapter, "chapter_number", 0) or 0): chapter for chapter in prior}
    payload["_chapter_recall"]["included"] = len(payload["chapters"])
    payload["_chapter_recall"]["relevant_callback_count"] = sum(
        1 for row in payload["chapters"] if row.get("selection") == "relevant_callback"
    )
    if any(anchors_by_number[row["chapter_number"]] for row in payload["chapters"]):
        rule = (
            "Source-backed continuity notes are tentative interpretations. Read their verbatim excerpts. "
            "Reconcile an apparent reversal before repeating an irreversible event; account for flashbacks, copies, "
            "or explicit changes in the prose rather than silently overriding earlier events."
        )
        if _json_chars(payload) + _json_chars(rule) + 1 <= budget:
            payload["rules"].append(rule)
        for row in payload["chapters"]:
            for fact, _ in anchors_by_number[row["chapter_number"]]:
                row.setdefault("source_backed_notes", []).append(fact.model_dump())
                if _json_chars(payload) > budget:
                    row["source_backed_notes"].pop()
                    if not row["source_backed_notes"]:
                        del row["source_backed_notes"]
                    break
    for row in payload["chapters"]:
        excerpts = _source_matches(chapter_by_number[row["chapter_number"]], focus_terms)
        for excerpt in excerpts:
            row.setdefault("actual_source_excerpts", []).append(excerpt)
            if _json_chars(payload) > budget:
                row["actual_source_excerpts"].pop()
                if not row["actual_source_excerpts"]:
                    del row["actual_source_excerpts"]
                break
    return ChapterRecall(payload=payload, output_chars=_json_chars(payload))
