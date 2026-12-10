from __future__ import annotations

import functools
import inspect
import math
import os
from typing import Any, Callable

from .context_runtime import _configured_context_tokens, _provider_client
from .ollama_adaptive import estimated_input as estimate_ollama_input
from .provider_controls import make_output_budget_marker, extract_ollama_controls_marker, is_private_control_message


_INSTALLED = False
_PROSE_STAGES = frozenset(
    {
        "chapter_draft",
        "chapter_revision",
        "chapter_expansion",
        "developmental_revision",
        "chapter_humanization",
        "chapter_compression",
        "chapter_edit",
        "autonomous_revision",
    }
)
_LARGE_STRUCTURED_STAGES = frozenset(
    {
        "outline",
        "outline_chunk",
        "manuscript_qa",
        "publication_readiness",
        "developmental_rewrite",
        "autonomous_review",
        "continuity_update",
    }
)
_MEDIUM_OUTPUT_STAGES = frozenset({"story_bible"})
_SMALL_STRUCTURED_STAGES = frozenset(
    {
        "chapter_plan",
        "chapter_critique",
    }
)
# Least essential derived/read-only blocks are removed first. Durable prompt inputs such as chapter
# prose, outline, story bible, and continuity state are never truncated here. End-of-book story debt
# is intentionally absent from this list so final QA keeps its closure evidence under pressure.
_OPTIONAL_BLOCK_PREFIXES = (
    "Whole-book quality trend audit (deterministic signals; inspect sustained drift rather than treating every flag as a mandatory rewrite):\n",
    "Long-range chapter recall (completed-book memory; use only relevant callbacks and do not recap it):\n",
    "Story arc audit (read-only long-form state; use selectively and do not quote it in prose):\n",
    "Whole-book unresolved arc audit (read-only long-form state; use selectively and do not quote it in prose):\n",
    "Narrative horizon (causal contract; use it to preserve long-range structure and do not quote it in prose):\n",
)


def _env_enabled(name: str, default: str = "1") -> bool:
    value = os.getenv(name, default).strip().lower()
    return value not in {"0", "false", "no", "off"}


def _headroom_enabled() -> bool:
    return _env_enabled("NOVEL_CONTEXT_HEADROOM_ENABLED")


def _stage_budgets_enabled() -> bool:
    return _env_enabled("NOVEL_STAGE_OUTPUT_BUDGETS_ENABLED")


def _reserve_tokens() -> int:
    raw = os.getenv("NOVEL_CONTEXT_HEADROOM_RESERVE_TOKENS", "8192").strip()
    try:
        parsed = int(raw)
    except ValueError:
        parsed = 8192
    return min(16_384, max(2_048, parsed))


def _stage_reserve_tokens(stage: str, default_reserve: int) -> int:
    """Right-size output headroom without starving legitimate large structured responses."""

    base = max(2_048, int(default_reserve))
    normalized = str(stage or "").strip().lower()
    if normalized in _PROSE_STAGES:
        return base
    if normalized in _LARGE_STRUCTURED_STAGES:
        return min(base, 6_144)
    if normalized in _MEDIUM_OUTPUT_STAGES:
        return min(base, 4_096)
    if normalized in _SMALL_STRUCTURED_STAGES:
        return min(base, 3_072)
    if normalized == "chapter_summary":
        return min(base, 2_048)
    return min(base, 4_096)


def _configured_output_tokens(client: Any, provider_name: str | None) -> int | None:
    target = _provider_client(client, provider_name)
    for attribute in ("num_predict", "max_tokens"):
        raw = getattr(target, attribute, None)
        if raw:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
    return None


def _estimated_tokens(messages: Any) -> int:
    chars = sum(
        len(str(item.get("content", "")))
        for item in list(messages or [])
        if isinstance(item, dict)
    )
    return math.ceil(chars / 4) if chars else 0


def _remove_block(content: str, prefix: str) -> tuple[str, bool]:
    start = content.find(prefix)
    if start < 0:
        return content, False
    end = content.find("\n\n", start + len(prefix))
    if end < 0:
        return content, False
    return content[:start] + content[end + 2 :], True


def shed_optional_context(
    messages: list[dict[str, str]],
    *,
    configured_context_tokens: int,
    requested_reserve_tokens: int,
    estimate_input: Callable[[list[dict[str, str]]], int] = _estimated_tokens,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Remove optional derived context until a bounded output reserve is available."""

    context_tokens = max(1, int(configured_context_tokens))
    requested = max(2_048, int(requested_reserve_tokens))
    reserve = min(max(2_048, context_tokens // 3), requested)
    reserve = min(reserve, max(1, context_tokens - 1))
    input_budget = max(1, context_tokens - reserve)
    before_tokens = estimate_input(messages)
    rewritten = [dict(message) for message in messages]
    removed: list[str] = []

    if before_tokens > input_budget:
        for prefix in _OPTIONAL_BLOCK_PREFIXES:
            changed = False
            for item in rewritten:
                if item.get("role") != "user":
                    continue
                content, removed_here = _remove_block(str(item.get("content", "")), prefix)
                if removed_here:
                    item["content"] = content
                    changed = True
                    break
            if changed:
                removed.append(prefix.split(" (", 1)[0].strip())
            if estimate_input(rewritten) <= input_budget:
                break

    after_tokens = estimate_input(rewritten)
    telemetry = {
        "context_headroom_requested_reserve_tokens": requested,
        "context_headroom_reserve_tokens": reserve,
        "context_headroom_input_budget_tokens": input_budget,
        "estimated_input_tokens_before_headroom": before_tokens,
        "estimated_input_tokens_after_headroom": after_tokens,
        "context_headroom_satisfied": after_tokens <= input_budget,
        "optional_context_blocks_removed": removed,
    }
    return rewritten, telemetry


def _wrap_supervised_provider_chat(
    supervised: Callable[..., str],
    *,
    reserve_tokens: int,
    headroom_enabled: bool = True,
    stage_budgets_enabled: bool = True,
) -> Callable[..., str]:
    signature = inspect.signature(supervised)

    @functools.wraps(supervised)
    def wrapped(*args: Any, **kwargs: Any) -> str:
        try:
            bound = signature.bind_partial(*args, **kwargs)
            client = bound.arguments.get("client")
            provider_name = bound.arguments.get("provider_name")
            stage = str(bound.arguments.get("stage") or "")

            configured_output = _configured_output_tokens(client, provider_name)
            base_reserve = min(reserve_tokens, configured_output) if configured_output else reserve_tokens
            requested_reserve = (
                _stage_reserve_tokens(stage, base_reserve)
                if stage_budgets_enabled
                else base_reserve
            )
            messages = list(bound.arguments.get("messages") or [])
            _, controls = extract_ollama_controls_marker(messages)
            if stage == "autonomous_review" and controls.get("think") is True:
                # Reasoning and final JSON share Ollama's response allowance.
                requested_reserve = base_reserve
            context_tokens = _configured_context_tokens(client, provider_name)

            if headroom_enabled and context_tokens:
                provider = _provider_client(client, provider_name)
                adaptive = provider_name == "ollama" and getattr(provider, "adaptive_runtime", False)
                def adaptive_input(items):
                    # The Ollama client removes internal controls before sizing
                    # the request. Match its UTF-8/template estimate here too.
                    return estimate_ollama_input([item for item in items if not is_private_control_message(item)])

                rewritten, headroom = shed_optional_context(
                    messages,
                    configured_context_tokens=context_tokens,
                    requested_reserve_tokens=requested_reserve,
                    estimate_input=adaptive_input if adaptive else _estimated_tokens,
                )
                effective_output_budget = int(headroom["context_headroom_reserve_tokens"])
            else:
                rewritten = [dict(message) for message in messages]
                effective_output_budget = requested_reserve
                headroom = {
                    "context_headroom_requested_reserve_tokens": requested_reserve,
                    "context_headroom_satisfied": None,
                    "optional_context_blocks_removed": [],
                }

            if stage_budgets_enabled:
                # Provider clients strip this private control message before sending chat messages.
                rewritten.append(make_output_budget_marker(effective_output_budget))

            existing_metadata = dict(bound.arguments.get("metadata") or {})
            metadata = {
                **existing_metadata,
                **headroom,
                "context_headroom_stage": stage,
                "context_headroom_enabled": headroom_enabled,
                "stage_output_budgets_enabled": stage_budgets_enabled,
            }
            if stage_budgets_enabled:
                metadata["provider_output_budget_tokens"] = effective_output_budget
            bound.arguments["messages"] = rewritten
            bound.arguments["metadata"] = metadata
        except Exception:
            # Headroom/output-budget shaping is an optimization. Existing provider error handling
            # remains authoritative if the immutable/core prompt itself is too large.
            return supervised(*args, **kwargs)

        return supervised(*bound.args, **bound.kwargs)

    setattr(wrapped, "_novel_context_headroom_wrapped", True)
    return wrapped


def install_context_headroom_runtime() -> int:
    """Install independent prompt-headroom and stage-output-budget controls."""

    global _INSTALLED
    if _INSTALLED:
        return 0

    headroom_enabled = _headroom_enabled()
    stage_budgets_enabled = _stage_budgets_enabled()
    if not headroom_enabled and not stage_budgets_enabled:
        _INSTALLED = True
        return 0

    from . import pipeline

    supervised = getattr(pipeline, "_supervised_provider_chat", None)
    if supervised is None or getattr(supervised, "_novel_context_headroom_wrapped", False):
        _INSTALLED = True
        return 0

    setattr(
        pipeline,
        "_supervised_provider_chat",
        _wrap_supervised_provider_chat(
            supervised,
            reserve_tokens=_reserve_tokens(),
            headroom_enabled=headroom_enabled,
            stage_budgets_enabled=stage_budgets_enabled,
        ),
    )
    _INSTALLED = True
    return 1
