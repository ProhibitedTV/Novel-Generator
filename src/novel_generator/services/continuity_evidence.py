"""Bind proposed continuity facts to the exact prose revision that supplied them."""

from hashlib import sha256
from typing import Any

from pydantic import ValidationError

from ..schemas import ChapterContinuityUpdate, ContinuityEvidence

MAX_EVIDENCE_PER_CHAPTER = 8


def source_digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def evidence_candidates(value: Any) -> list[ContinuityEvidence]:
    # Evidence is optional. A malformed extra field must not destroy an otherwise
    # valid continuity checkpoint or burn provider retries.
    if not isinstance(value, list):
        return []
    found = []
    for item in value[:MAX_EVIDENCE_PER_CHAPTER]:
        try:
            found.append(ContinuityEvidence.model_validate(item))
        except ValidationError:
            continue
    return found


def bind_source_evidence(payload: Any, source_text: str | None) -> Any:
    """Discard ungrounded proposals and ignore any model-supplied provenance."""
    if not isinstance(payload, dict):
        return payload
    if "source_evidence" not in payload and "source_evidence_sha256" not in payload:
        return payload
    clean = {key: val for key, val in payload.items()
             if key not in {"source_evidence", "source_evidence_sha256"}}
    if not source_text:
        return clean
    accepted = []
    seen = set()
    for row in evidence_candidates(payload.get("source_evidence")):
        key = (row.kind, row.subject.casefold(), row.claim.casefold(), row.excerpt)
        if key not in seen and row.excerpt in source_text:
            accepted.append(row.model_dump())
            seen.add(key)
    if accepted:
        clean["source_evidence"] = accepted
        clean["source_evidence_sha256"] = source_digest(source_text)
    return clean


def read_source_evidence(update: dict[str, Any] | ChapterContinuityUpdate, text: str) -> list[ContinuityEvidence]:
    """Do not reuse notes when even surrounding prose has changed."""
    raw = update if isinstance(update, dict) else update.model_dump()
    if not raw.get("source_evidence") or not text or raw.get("source_evidence_sha256") != source_digest(text):
        return []
    return [row for row in evidence_candidates(raw["source_evidence"]) if row.excerpt in text]
