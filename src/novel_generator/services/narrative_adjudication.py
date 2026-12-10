"""Narrow, opt-in local adjudication before a proposed event becomes story canon."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ..models import ChapterStatus
from ..repositories import record_event
from .continuity_evidence import source_digest
from .narrative_checkpoints import save_adjudicated_checkpoint
from .narrative_state import NarrativeEvent, bind_chapter_events
from .ollama import OllamaClient
from .provider_controls import make_ollama_controls_marker, make_output_budget_marker
from .structured_schema_runtime import make_schema_marker

_MAX_EVENTS = 4
_MAX_SOURCE_CHARS = 24_000


class NarrativeReviewError(ValueError):
    """A review cannot be used to authorize narrative state."""


class _Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Extracted(_Schema):
    events: Annotated[list[NarrativeEvent], Field(max_length=_MAX_EVENTS)]


class _Decision(_Schema):
    index: Annotated[int, Field(strict=True, ge=1, le=_MAX_EVENTS)]
    decision: Literal["entailed", "unsupported", "unclear"]


class _Judgment(_Schema):
    decisions: Annotated[list[_Decision], Field(max_length=_MAX_EVENTS)]


@dataclass(frozen=True)
class Adjudication:
    source_sha256: str
    extractor_sha256: str
    reviewer_sha256: str
    proposed_count: int
    grounded_count: int
    accepted: tuple[NarrativeEvent, ...]


def _messages(label, contract, instructions, payload, budget):
    return [
        make_ollama_controls_marker(think=False, temperature=0),
        make_output_budget_marker(budget),
        {"role": "system", "content": instructions},
        make_schema_marker(label, schema=contract.model_json_schema()),
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def local_adjudication_client(*, context_tokens: int = 16_384) -> OllamaClient:
    """No environment proxy, redirects or externally configured inference endpoint."""
    base_url = "http://127.0.0.1:11434"
    return OllamaClient(base_url, timeout_seconds=120, max_retries=0, num_ctx=context_tokens,
                        client_factory=lambda: httpx.Client(base_url=base_url, trust_env=False,
                                                             follow_redirects=False, timeout=120))


def _identity(client: OllamaClient, name: str) -> dict:
    # Do not resolve an Ollama cloud tag even when the client itself is local.
    if not re.fullmatch(r"[a-zA-Z0-9_.:/-]+", name) or "cloud" in name.casefold():
        raise NarrativeReviewError("Use an installed local model, not a cloud model tag.")
    identity = client.model_identity(name)
    if not client.has_local_model_weights(name):
        raise NarrativeReviewError("The model must report local weights, not a remote Ollama alias.")
    if identity.get("verified") is not True or not re.fullmatch(r"[a-f0-9]{64}", identity.get("digest") or ""):
        raise NarrativeReviewError("An installed model could not be verified by digest.")
    return identity


def adjudicate_narrative_events(
    client: OllamaClient,
    source: str,
    *,
    extractor_model: str,
    reviewer_model: str,
) -> Adjudication:
    """Review one complete chapter locally; never promote on partial or ambiguous output."""
    if client.base_url != "http://127.0.0.1:11434":
        raise NarrativeReviewError("Narrative adjudication is restricted to the local Ollama endpoint.")
    if not source.strip() or len(source) > _MAX_SOURCE_CHARS:
        raise NarrativeReviewError("Supply a complete nonempty chapter within the review budget; no source is truncated.")
    extractor = _identity(client, extractor_model)
    reviewer = _identity(client, reviewer_model)
    if extractor["digest"] == reviewer["digest"]:
        raise NarrativeReviewError("The verifier must be a different installed model, not an alias of the extractor.")
    extracted = _Extracted.model_validate_json(client.chat(extractor_model, _messages(
        "narrative_event_extraction", _Extracted,
        "Extract up to four explicit forward-story events from this fiction chapter. This is a proposal, "
        "not a verdict. Use a stable descriptive ID for each established entity and keep copies distinct "
        "from originals. Record explicit learning or use, not presumed knowledge. Keep a character's "
        "belief separate from objective facts. Do not extract lies as facts, or extract flashbacks, "
        "hypotheticals, plans, or uncertain identities. Each excerpt must quote one unique literal span "
        "that entails the event. Return JSON only; no event is preferable to guessing.",
        {"actual_prose": source}, 1024,
    )))
    grounded = []
    for event in extracted.events:
        try:
            # Reuse the exact anchor/uniqueness contract used when saving a checkpoint.
            bind_chapter_events(1, source, [event])
        except ValueError:
            continue
        if event not in grounded:
            grounded.append(event)
    accepted: tuple[NarrativeEvent, ...] = ()
    if grounded:
        decided = _Judgment.model_validate_json(client.chat(reviewer_model, _messages(
            "narrative_event_adjudication", _Judgment,
            "You are an independent fiction editor, not the extractor. Decide whether each proposed "
            "event is entailed by the quoted words in context, unsupported, or unclear. Check every "
            "proposal exactly once by index. Do not add, rewrite or infer events. Distinguish narration "
            "from lies, guesses and plans; check who learned the information, which physical object "
            "appeared, and whether the excerpt describes the forward timeline. A quote's presence "
            "alone is not proof. Reject ambiguous speaker, identity or chronology. Return only JSON.",
            {"actual_prose": source, "proposals": [
                {"index": n, **event.model_dump()} for n, event in enumerate(grounded, 1)
            ]}, 384,
        )))
        decisions = {item.index: item.decision for item in decided.decisions}
        if len(decisions) != len(decided.decisions) or set(decisions) != set(range(1, len(grounded) + 1)):
            raise NarrativeReviewError("The verifier must decide every grounded proposal exactly once.")
        accepted = tuple(event for n, event in enumerate(grounded, 1) if decisions[n] == "entailed")
    if (_identity(client, extractor_model) != extractor or _identity(client, reviewer_model) != reviewer):
        raise NarrativeReviewError("An installed model changed during adjudication; the verdict was discarded.")
    # Do not let contradictory same-anchor labels become a durable interpretation.
    bind_chapter_events(1, source, accepted)
    return Adjudication(source_digest(source), extractor["digest"], reviewer["digest"],
                        len(extracted.events), len(grounded), accepted)


def adjudicate_completed_chapter(session, run, chapter_number, client, *, extractor_model, reviewer_model) -> Adjudication:
    """Stage a local evidence checkpoint; caller owns the transaction and worker lease."""
    chapter = next((row for row in run.chapters if row.chapter_number == chapter_number), None)
    if chapter is None or chapter.status != ChapterStatus.COMPLETED:
        raise NarrativeReviewError("Adjudication requires a completed chapter.")
    result = adjudicate_narrative_events(
        client, chapter.content or "", extractor_model=extractor_model, reviewer_model=reviewer_model,
    )
    # Inference would otherwise leave a previously loaded ORM source in memory.
    session.refresh(chapter, attribute_names=["content", "status"])
    if chapter.status != ChapterStatus.COMPLETED or source_digest(chapter.content or "") != result.source_sha256:
        raise NarrativeReviewError("Chapter changed during review; do not reuse the verdict.")
    if result.accepted and save_adjudicated_checkpoint(
        session, run, chapter_number=chapter_number, expected_source_sha256=result.source_sha256,
        accepted_events=result.accepted,
    ):
        record_event(session, run, "narrative_checkpoint_adjudicated", {
            "chapter": chapter_number, "source_sha256": result.source_sha256,
            "extractor_sha256": result.extractor_sha256, "reviewer_sha256": result.reviewer_sha256,
            "proposed_count": result.proposed_count, "grounded_count": result.grounded_count,
            "accepted_count": len(result.accepted),
        })
    return result
