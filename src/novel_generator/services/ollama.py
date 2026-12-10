from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from typing import Any

import httpx

from ..schemas import ProviderCapabilities
from .author_model_profile import GEMMA26_SAMPLING, PROFILE_VERSION, is_gemma26
from .ollama_adaptive import POLICY_VERSION, RuntimeState, advertised_context, estimated_input, memory_failure
from .provider_controls import extract_output_budget_marker, extract_ollama_controls_marker
from .provider_errors import ProviderError, ProviderTransportError
from .structured_schema_runtime import extract_schema_marker


class OllamaError(ProviderError):
    pass


class OllamaTransportError(ProviderTransportError, OllamaError):
    pass


def parse_ollama_chat_payload(payload: str | bytes | dict) -> str:
    if isinstance(payload, dict):
        message = payload.get("message") or {}
        content = message.get("content") or payload.get("response")
        if not content:
            raise OllamaError("Ollama response did not include message content.")
        return str(content).strip()

    raw = payload.decode("utf-8") if isinstance(payload, bytes) else payload
    raw = raw.strip()
    if not raw:
        raise OllamaError("Ollama response was empty.")

    if "\n" not in raw:
        return parse_ollama_chat_payload(json.loads(raw))

    chunks = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        data = json.loads(line)
        message = data.get("message") or {}
        if message.get("content"):
            chunks.append(message["content"])
        elif data.get("response"):
            chunks.append(data["response"])
    if not chunks:
        raise OllamaError("Ollama stream did not contain any content chunks.")
    return "".join(chunks).strip()


def extract_ollama_chat_metrics(payload: str | bytes | dict) -> dict[str, Any]:
    """Extract safe performance/usage telemetry from an Ollama chat response.

    Ollama reports token counts and durations on the final response object. Durations are nanoseconds;
    expose milliseconds and derived token rates so model/hardware tuning does not require preserving
    prompt or completion text in telemetry.
    """

    data: dict[str, Any] | None = payload if isinstance(payload, dict) else None
    if data is None:
        raw = payload.decode("utf-8") if isinstance(payload, bytes) else str(payload or "")
        raw = raw.strip()
        if not raw:
            return {}
        try:
            if "\n" not in raw:
                parsed = json.loads(raw)
                data = parsed if isinstance(parsed, dict) else None
            else:
                for line in raw.splitlines():
                    if not line.strip():
                        continue
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        data = parsed
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
    if not isinstance(data, dict):
        return {}

    metrics: dict[str, Any] = {}
    for key in ("prompt_eval_count", "eval_count"):
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            metrics[key] = value

    duration_fields = {
        "total_duration": "total_duration_ms",
        "load_duration": "load_duration_ms",
        "prompt_eval_duration": "prompt_eval_duration_ms",
        "eval_duration": "eval_duration_ms",
    }
    for source, target in duration_fields.items():
        value = data.get(source)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            metrics[target] = round(float(value) / 1_000_000, 2)

    prompt_count = metrics.get("prompt_eval_count")
    prompt_duration = data.get("prompt_eval_duration")
    if isinstance(prompt_count, int) and isinstance(prompt_duration, (int, float)) and prompt_duration > 0:
        metrics["prompt_tokens_per_second"] = round(prompt_count / (float(prompt_duration) / 1_000_000_000), 2)

    eval_count = metrics.get("eval_count")
    eval_duration = data.get("eval_duration")
    if isinstance(eval_count, int) and isinstance(eval_duration, (int, float)) and eval_duration > 0:
        metrics["completion_tokens_per_second"] = round(eval_count / (float(eval_duration) / 1_000_000_000), 2)

    done_reason = data.get("done_reason")
    if done_reason:
        metrics["done_reason"] = str(done_reason)
    if isinstance(data.get("done"), bool):
        metrics["done"] = data["done"]
    return metrics


def _requests_json_only(messages: list[dict[str, Any]]) -> bool:
    for message in messages:
        if str(message.get("role", "")).lower() != "system":
            continue
        content = str(message.get("content", "")).lower()
        if "json only" in content or "valid json" in content:
            return True
    return False


class OllamaClient:
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float,
        max_retries: int,
        chat_timeout_seconds: float | None = None,
        retry_backoff_seconds: float = 0.0,
        num_ctx: int | None = None,
        num_predict: int | None = None,
        structured_temperature: float = 0.2,
        client_factory: Callable[[], httpx.Client] | None = None,
        think: bool | None = None,
        adaptive_runtime: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.chat_timeout_seconds = chat_timeout_seconds or timeout_seconds
        self.retry_backoff_seconds = retry_backoff_seconds
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        self.structured_temperature = structured_temperature
        self.last_chat_metrics: dict[str, Any] = {}
        self._client_factory = client_factory
        self.think = think
        self.adaptive_runtime = adaptive_runtime
        self._runtime_states: dict[str, RuntimeState] = {}

    def _optional_metadata(self, method, path, **kwargs):
        # Metadata is optional, especially with older servers/proxies. Do not
        # multiply long inference timeouts or retry an unsupported endpoint.
        try:
            with self._make_client() as client:
                response = client.request(method, path, timeout=min(3.0, self.timeout_seconds), **kwargs)
                response.raise_for_status()
                result = response.json()
                return result if isinstance(result, dict) else {}
        except (httpx.HTTPError, ValueError):
            return {}

    def _observe_resident(self, model_name, state):
        canonical = model_name if ":" in model_name.rsplit("/", 1)[-1] else model_name + ":latest"
        data = self._optional_metadata("GET", "/api/ps")
        models = data.get("models")
        if not isinstance(models, list):
            return
        row = next((m for m in models if isinstance(m, dict)
                    and (m.get("name") in {model_name, canonical} or m.get("model") in {model_name, canonical})), None)
        if row is not None:
            state.observe_resident(row)

    def _runtime_state(self, model_name):
        state = self._runtime_states.get(model_name)
        if state is None:
            details = self._optional_metadata("POST", "/api/show", json={"model": model_name})
            state = RuntimeState(advertised_limit=advertised_context(details))
            self._runtime_states[model_name] = state
        return state

    def _default_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(self.timeout_seconds)

    def _chat_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=self.timeout_seconds,
            read=self.chat_timeout_seconds,
            write=self.timeout_seconds,
            pool=self.timeout_seconds,
        )

    def _sleep_before_retry(self, attempt: int) -> None:
        if self.retry_backoff_seconds > 0:
            time.sleep(self.retry_backoff_seconds * (attempt + 1))

    def _make_client(self, *, for_chat: bool = False) -> httpx.Client:
        if self._client_factory is not None:
            return self._client_factory()
        timeout = self._chat_timeout() if for_chat else self._default_timeout()
        return httpx.Client(base_url=self.base_url, timeout=timeout)

    def _request(self, method: str, path: str, **kwargs) -> dict:
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with self._make_client() as client:
                    response = client.request(method, path, **kwargs)
                    response.raise_for_status()
                    return response.json()
            except (httpx.TimeoutException, httpx.RequestError, httpx.HTTPStatusError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
                self._sleep_before_retry(attempt)
        raise OllamaTransportError(str(last_error) if last_error else "Unknown Ollama transport error.")

    def list_models(self) -> list[str]:
        data = self._request("GET", "/api/tags")
        models = data.get("models", [])
        return [item.get("name", "").strip() for item in models if item.get("name")]

    def has_local_model_weights(self, model_name: str) -> bool:
        """Conservatively recognize installed GGUF weights for a private local-only task."""
        data = self._request("POST", "/api/show", json={"model": model_name})
        details = data.get("details")
        return (not data.get("remote_model") and not data.get("remote_host")
                and isinstance(details, dict) and details.get("format") == "gguf"
                and isinstance(data.get("model_info"), dict) and bool(data["model_info"]))

    def model_identity(self, model_name: str) -> dict:
        """Resolve mutable tags afresh before reusing an editorial verdict."""
        canonical = model_name if ":" in model_name.rsplit("/", 1)[-1] else model_name + ":latest"
        data = self._request("GET", "/api/tags")
        model = next((item for item in data.get("models", []) if item.get("name") in {model_name, canonical}), None)
        if model is None:
            raise OllamaError(f"Model '{model_name}' is not installed.")
        digest = str(model.get("digest") or "").removeprefix("sha256:").lower()
        version = self._request("GET", "/api/version").get("version")
        verified = bool(re.fullmatch(r"[a-f0-9]{64}", digest) and isinstance(version, str) and version.strip())
        return {"provider": "ollama", "model": model.get("name"), "digest": digest if verified else None,
                "runtime_version": version, "verified": verified,
                "defaults": {"context_tokens": self.num_ctx, "output_tokens": self.num_predict,
                             "structured_temperature": self.structured_temperature, "think": self.think,
                             **({"author_profile": PROFILE_VERSION} if is_gemma26(model_name) else {}),
                             **({"adaptive_runtime": POLICY_VERSION} if self.adaptive_runtime else {})}}

    def health(self, default_model: str) -> ProviderCapabilities:
        try:
            models = self.list_models()
            return ProviderCapabilities(
                provider_name="ollama",
                reachable=True,
                base_url=self.base_url,
                default_model=default_model,
                available_models=models,
            )
        except OllamaTransportError as exc:
            return ProviderCapabilities(
                provider_name="ollama",
                reachable=False,
                base_url=self.base_url,
                default_model=default_model,
                available_models=[],
                error=str(exc),
            )

    def ensure_model(self, model_name: str) -> None:
        available = self.list_models()
        if model_name not in available:
            raise OllamaError(f"Model '{model_name}' is not available in Ollama.")

    def chat(self, model_name: str, messages: list[dict[str, str]], stream: bool = False) -> str:
        controls_clean_messages, controls = extract_ollama_controls_marker(messages)
        budget_clean_messages, output_budget = extract_output_budget_marker(controls_clean_messages)
        clean_messages, response_schema, _ = extract_schema_marker(budget_clean_messages)
        structured = response_schema is not None or _requests_json_only(clean_messages)
        payload: dict = {
            "model": model_name,
            "messages": clean_messages,
            "stream": stream,
        }
        if "think" in controls:
            payload["think"] = controls["think"]
        elif self.think is not None:
            payload["think"] = self.think
        options: dict[str, int | float] = {}
        if self.num_ctx:
            options["num_ctx"] = self.num_ctx

        effective_num_predict = self.num_predict
        if output_budget:
            effective_num_predict = min(effective_num_predict, output_budget) if effective_num_predict else output_budget
        if effective_num_predict:
            options["num_predict"] = effective_num_predict

        if response_schema is not None:
            payload["format"] = response_schema
            options["temperature"] = self.structured_temperature
        elif structured:
            payload["format"] = "json"
            options["temperature"] = self.structured_temperature
        if is_gemma26(model_name):
            options.update(GEMMA26_SAMPLING)
            if not structured:
                options["temperature"] = 1.0
        if "temperature" in controls:
            options["temperature"] = controls["temperature"]
        if options:
            payload["options"] = options

        self.last_chat_metrics = {}
        runtime = None
        required_context = None
        memory_retries = 0
        if self.adaptive_runtime and self.num_ctx and effective_num_predict:
            runtime = self._runtime_state(model_name)
            required_context = estimated_input(clean_messages) + effective_num_predict
            try:
                options["num_ctx"] = runtime.choose(self.num_ctx, required_context)
            except ValueError as exc:
                raise OllamaError(f"{model_name}: {exc}") from exc
            if runtime.batch_size:
                options["num_batch"] = runtime.batch_size
            payload["options"] = options
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with self._make_client(for_chat=True) as client:
                    response = client.post("/api/chat", json=payload)
                    response.raise_for_status()
                    raw = response.text
                    self.last_chat_metrics = extract_ollama_chat_metrics(raw)
                    if structured and not stream:
                        data = response.json()
                        message = data.get("message") or {}
                        if data.get("done_reason") == "length" and message.get("thinking") and not message.get("content"):
                            initial_metrics = self.last_chat_metrics
                            # The server completed inference successfully. It used the
                            # allowance on reasoning, so request one bounded verdict
                            # instead of classifying this as a transport outage.
                            final_budget = min(effective_num_predict or 4096, 4096)
                            notes = str(message["thinking"])
                            note_limit = len(notes)
                            actual_context = options.get("num_ctx") or self.num_ctx
                            if actual_context:
                                source_tokens = estimated_input(clean_messages) if runtime else sum(len(item.get("content", "")) for item in clean_messages) // 4
                                note_limit = max(0, (actual_context - source_tokens - final_budget - 1024) * (3 if runtime else 4))
                            if len(notes) > note_limit:
                                half = note_limit // 2
                                notes = notes[:half] + "\n[Provisional analysis excerpted for context headroom.]\n" + notes[-half:] if half else ""
                            verdict = dict(payload)
                            verdict["think"] = False
                            verdict["options"] = {**options, "num_predict": final_budget}
                            verdict["messages"] = [*clean_messages, {"role": "user", "content": json.dumps({
                                "partial_analysis_for_verification": notes,
                                "instruction": "The bounded analysis pass reached its token limit. Now produce the final JSON immediately. These notes are provisional analysis, not manuscript evidence. Verify each alleged defect against the original source above. Discard speculation and settled calculations. Cite only actual source prose, preferably its numbered evidence_paragraphs. Do not continue thinking or add commentary.",
                            })}]
                            response = client.post("/api/chat", json=verdict)
                            response.raise_for_status()
                            raw = response.text
                            self.last_chat_metrics = {**extract_ollama_chat_metrics(raw),
                                "reasoning_finalized": True,
                                "reasoning_eval_count": initial_metrics.get("eval_count"),
                                "reasoning_duration_ms": initial_metrics.get("total_duration_ms"),
                                "reasoning_notes_excerpted": len(str(message["thinking"])) > note_limit,
                            }
                    output = parse_ollama_chat_payload(raw)
                    if runtime is not None:
                        chosen = int(options["num_ctx"])
                        if runtime.preferred_context != chosen or memory_retries:
                            self._observe_resident(model_name, runtime)
                        runtime.preferred_context = chosen
                        self.last_chat_metrics.update(runtime.metrics(self.num_ctx, chosen, required_context, memory_retries))
                    return output
            except (httpx.TimeoutException, httpx.RequestError, httpx.HTTPStatusError, json.JSONDecodeError, OllamaError) as exc:
                last_error = exc
                if runtime is not None and isinstance(exc, httpx.HTTPStatusError):
                    body = exc.response.text[:4000]
                    if memory_failure(exc.response.status_code, body):
                        current = int(options["num_ctx"])
                        smaller = runtime.backoff(self.num_ctx, current, required_context) if attempt < self.max_retries else None
                        # A smaller prompt-processing batch can reduce transient
                        # compute allocation even when the context cannot shrink.
                        batch = next((n for n in (256, 128, 64)
                                      if n < (runtime.batch_size or 512)), None)
                        if attempt >= self.max_retries or (smaller is None and batch is None):
                            raise OllamaTransportError(
                                f"Ollama memory pressure for {model_name}: requested context {current}, "
                                f"estimated required {required_context}, output allowance {effective_num_predict}. "
                                "No further safe context/batch adjustment is available within the retry budget. "
                                "Free memory, use a smaller installed model, or reduce workload size. "
                                "The program has not shortened the source or switched models."
                            ) from exc
                        if smaller is not None:
                            options["num_ctx"] = smaller
                        else:
                            runtime.batch_size = batch
                            options["num_batch"] = batch
                        memory_retries += 1
                if attempt >= self.max_retries:
                    break
                self._sleep_before_retry(attempt)
        raise OllamaTransportError(str(last_error) if last_error else "Unable to complete Ollama chat request.")
