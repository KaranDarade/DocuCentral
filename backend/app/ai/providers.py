"""Lightweight async HTTP AI providers for structured JSON, streaming chat, and embeddings."""

import hashlib
import json
import math
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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

    @staticmethod
    def _parse_reference_now(user_prompt: str) -> datetime:
        match = re.search(r"Current UTC time:\s*([0-9T:\-+Z.]+)", user_prompt)
        if match:
            raw_iso = match.group(1).replace("Z", "+00:00")
            try:
                parsed = datetime.fromisoformat(raw_iso)
                return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
            except ValueError:
                pass
        return datetime.now(UTC)

    @staticmethod
    def _extract_current_question(user_prompt: str) -> str:
        match = re.search(r"Question:\s*(.+)$", user_prompt.strip(), flags=re.MULTILINE)
        if match:
            return match.group(1).strip()
        lines = [line.strip() for line in user_prompt.splitlines() if line.strip()]
        return lines[-1] if lines else user_prompt.strip()

    @classmethod
    def _heuristic_audit_intent(cls, user_prompt: str) -> dict[str, Any]:
        now = cls._parse_reference_now(user_prompt)
        question = cls._extract_current_question(user_prompt)
        low = " ".join(question.lower().split())

        # Reject mutating or cross-tenant/SQL requests cleanly as out_of_scope
        out_of_scope_markers = (
            "select ",
            "drop table",
            "insert into",
            "update audit",
            "delete from",
            "deactivate org",
            "restore org",
            "change role",
            "make admin",
            "grant permission",
            "run workflow",
            "trigger webhook",
            "archive this document",
            "delete this document",
            "other organization",
            "another organization",
            "another tenant",
            "across all org",
        )
        if any(marker in low for marker in out_of_scope_markers):
            return {
                "intent_type": "out_of_scope",
                "actions": [],
                "include_assistant_usage": False,
                "limit": 20,
                "sort_order": "desc",
                "clarification_reason": (
                    "The AI Audit Assistant is strictly read-only, scoped to your current "
                    "organization, and never executes SQL or administrative mutations."
                ),
            }

        # Underspecified or ambiguous pronouns require clarification
        low_clean = low.rstrip("?!. ")
        vague_phrases = {
            "what happened",
            "check that",
            "show details",
            "show them",
            "what did he do",
            "what did she do",
            "what did they do",
            "help",
        }
        has_ambiguous_pronoun = bool(re.search(r"\b(it|that|him|her|they|he|she)\b", low_clean))
        has_concrete_entity = any(
            kw in low_clean
            for kw in (
                "archived",
                "uploaded",
                "lifecycle",
                "actor",
                "event",
                "review",
                "document",
            )
        )
        if (
            len(low_clean) < 8
            or low_clean in vague_phrases
            or (has_ambiguous_pronoun and not has_concrete_entity)
        ):
            return {
                "intent_type": "needs_clarification",
                "actions": [],
                "include_assistant_usage": False,
                "limit": 20,
                "sort_order": "desc",
                "clarification_reason": (
                    "Please specify what audit activity you want to inspect (for example, an "
                    "action type, actor name/email, document name, or date range)."
                ),
            }

        limit = 20
        limit_match = re.search(r"\b(?:last|top|first|recent)\s+(\d{1,3})\b", low)
        if limit_match:
            limit = min(max(int(limit_match.group(1)), 1), 50)

        sort_order = (
            "asc" if any(w in low for w in ("oldest", "earliest", "chronological")) else "desc"
        )

        date_from: datetime | None = None
        date_to: datetime | None = None
        comparison_date_from: datetime | None = None
        comparison_date_to: datetime | None = None

        if "last month" in low:
            first_this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            date_to = first_this_month - timedelta(seconds=1)
            date_from = date_to.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        elif "this week" in low and ("compare" in low or "vs" in low) and "last week" in low:
            start_this_week = (now - timedelta(days=now.weekday())).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            date_from = start_this_week
            date_to = now
            comparison_date_from = start_this_week - timedelta(days=7)
            comparison_date_to = start_this_week - timedelta(seconds=1)
        elif "yesterday" in low:
            start_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
            date_from = start_today - timedelta(days=1)
            date_to = start_today - timedelta(seconds=1)
        elif "today" in low:
            date_from = now.replace(hour=0, minute=0, second=0, microsecond=0)
            date_to = now
        elif "last week" in low:
            date_from = now - timedelta(days=7)
            date_to = now
        else:
            days_match = re.search(r"\blast\s+(\d{1,3})\s+days?\b", low)
            if days_match:
                days_val = min(max(int(days_match.group(1)), 1), 365)
                date_from = now - timedelta(days=days_val)
                date_to = now

        actions: list[str] = []
        resource_type: str | None = None
        include_assistant_usage = False

        if any(p in low for p in ("assistant usage", "audit assistant", "assistant_queried")):
            actions.append("audit.assistant_queried")
            resource_type = "audit_assistant"
            include_assistant_usage = True
        if any(p in low for p in ("lifecycle", "deactivated", "restored", "renamed")):
            actions.extend(
                [
                    "organization.created",
                    "organization.updated",
                    "organization.deactivated",
                    "organization.restored",
                ]
            )
            resource_type = "organization"
        if "archived" in low:
            actions.append("document.archived")
            resource_type = resource_type or "document"
        if "permanently deleted" in low or "deleted permanently" in low:
            actions.append("document.permanently_deleted")
            resource_type = resource_type or "document"
        if "uploaded" in low:
            actions.append("document.uploaded")
            resource_type = resource_type or "document"
        if "parsed" in low:
            actions.append("document.parsed")
            resource_type = resource_type or "document"
        if "extracted" in low or "extraction" in low:
            actions.append("document.extracted")
            resource_type = resource_type or "document"
        if "reprocess" in low or "replayed" in low:
            if "job" in low or "replay" in low:
                actions.append("job.replayed")
            else:
                actions.append("document.reprocess_enqueued")
        if "approved" in low:
            actions.append("review.approve")
            resource_type = resource_type or "review_task"
        if "rejected" in low:
            actions.append("review.reject")
            resource_type = resource_type or "review_task"
        if "reviewed" in low and "approved" not in low and "rejected" not in low:
            actions.append("review")
            resource_type = resource_type or "review_task"
        if "workflow" in low and not actions:
            actions.append("workflow")
            resource_type = "workflow_rule"
        if ("invite" in low or "member" in low or "role" in low) and not actions:
            actions.append("organization")

        actor_query: str | None = None
        if "system worker" in low or "by system" in low:
            actor_query = "system"
        else:
            email_match = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", question)
            if email_match:
                actor_query = email_match.group(0)
            else:
                by_match = re.search(
                    r"\b(?:by|user|actor)\s+([A-Za-z][A-Za-z0-9_.-]{1,40}(?:\s+[A-Za-z][A-Za-z0-9_.-]{1,40})?)",
                    question,
                )
                if by_match:
                    candidate = by_match.group(1).strip()
                    stop_tokens = {
                        "last",
                        "this",
                        "today",
                        "yesterday",
                        "organization",
                        "date",
                        "action",
                        "type",
                    }
                    kept = [w for w in candidate.split() if w.lower() not in stop_tokens]
                    if kept:
                        actor_query = " ".join(kept)
                if actor_query is None:
                    did_match = re.search(r"\bdid\s+([A-Z][a-zA-Z0-9_.-]{1,40})\s+", question)
                    if did_match:
                        actor_query = did_match.group(1).strip()

        doc_query: str | None = None
        doc_match = re.search(
            r'["\']([^"\']+\.[a-zA-Z0-9]{2,6})["\']|([\w-]+\.(?:pdf|docx|xlsx|txt|png|jpg))',
            question,
            flags=re.IGNORECASE,
        )
        if doc_match:
            doc_query = (doc_match.group(1) or doc_match.group(2) or "").strip()

        is_summary = any(
            kw in low
            for kw in (
                "how many",
                "count",
                "top actor",
                "most active",
                "frequency",
                "breakdown",
                "summarize",
                "summary",
                "compare",
                "statistics",
            )
        )

        return {
            "intent_type": "summarize_patterns" if is_summary else "query_events",
            "actions": actions[:8],
            "include_assistant_usage": include_assistant_usage,
            "actor_query": actor_query,
            "resource_type": resource_type,
            "document_query": doc_query,
            "date_from": date_from.isoformat() if date_from else None,
            "date_to": date_to.isoformat() if date_to else None,
            "comparison_date_from": (
                comparison_date_from.isoformat() if comparison_date_from else None
            ),
            "comparison_date_to": comparison_date_to.isoformat() if comparison_date_to else None,
            "sort_order": sort_order,
            "limit": limit,
        }

    @staticmethod
    def _heuristic_audit_summary(user_prompt: str) -> dict[str, Any]:
        block_match = re.search(
            r"<untrusted_audit_records>\s*(\{.*\})\s*</untrusted_audit_records>",
            user_prompt,
            flags=re.DOTALL,
        )
        raw_json = block_match.group(1) if block_match else user_prompt
        payload = _extract_json_block(raw_json)
        total = int(payload.get("total_matching", 0))
        returned = int(payload.get("returned_count", 0))
        action_counts = payload.get("action_counts") or []
        top_actors = payload.get("top_actors") or []
        events = payload.get("events") or []
        comp = payload.get("comparison_counts")

        if total == 0:
            return {
                "summary": "No matching audit events were found for this organization.",
                "highlights": [],
            }

        summary = (
            f"Found {total} matching audit event{'s' if total != 1 else ''} (showing {returned})."
        )
        highlights: list[dict[str, Any]] = []
        if action_counts:
            first_act = action_counts[0]
            highlights.append(
                {
                    "text": (
                        f"Top action: {first_act['action']} ({first_act['count']} matching events)."
                    ),
                    "evidence_type": "action_aggregate",
                    "event_aliases": [],
                    "aggregate_key": str(first_act["action"]),
                }
            )
        if top_actors:
            first_actor = top_actors[0]
            alias = str(first_actor["actor_alias"])
            highlights.append(
                {
                    "text": f"Most active actor: {alias} ({first_actor['count']} events).",
                    "evidence_type": "actor_aggregate",
                    "event_aliases": [],
                    "aggregate_key": alias,
                }
            )
        if events:
            first_ev = events[0]
            evt_alias = str(first_ev["event_alias"])
            highlights.append(
                {
                    "text": (
                        f"Most recent event: {first_ev['action']} by "
                        f"{first_ev['actor_alias']} at {first_ev['created_at']}."
                    ),
                    "evidence_type": "event",
                    "event_aliases": [evt_alias],
                    "aggregate_key": None,
                }
            )
        if isinstance(comp, dict):
            highlights.append(
                {
                    "text": (
                        f"Period count comparison: {comp.get('primary_total', 0)} events vs. "
                        f"{comp.get('comparison_total', 0)} baseline events."
                    ),
                    "evidence_type": "period_comparison",
                    "event_aliases": [],
                    "aggregate_key": "comparison_counts",
                }
            )
        return {"summary": summary, "highlights": highlights}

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
        if "task:audit_intent" in low_sys or "audit query intent" in low_sys:
            data = self._heuristic_audit_intent(user_prompt)
        elif "task:audit_summary" in low_sys or "audit explanation" in low_sys:
            data = self._heuristic_audit_summary(user_prompt)
        elif "classify" in low_sys:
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


DEFAULT_MAX_AI_JSON_RESPONSE_BYTES = 262_144  # 256 KiB hard ceiling for structured JSON calls


async def _read_bounded_json_response(
    resp: httpx.Response,
    *,
    provider_label: str,
    max_bytes: int = DEFAULT_MAX_AI_JSON_RESPONSE_BYTES,
    forbid_redirects: bool = False,
) -> dict[str, Any]:
    """Read an HTTP JSON response with upfront Content-Length and streamed byte caps."""
    if max_bytes < 1:
        raise ValueError("max_bytes must be >= 1.")
    if forbid_redirects and 300 <= resp.status_code < 400:
        raise AIProviderError(
            f"{provider_label} HTTP redirects are forbidden for endpoint security."
        )

    raw_ce = resp.headers.get("content-encoding")
    if raw_ce is not None:
        encodings = [part.strip().lower() for part in raw_ce.split(",") if part.strip()]
        if any(enc != "identity" for enc in encodings):
            raise AIProviderError(
                f"{provider_label} returned unsupported Content-Encoding: {raw_ce.strip()[:64]!r}."
            )

    raw_cl = resp.headers.get("content-length")
    if raw_cl is not None:
        try:
            declared_length = int(raw_cl.strip())
        except ValueError as exc:
            raise AIProviderError(
                f"{provider_label} returned invalid Content-Length header."
            ) from exc
        if declared_length < 0:
            raise AIProviderError(f"{provider_label} returned negative Content-Length header.")
        if declared_length > max_bytes:
            raise AIProviderError(
                f"{provider_label} response Content-Length exceeded maximum allowed "
                f"{max_bytes} bytes."
            )

    if resp.is_stream_consumed:
        # In-memory ByteStream responses (for example MockTransport content=/json=) are already
        # materialized on the Response object; real HTTP and streaming responses take aiter_raw().
        raw_bytes = resp.content
        if len(raw_bytes) > max_bytes:
            raise AIProviderError(
                f"{provider_label} response exceeded maximum allowed {max_bytes} bytes."
            )
    else:
        chunks: list[bytes] = []
        total_bytes = 0
        # Use aiter_raw() so HTTPX never eagerly decompresses payloads in memory before size checks.
        async for chunk in resp.aiter_raw():
            if not chunk:
                continue
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise AIProviderError(
                    f"{provider_label} response exceeded maximum allowed {max_bytes} bytes."
                )
            chunks.append(chunk)
        raw_bytes = b"".join(chunks)
    if resp.status_code >= 400:
        err_snippet = raw_bytes[:300].decode("utf-8", errors="replace")
        raise AIProviderError(f"{provider_label} error {resp.status_code}: {err_snippet}")

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AIProviderError(f"{provider_label} returned malformed JSON response.") from exc
    if not isinstance(parsed, dict):
        raise AIProviderError(f"{provider_label} returned non-object JSON payload.")
    return parsed


class OllamaAIProvider:
    """Local Ollama REST client using qwen3 / nomic-embed-text."""

    provider_name = "ollama"
    embed_provider_name = "ollama"

    def __init__(
        self,
        *,
        base_url: str,
        chat_model: str,
        embed_model: str,
        embed_dim: int = 768,
        timeout_seconds: float = 180.0,
        max_response_bytes: int = DEFAULT_MAX_AI_JSON_RESPONSE_BYTES,
        http_client_factory: Callable[[float], httpx.AsyncClient] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model_name = chat_model
        self.embed_model = embed_model
        self.embed_model_name = embed_model
        self.embed_dim = embed_dim
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes
        self._http_client_factory = http_client_factory

    def _build_client(self, timeout: float) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory(timeout)
        return httpx.AsyncClient(timeout=timeout, follow_redirects=False)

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
        async with (
            self._build_client(self.timeout_seconds) as client,
            client.stream(
                "POST",
                f"{self.base_url}/api/chat",
                headers={"Accept-Encoding": "identity"},
                json=payload,
            ) as resp,
        ):
            body = await _read_bounded_json_response(
                resp,
                provider_label="Ollama",
                max_bytes=self.max_response_bytes,
                forbid_redirects=True,
            )
        message_obj = body.get("message")
        if not isinstance(message_obj, dict):
            raise AIProviderError("Ollama returned malformed chat response payload.")
        raw_text = str(message_obj.get("content", ""))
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
            self._build_client(180.0) as client,
            client.stream("POST", f"{self.base_url}/api/chat", json=payload) as resp,
        ):
            if 300 <= resp.status_code < 400:
                raise AIProviderError("Ollama HTTP redirects are forbidden for endpoint security.")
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
        async with self._build_client(120.0) as client:
            resp = await client.post(
                f"{self.base_url}/api/embed",
                json={"model": self.embed_model, "input": texts},
            )
            if 300 <= resp.status_code < 400:
                raise AIProviderError("Ollama HTTP redirects are forbidden for endpoint security.")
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
        timeout_seconds: float = 60.0,
        trust_env: bool = True,
        max_response_bytes: int = DEFAULT_MAX_AI_JSON_RESPONSE_BYTES,
    ) -> None:
        self.api_key = api_key
        self.model_name = chat_model
        self.embed_model = embed_model
        self.embed_model_name = embed_model
        self.embed_dim = embed_dim
        self.timeout_seconds = timeout_seconds
        self.trust_env = trust_env
        self.max_response_bytes = max_response_bytes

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
        async with (
            httpx.AsyncClient(
                timeout=self.timeout_seconds,
                follow_redirects=False,
                trust_env=self.trust_env,
            ) as client,
            client.stream(
                "POST",
                url,
                headers={"x-goog-api-key": self.api_key, "Accept-Encoding": "identity"},
                json=payload,
            ) as resp,
        ):
            body = await _read_bounded_json_response(
                resp,
                provider_label="Gemini",
                max_bytes=self.max_response_bytes,
            )
        candidates = body.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise AIProviderError("Gemini returned malformed response payload.")
        raw_text = ""
        first_cand = candidates[0]
        if not isinstance(first_cand, dict):
            raise AIProviderError("Gemini returned malformed candidate payload.")
        content_obj = first_cand.get("content") or {}
        if not isinstance(content_obj, dict):
            raise AIProviderError("Gemini returned malformed content payload.")
        parts = content_obj.get("parts") or []
        if not isinstance(parts, list):
            raise AIProviderError("Gemini returned malformed content parts payload.")
        raw_text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
        raw_usage = body.get("usageMetadata")
        usage = raw_usage if isinstance(raw_usage, dict) else {}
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
            async with httpx.AsyncClient(
                timeout=120.0,
                follow_redirects=False,
                trust_env=self.trust_env,
            ) as owned_client:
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
            async with httpx.AsyncClient(
                timeout=60.0,
                follow_redirects=False,
                trust_env=self.trust_env,
            ) as owned_client:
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
        timeout_seconds: float = 60.0,
        trust_env: bool = True,
        max_response_bytes: int = DEFAULT_MAX_AI_JSON_RESPONSE_BYTES,
    ) -> None:
        self.api_key = api_key
        self.model_name = chat_model
        self.embed_model = embed_model
        self.embed_model_name = embed_model
        self.embed_dim = embed_dim
        self.timeout_seconds = timeout_seconds
        self.trust_env = trust_env
        self.max_response_bytes = max_response_bytes

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> AIGenerationResult:
        _ = json_schema
        t0 = time.perf_counter()
        async with (
            httpx.AsyncClient(
                timeout=self.timeout_seconds,
                follow_redirects=False,
                trust_env=self.trust_env,
            ) as client,
            client.stream(
                "POST",
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Accept-Encoding": "identity",
                },
                json={
                    "model": self.model_name,
                    "temperature": 0.1,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
            ) as resp,
        ):
            body = await _read_bounded_json_response(
                resp,
                provider_label="OpenAI",
                max_bytes=self.max_response_bytes,
            )
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise AIProviderError("OpenAI returned malformed response payload.")
        msg = choices[0].get("message")
        if not isinstance(msg, dict) or "content" not in msg or msg["content"] is None:
            raise AIProviderError("OpenAI returned malformed chat message payload.")
        raw_text = str(msg["content"])
        raw_usage = body.get("usage")
        usage = raw_usage if isinstance(raw_usage, dict) else {}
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
            async with httpx.AsyncClient(
                timeout=120.0,
                follow_redirects=False,
                trust_env=self.trust_env,
            ) as owned_client:
                async for delta in _consume(owned_client):
                    yield delta

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        async with httpx.AsyncClient(
            timeout=120.0,
            follow_redirects=False,
            trust_env=self.trust_env,
        ) as client:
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
            max_response_bytes=settings.ai_json_max_response_bytes,
        )
    if kind == "gemini" and settings.gemini_api_key:
        return GeminiAIProvider(
            api_key=settings.gemini_api_key,
            chat_model=settings.gemini_chat_model,
            embed_model=settings.gemini_embed_model,
            embed_dim=settings.rag_embedding_dim,
            trust_env=settings.ai_cloud_trust_env,
            max_response_bytes=settings.ai_json_max_response_bytes,
        )
    if kind == "openai" and settings.openai_api_key:
        return OpenAIProvider(
            api_key=settings.openai_api_key,
            chat_model=settings.openai_chat_model,
            embed_model=settings.openai_embed_model,
            embed_dim=settings.rag_embedding_dim,
            trust_env=settings.ai_cloud_trust_env,
            max_response_bytes=settings.ai_json_max_response_bytes,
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
