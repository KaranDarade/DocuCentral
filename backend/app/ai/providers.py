"""Lightweight async HTTP AI providers for structured JSON, streaming chat, and embeddings."""

import hashlib
import json
import math
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from app.core.config import Settings


class AIProviderError(RuntimeError):
    """Raised when an upstream LLM or embedding provider fails."""


@dataclass(frozen=True)
class AIGenerationResult:
    data: dict[str, Any]
    raw_text: str
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int


class AIProvider(Protocol):
    provider_name: str
    model_name: str
    embed_provider_name: str
    embed_model_name: str

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> AIGenerationResult: ...

    def generate_stream(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
    ) -> AsyncIterator[str]: ...

    async def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


def _deterministic_embed(text: str, dim: int = 768) -> list[float]:
    """Produce normalized deterministic hashed bag-of-trigrams embedding for offline/CI runs."""
    vec = [0.0] * dim
    normalized = re.sub(r"\s+", " ", text.lower()).strip()
    if not normalized:
        return vec
    tokens = re.findall(r"[a-z0-9]+", normalized)
    features = tokens + [normalized[i : i + 3] for i in range(max(0, len(normalized) - 2))]
    for feat in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 6) for v in vec]


def _extract_json_block(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    return {}


def _clean_snippet_excerpt(text: str, max_len: int = 200) -> str:
    """Trim source snippet at a sentence or whitespace boundary without slicing numbers/words."""
    normalized = " ".join(text.strip().split())
    if len(normalized) <= max_len:
        return normalized
    if max_len <= 0:
        return ""
    window = normalized[:max_len]
    # Prefer a complete sentence ending followed by whitespace in the full string
    # (never mistake a decimal split like "$100." | "50" at the slice boundary for a sentence end).
    sentence_ends = [
        m.end()
        for m in re.finditer(r"[.!?]", window)
        if m.end() < len(normalized) and normalized[m.end()].isspace()
    ]
    min_sentence_cut = max_len // 2
    valid_sentences = [pos for pos in sentence_ends if pos >= min_sentence_cut]
    if valid_sentences:
        return window[: valid_sentences[-1]].strip()
    # If the character right after the cut is whitespace, window ends on a complete token.
    if normalized[max_len].isspace():
        cleaned = window.rstrip(" ,;:")
        return f"{cleaned}..." if cleaned else "..."
    # Otherwise cut back to the last whitespace so monetary values/words are never bisected.
    last_space = window.rfind(" ")
    if last_space > 0:
        return window[:last_space].rstrip(" ,;:") + "..."
    if max_len > 3:
        return window[: max_len - 3] + "..."
    return window


class DeterministicAIProvider:
    """Zero-network deterministic provider used by default in tests and offline dev."""

    provider_name = "deterministic"
    embed_provider_name = "deterministic"

    def __init__(
        self,
        *,
        model_name: str = "docucentral-deterministic-v1",
        embed_model: str = "deterministic-trigram-768",
        embed_dim: int = 768,
    ) -> None:
        self.model_name = model_name
        self.embed_model_name = embed_model
        self.embed_dim = embed_dim

    @staticmethod
    def _heuristic_classify(text: str) -> dict[str, Any]:
        low = text.lower()
        if any(k in low for k in ("invoice", "subtotal", "tax", "amount due", "bill to")):
            slug, conf = "invoice", 0.94
        elif any(k in low for k in ("agreement", "clause", "governing law", "hereby agree")):
            slug, conf = "contract", 0.91
        elif any(k in low for k in ("receipt", "merchant", "paid card", "pos")):
            slug, conf = "receipt", 0.89
        else:
            slug, conf = "general_document", 0.72
        return {
            "document_type_slug": slug,
            "confidence": conf,
            "rationale": f"Deterministic lexical classification matched '{slug}'.",
        }

    @staticmethod
    def _heuristic_extract(text: str) -> dict[str, Any]:
        fields: list[dict[str, Any]] = []

        inv_match = re.search(
            r"(?:invoice\s*(?:no\.?|number|#)?[:\s]+)([A-Z0-9-]{3,32})", text, re.IGNORECASE
        )
        if inv_match:
            fields.append(
                {
                    "field_key": "invoice_number",
                    "value": inv_match.group(1).strip(),
                    "confidence": 0.93,
                    "source_quote": inv_match.group(0).strip()[:160],
                }
            )

        vendor_match = re.search(
            r"(?:vendor|from|merchant)[:\s]+([^\n|]{2,80})", text, re.IGNORECASE
        )
        if vendor_match:
            fields.append(
                {
                    "field_key": "vendor_name",
                    "value": vendor_match.group(1).strip(),
                    "confidence": 0.90,
                    "source_quote": vendor_match.group(0).strip()[:160],
                }
            )

        date_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
        if date_match:
            fields.append(
                {
                    "field_key": "invoice_date",
                    "value": date_match.group(1),
                    "confidence": 0.92,
                    "source_quote": date_match.group(0),
                }
            )

        for key, pat in (
            ("subtotal", r"\bsubtotal[:\s]*\$?\s*([0-9]+(?:\.[0-9]{1,2})?)"),
            ("tax_amount", r"\btax(?:\s*amount)?[:\s]*\$?\s*([0-9]+(?:\.[0-9]{1,2})?)"),
            (
                "total_amount",
                r"\b(?:total(?:\s*amount)?|amount\s*due)[:\s]*\$?\s*([0-9]+(?:\.[0-9]{1,2})?)",
            ),
        ):
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                fields.append(
                    {
                        "field_key": key,
                        "value": m.group(1),
                        "confidence": 0.91 if key != "total_amount" else 0.94,
                        "source_quote": m.group(0).strip()[:160],
                    }
                )

        if not fields and text.strip():
            fields.append(
                {
                    "field_key": "summary",
                    "value": " ".join(text.strip().split())[:240],
                    "confidence": 0.70,
                    "source_quote": text.strip()[:160],
                }
            )
        return {"fields": fields}

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> AIGenerationResult:
        _ = json_schema
        t0 = time.perf_counter()
        low_sys = system_prompt.lower()
        if "classify" in low_sys:
            data = self._heuristic_classify(user_prompt)
        elif "extract" in low_sys:
            data = self._heuristic_extract(user_prompt)
        else:
            data = {"answer": user_prompt[:300]}
        raw = json.dumps(data)
        return AIGenerationResult(
            data=data,
            raw_text=raw,
            provider=self.provider_name,
            model=self.model_name,
            prompt_tokens=max(1, len(user_prompt) // 4),
            completion_tokens=max(1, len(raw) // 4),
            latency_ms=max(1, int((time.perf_counter() - t0) * 1000)),
        )

    async def generate_stream(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
    ) -> AsyncIterator[str]:
        async for delta in self.stream_with_usage(
            system_prompt=system_prompt, user_prompt=user_prompt
        ):
            yield delta

    async def stream_with_usage(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        usage_out: dict[str, int] | None = None,
    ) -> AsyncIterator[str]:
        _ = system_prompt
        # Synthesize grounded summary referencing citation tags when present in user prompt.
        # Note: DeterministicAIProvider is non-generative offline fallback and does not interpret
        # free-form question intent beyond returning a clean excerpt from top retrieved chunk.
        cites = re.findall(r"\[C(\d+)\]\s*([^\n]+)", user_prompt)
        if cites:
            first_idx, first_snippet = cites[0]
            clean_excerpt = _clean_snippet_excerpt(first_snippet, max_len=200)
            suffix = "" if clean_excerpt.endswith((".", "!", "?", "...")) else "."
            answer = f"Based on the indexed document sources [{first_idx}], {clean_excerpt}{suffix}"
        else:
            answer = "No matching indexed passages were found for this question in the workspace."
        if usage_out is not None:
            usage_out["prompt_tokens"] = max(1, len(user_prompt) // 4)
            usage_out["completion_tokens"] = max(1, len(answer) // 4)
        for token in answer.split(" "):
            yield token + " "

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [_deterministic_embed(t, self.embed_dim) for t in texts]


def _validate_embed_dims(vectors: list[list[float]], expected_dim: int, provider: str) -> None:
    for vec in vectors:
        if len(vec) != expected_dim:
            raise AIProviderError(
                f"{provider} embedding returned {len(vec)} dimensions; "
                f"schema requires {expected_dim}."
            )


class OllamaAIProvider:
    """Local Ollama REST client using qwen3 / nomic-embed-text."""

    provider_name = "ollama"
    embed_provider_name = "ollama"

    def __init__(
        self, *, base_url: str, chat_model: str, embed_model: str, embed_dim: int = 768
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model_name = chat_model
        self.embed_model = embed_model
        self.embed_model_name = embed_model
        self.embed_dim = embed_dim

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> AIGenerationResult:
        t0 = time.perf_counter()
        payload: dict[str, Any] = {
            "model": self.model_name,
            "stream": False,
            "format": json_schema if json_schema is not None else "json",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "options": {"temperature": 0.1},
        }
        if self.model_name.lower().startswith("qwen3"):
            payload["think"] = False
        async with httpx.AsyncClient(timeout=180.0) as client:
            resp = await client.post(f"{self.base_url}/api/chat", json=payload)
            if resp.status_code >= 400:
                raise AIProviderError(f"Ollama error {resp.status_code}: {resp.text[:300]}")
            body = resp.json()
        raw_text = str(body.get("message", {}).get("content", ""))
        return AIGenerationResult(
            data=_extract_json_block(raw_text),
            raw_text=raw_text,
            provider=self.provider_name,
            model=self.model_name,
            prompt_tokens=int(body.get("prompt_eval_count", 0)),
            completion_tokens=int(body.get("eval_count", 0)),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )

    async def generate_stream(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
    ) -> AsyncIterator[str]:
        async for delta in self.stream_with_usage(
            system_prompt=system_prompt, user_prompt=user_prompt
        ):
            yield delta

    async def stream_with_usage(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        usage_out: dict[str, int] | None = None,
    ) -> AsyncIterator[str]:
        payload: dict[str, Any] = {
            "model": self.model_name,
            "stream": True,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "options": {"temperature": 0.2},
        }
        if self.model_name.lower().startswith("qwen3"):
            payload["think"] = False
        async with (
            httpx.AsyncClient(timeout=180.0) as client,
            client.stream("POST", f"{self.base_url}/api/chat", json=payload) as resp,
        ):
            if resp.status_code >= 400:
                raise AIProviderError(f"Ollama stream error {resp.status_code}")
            async for line in resp.aiter_lines():
                if not line:
                    continue
                data = json.loads(line)
                if usage_out is not None and data.get("done"):
                    usage_out["prompt_tokens"] = int(data.get("prompt_eval_count", 0))
                    usage_out["completion_tokens"] = int(data.get("eval_count", 0))
                delta = data.get("message", {}).get("content")
                if delta:
                    yield str(delta)

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                f"{self.base_url}/api/embed",
                json={"model": self.embed_model, "input": texts},
            )
            if resp.status_code >= 400:
                raise AIProviderError(f"Ollama embed error {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
        vectors = [[float(x) for x in vec] for vec in data["embeddings"]]
        _validate_embed_dims(vectors, self.embed_dim, self.provider_name)
        return vectors


class GeminiAIProvider:
    """Google Gemini API REST adapter."""

    provider_name = "gemini"
    embed_provider_name = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        chat_model: str,
        embed_model: str = "gemini-embedding-001",
        embed_dim: int = 768,
    ) -> None:
        self.api_key = api_key
        self.model_name = chat_model
        self.embed_model = embed_model
        self.embed_model_name = embed_model
        self.embed_dim = embed_dim

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> AIGenerationResult:
        _ = json_schema
        t0 = time.perf_counter()
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model_name}:generateContent"
        )
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                url,
                headers={"x-goog-api-key": self.api_key},
                json=payload,
            )
            if resp.status_code >= 400:
                raise AIProviderError(f"Gemini error {resp.status_code}: {resp.text[:300]}")
            body = resp.json()
        candidates = body.get("candidates") or []
        raw_text = ""
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            raw_text = "".join(str(p.get("text", "")) for p in parts)
        usage = body.get("usageMetadata", {})
        return AIGenerationResult(
            data=_extract_json_block(raw_text),
            raw_text=raw_text,
            provider=self.provider_name,
            model=self.model_name,
            prompt_tokens=int(usage.get("promptTokenCount", 0)),
            completion_tokens=int(usage.get("candidatesTokenCount", 0)),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )

    async def generate_stream(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
    ) -> AsyncIterator[str]:
        async for delta in self.stream_with_usage(
            system_prompt=system_prompt, user_prompt=user_prompt
        ):
            yield delta

    async def stream_with_usage(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        usage_out: dict[str, int] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> AsyncIterator[str]:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model_name}:streamGenerateContent"
        )
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.2},
        }

        async def _consume(http: httpx.AsyncClient) -> AsyncIterator[str]:
            async with http.stream(
                "POST",
                url,
                params={"alt": "sse"},
                headers={"x-goog-api-key": self.api_key},
                json=payload,
            ) as resp:
                if resp.status_code >= 400:
                    err_body = (await resp.aread()).decode("utf-8", errors="replace")[:300]
                    raise AIProviderError(f"Gemini stream error {resp.status_code}: {err_body}")
                async for line in resp.aiter_lines():
                    stripped = line.strip()
                    if not stripped or not stripped.startswith("data:"):
                        continue
                    data_str = stripped[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk_obj = json.loads(data_str)
                    except json.JSONDecodeError as exc:
                        raise AIProviderError("Malformed Gemini SSE JSON chunk.") from exc
                    if isinstance(chunk_obj, dict) and chunk_obj.get("error"):
                        raise AIProviderError(f"Gemini stream failed: {chunk_obj['error']}")
                    usage = chunk_obj.get("usageMetadata")
                    if usage_out is not None and isinstance(usage, dict):
                        usage_out["prompt_tokens"] = int(usage.get("promptTokenCount", 0))
                        usage_out["completion_tokens"] = int(usage.get("candidatesTokenCount", 0))
                    candidates = chunk_obj.get("candidates") or []
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        for part in parts:
                            txt = part.get("text") if isinstance(part, dict) else None
                            if txt:
                                yield str(txt)

        if client is not None:
            async for delta in _consume(client):
                yield delta
        else:
            async with httpx.AsyncClient(timeout=120.0) as owned_client:
                async for delta in _consume(owned_client):
                    yield delta

    async def embed_texts(
        self,
        texts: list[str],
        *,
        client: httpx.AsyncClient | None = None,
    ) -> list[list[float]]:
        if not texts:
            return []
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.embed_model}:embedContent"
        )

        async def _run(http: httpx.AsyncClient) -> list[list[float]]:
            out: list[list[float]] = []
            for t in texts:
                resp = await http.post(
                    url,
                    headers={"x-goog-api-key": self.api_key},
                    json={
                        "model": f"models/{self.embed_model}",
                        "content": {"parts": [{"text": t}]},
                        "outputDimensionality": self.embed_dim,
                    },
                )
                if resp.status_code >= 400:
                    raise AIProviderError(
                        f"Gemini embed error {resp.status_code}: {resp.text[:200]}"
                    )
                out.append([float(v) for v in resp.json()["embedding"]["values"]])
            return out

        if client is not None:
            vectors = await _run(client)
        else:
            async with httpx.AsyncClient(timeout=60.0) as owned_client:
                vectors = await _run(owned_client)
        _validate_embed_dims(vectors, self.embed_dim, self.provider_name)
        return vectors


class OpenAIProvider:
    """OpenAI REST adapter."""

    provider_name = "openai"
    embed_provider_name = "openai"

    def __init__(
        self,
        *,
        api_key: str,
        chat_model: str,
        embed_model: str = "text-embedding-3-small",
        embed_dim: int = 768,
    ) -> None:
        self.api_key = api_key
        self.model_name = chat_model
        self.embed_model = embed_model
        self.embed_model_name = embed_model
        self.embed_dim = embed_dim

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> AIGenerationResult:
        _ = json_schema
        t0 = time.perf_counter()
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.model_name,
                    "temperature": 0.1,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
            )
            if resp.status_code >= 400:
                raise AIProviderError(f"OpenAI error {resp.status_code}: {resp.text[:300]}")
            body = resp.json()
        raw_text = str(body["choices"][0]["message"]["content"])
        usage = body.get("usage", {})
        return AIGenerationResult(
            data=_extract_json_block(raw_text),
            raw_text=raw_text,
            provider=self.provider_name,
            model=self.model_name,
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )

    async def generate_stream(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
    ) -> AsyncIterator[str]:
        async for delta in self.stream_with_usage(
            system_prompt=system_prompt, user_prompt=user_prompt
        ):
            yield delta

    async def stream_with_usage(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        usage_out: dict[str, int] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> AsyncIterator[str]:
        payload = {
            "model": self.model_name,
            "temperature": 0.2,
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }

        async def _consume(http: httpx.AsyncClient) -> AsyncIterator[str]:
            async with http.stream(
                "POST",
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=payload,
            ) as resp:
                if resp.status_code >= 400:
                    err_body = (await resp.aread()).decode("utf-8", errors="replace")[:300]
                    raise AIProviderError(f"OpenAI stream error {resp.status_code}: {err_body}")
                async for line in resp.aiter_lines():
                    stripped = line.strip()
                    if not stripped or not stripped.startswith("data:"):
                        continue
                    data_str = stripped[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk_obj = json.loads(data_str)
                    except json.JSONDecodeError as exc:
                        raise AIProviderError("Malformed OpenAI SSE JSON chunk.") from exc
                    if isinstance(chunk_obj, dict) and chunk_obj.get("error"):
                        raise AIProviderError(f"OpenAI stream failed: {chunk_obj['error']}")
                    usage = chunk_obj.get("usage")
                    if usage_out is not None and isinstance(usage, dict):
                        usage_out["prompt_tokens"] = int(usage.get("prompt_tokens", 0))
                        usage_out["completion_tokens"] = int(usage.get("completion_tokens", 0))
                    choices = chunk_obj.get("choices") or []
                    if choices:
                        delta = choices[0].get("delta", {})
                        txt = delta.get("content") if isinstance(delta, dict) else None
                        if txt:
                            yield str(txt)

        if client is not None:
            async for delta in _consume(client):
                yield delta
        else:
            async with httpx.AsyncClient(timeout=120.0) as owned_client:
                async for delta in _consume(owned_client):
                    yield delta

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                "https://api.openai.com/v1/embeddings",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.embed_model,
                    "input": texts,
                    "dimensions": self.embed_dim,
                },
            )
            if resp.status_code >= 400:
                raise AIProviderError(f"OpenAI embed error {resp.status_code}")
            data = resp.json()["data"]
        vectors = [[float(v) for v in item["embedding"]] for item in data]
        _validate_embed_dims(vectors, self.embed_dim, self.provider_name)
        return vectors


class CompositeAIProvider:
    """Routes chat/extraction and vector embeddings to independent configured providers."""

    def __init__(self, *, chat_provider: AIProvider, embed_provider: AIProvider) -> None:
        self._chat = chat_provider
        self._embed = embed_provider
        self.provider_name = chat_provider.provider_name
        self.model_name = chat_provider.model_name
        self.embed_provider_name = getattr(
            embed_provider, "embed_provider_name", embed_provider.provider_name
        )
        self.embed_model_name = getattr(
            embed_provider, "embed_model_name", embed_provider.model_name
        )

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> AIGenerationResult:
        return await self._chat.generate_json(
            system_prompt=system_prompt, user_prompt=user_prompt, json_schema=json_schema
        )

    async def generate_stream(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
    ) -> AsyncIterator[str]:
        async for delta in self._chat.generate_stream(
            system_prompt=system_prompt, user_prompt=user_prompt
        ):
            yield delta

    async def stream_with_usage(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        usage_out: dict[str, int] | None = None,
    ) -> AsyncIterator[str]:
        stream_fn = getattr(self._chat, "stream_with_usage", None)
        if callable(stream_fn):
            iterator: Any = stream_fn(
                system_prompt=system_prompt, user_prompt=user_prompt, usage_out=usage_out
            )
        else:
            iterator = self._chat.generate_stream(
                system_prompt=system_prompt, user_prompt=user_prompt
            )
        async for delta in iterator:
            yield str(delta)

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return await self._embed.embed_texts(texts)


def _build_single_provider(kind: str, settings: Settings) -> AIProvider:
    if kind == "ollama":
        return OllamaAIProvider(
            base_url=settings.ollama_base_url,
            chat_model=settings.ollama_chat_model,
            embed_model=settings.ollama_embed_model,
            embed_dim=settings.rag_embedding_dim,
        )
    if kind == "gemini" and settings.gemini_api_key:
        return GeminiAIProvider(
            api_key=settings.gemini_api_key,
            chat_model=settings.gemini_chat_model,
            embed_model=settings.gemini_embed_model,
            embed_dim=settings.rag_embedding_dim,
        )
    if kind == "openai" and settings.openai_api_key:
        return OpenAIProvider(
            api_key=settings.openai_api_key,
            chat_model=settings.openai_chat_model,
            embed_model=settings.openai_embed_model,
            embed_dim=settings.rag_embedding_dim,
        )
    return DeterministicAIProvider(embed_dim=settings.rag_embedding_dim)


def get_ai_provider(settings: Settings) -> AIProvider:
    """Return configured AIProvider, optionally separating chat and embedding providers."""
    chat_kind = settings.ai_provider.lower().strip()
    embed_kind = settings.effective_embedding_provider()
    chat_provider = _build_single_provider(chat_kind, settings)
    if embed_kind == chat_kind:
        return chat_provider
    embed_provider = _build_single_provider(embed_kind, settings)
    return CompositeAIProvider(chat_provider=chat_provider, embed_provider=embed_provider)
