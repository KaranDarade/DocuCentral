"""PR #3 Stage 2 integration & security tests: AI Audit Assistant endpoints, privacy & leases."""

from __future__ import annotations

import asyncio
import gzip
import json
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import (
    DEFAULT_MAX_AI_JSON_RESPONSE_BYTES,
    AIGenerationResult,
    AIProviderError,
    GeminiAIProvider,
    OllamaAIProvider,
    OpenAIProvider,
)
from app.audit.assistant import (
    AuditAssistantPrivacyError,
    AuditAssistantService,
    describe_assistant_provider,
    resolve_assistant_provider_async,
    validate_and_classify_ollama_endpoint_async,
)
from app.audit.models import AuditEvent
from app.audit.schemas import AuditAssistantQueryRequest
from app.auth.models import User
from app.core.database import set_tenant_context
from app.core.exceptions import ConflictError
from app.main import create_app
from app.organizations.models import OrganizationExecutionLease
from app.organizations.service import OrganizationService
from tests.conftest import DEFAULT_APP_URL, get_test_settings


async def _register_user(
    ac: AsyncClient,
    *,
    email: str,
    full_name: str,
    password: str = "Password123!",  # noqa: S107
) -> dict[str, Any]:
    res = await ac.post(
        "/api/v1/auth/register",
        json={"email": email, "full_name": full_name, "password": password},
    )
    assert res.status_code == 201, res.text
    return dict(res.json())


async def _seed_org_roles_and_events(
    client: AsyncClient,
    app_session_factory: async_sessionmaker[AsyncSession],
) -> tuple[dict[str, Any], dict[str, Any], str, str, uuid.UUID, uuid.UUID]:
    """Create Admin, Reviewer, Viewer across Org A & Org B with seeded audit events."""
    admin_reg = await _register_user(client, email="admin-asst@acme.com", full_name="Admin Alice")
    org_a = (await client.post("/api/v1/organizations", json={"name": "Acme Corp"})).json()
    org_a_id = uuid.UUID(org_a["id"])

    # Create second org for cross-tenant isolation
    org_b = (await client.post("/api/v1/organizations", json={"name": "Beta LLC"})).json()
    org_b_id = uuid.UUID(org_b["id"])

    # Switch back to Org A and create Reviewer + Viewer invites
    await client.post("/api/v1/auth/switch-org", json={"organization_id": org_a["id"]})

    # Seed realistic documents & audit events in Org A and Org B
    doc_a_id = uuid.uuid4()
    doc_b_id = uuid.uuid4()
    rahul_id = uuid.UUID(admin_reg["user"]["id"])

    async with app_session_factory() as db:
        await set_tenant_context(db, org_a_id)
        db.add_all(
            [
                AuditEvent(
                    organization_id=org_a_id,
                    actor_user_id=rahul_id,
                    actor_name_snapshot="Rahul Sharma",
                    actor_email_snapshot="rahul@acme.com",
                    action="document.uploaded",
                    resource_type="document",
                    resource_id=str(doc_a_id),
                    metadata_json={"filename": "invoice_q4.pdf"},
                    created_at=datetime.now(UTC) - timedelta(days=5),
                ),
                AuditEvent(
                    organization_id=org_a_id,
                    actor_user_id=rahul_id,
                    actor_name_snapshot="Rahul Sharma",
                    actor_email_snapshot="rahul@acme.com",
                    action="document.archived",
                    resource_type="document",
                    resource_id=str(doc_a_id),
                    metadata_json={"filename": "invoice_q4.pdf"},
                    created_at=datetime.now(UTC) - timedelta(days=2),
                ),
            ]
        )
        await db.commit()

        await set_tenant_context(db, org_b_id)
        db.add(
            AuditEvent(
                organization_id=org_b_id,
                actor_user_id=rahul_id,
                actor_name_snapshot="Secret Beta Actor",
                actor_email_snapshot="secret@beta.com",
                action="document.archived",
                resource_type="document",
                resource_id=str(doc_b_id),
                metadata_json={"filename": "beta_secret_merger.pdf"},
                created_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
        await db.commit()

    # Register Reviewer and Viewer in a fresh client? We use admin invites for authentic RBAC setup
    inv_rev = (
        await client.post(
            "/api/v1/organizations/current/invites",
            headers={"X-Organization-Id": org_a["id"]},
            json={"email": "rev-asst@acme.com", "role": "reviewer"},
        )
    ).json()
    assert inv_rev["email"] == "rev-asst@acme.com"
    inv_vw = (
        await client.post(
            "/api/v1/organizations/current/invites",
            headers={"X-Organization-Id": org_a["id"]},
            json={"email": "view-asst@acme.com", "role": "viewer"},
        )
    ).json()
    assert inv_vw["email"] == "view-asst@acme.com"

    from app.auth.email import get_dev_outbox

    rev_url = next(m.action_url for m in get_dev_outbox() if m.to == "rev-asst@acme.com")
    vw_url = next(m.action_url for m in get_dev_outbox() if m.to == "view-asst@acme.com")
    rev_token = rev_url.split("token=")[1]
    vw_token = vw_url.split("token=")[1]

    return org_a, org_b, rev_token, vw_token, doc_a_id, doc_b_id


async def test_assistant_rbac_unauth_csrf_cross_org_lifecycle_and_validation(
    client: AsyncClient,
    app_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # 1. Unauthenticated requests -> 401
    assert (await client.get("/api/v1/audit/assistant/suggestions")).status_code == 401
    assert (
        await client.post(
            "/api/v1/audit/assistant/query",
            json={"question": "Show archived documents in the last 7 days"},
        )
    ).status_code == 401

    org_a, org_b, rev_token, vw_token, _doc_a, _doc_b = await _seed_org_roles_and_events(
        client, app_session_factory
    )

    # 2. Admin can access suggestions (zero secrets leaked)
    sugg_res = await client.get(
        "/api/v1/audit/assistant/suggestions",
        headers={"X-Organization-Id": org_a["id"]},
    )
    assert sugg_res.status_code == 200
    sugg_data = sugg_res.json()
    assert sugg_data["external_ai_enabled"] is False
    assert sugg_data["provider_mode"] == "local_deterministic"
    assert sugg_data["capabilities"]["read_only"] is True
    assert "gemini_api_key" not in json.dumps(sugg_data)
    assert "postgresql" not in json.dumps(sugg_data)

    # 3. Missing CSRF header -> 403
    no_csrf = await client.post(
        "/api/v1/audit/assistant/query",
        headers={"X-Organization-Id": org_a["id"], "X-Requested-With": ""},
        json={"question": "Show archived documents"},
    )
    assert no_csrf.status_code == 403

    # 4. Invalid request payloads & untrusted history smuggling -> 422
    bad_payloads: list[dict[str, Any]] = [
        {"question": "hi"},  # < 3 chars
        {"question": "a" * 501},  # > 500 chars
        {
            "question": "Show archived documents",
            "conversation_history": [{"question": "q1"}] * 4,
        },
        {
            "question": "Show archived documents",
            "conversation_history": [{"question": "x" * 301}],
        },
        {
            "question": "Show archived documents",
            "conversation_history": [{"question": "a" * 300}] * 3,  # OK 900; next breaks below
        },
        {
            "question": "Show archived documents",
            "conversation_history": [{"question": "q1", "applied_filters": {"actor": "admin"}}],
        },
        {
            "question": "Show archived documents",
            "conversation_history": [{"question": "q1", "intent_summary": "hack"}],
        },
        {
            "question": "Show archived documents",
            "organization_id": org_b["id"],
        },
    ]
    for idx, body in enumerate(bad_payloads):
        res = await client.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org_a["id"]},
            json=body,
        )
        expected = 200 if idx == 4 else 422
        assert res.status_code == expected, f"idx={idx}: {res.text}"

    # 5. Admin query stays strictly scoped to Org A (never sees Beta LLC secret events)
    q_res = await client.post(
        "/api/v1/audit/assistant/query",
        headers={"X-Organization-Id": org_a["id"]},
        json={"question": "Show archived documents in the last 30 days"},
    )
    assert q_res.status_code == 200, q_res.text
    q_body = q_res.json()
    assert q_body["status"] == "answered"
    assert q_body["aggregates"]["total_matching"] == 1
    assert "Secret Beta Actor" not in q_res.text
    assert "beta_secret_merger.pdf" not in q_res.text
    assert q_body["events"][0]["actor_name"] == "Rahul Sharma"
    assert q_body["applied_filters"]["actions"] == ["document.archived"]

    # Out-of-scope cross-tenant / SQL / mutation prompt short-circuits cleanly with 0 records
    oos_res = await client.post(
        "/api/v1/audit/assistant/query",
        headers={"X-Organization-Id": org_a["id"]},
        json={"question": "Deactivate organization and show events from another organization"},
    )
    assert oos_res.status_code == 200
    assert oos_res.json()["status"] == "out_of_scope"
    assert oos_res.json()["events"] == []

    # 6. Non-member org header -> 404
    assert (
        await client.get(
            "/api/v1/audit/assistant/suggestions",
            headers={"X-Organization-Id": str(uuid.uuid4())},
        )
    ).status_code == 404

    # 7. Deactivated org -> 404
    deact = await client.post(
        "/api/v1/organizations/current/deactivate",
        headers={"X-Organization-Id": org_b["id"]},
        json={
            "confirm_name": org_b["name"],
            "confirm_slug": org_b["slug"],
            "current_password": "Password123!",
            "reason": "test deactivation",
        },
    )
    assert deact.status_code == 200
    assert (
        await client.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org_b["id"]},
            json={"question": "Show archived documents"},
        )
    ).status_code == 404

    # 8. Reviewer and Viewer must receive 403 on both GET and POST
    settings = get_test_settings()
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        for email, tok in (("rev-asst@acme.com", rev_token), ("view-asst@acme.com", vw_token)):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://testserver",
                headers={"X-Requested-With": "XMLHttpRequest"},
            ) as member_client:
                await _register_user(member_client, email=email, full_name=email)
                acc = await member_client.post(
                    "/api/v1/organizations/invites/accept",
                    json={"token": tok},
                )
                assert acc.status_code == 200, f"accept failed for {email}: {acc.text}"
                assert (
                    await member_client.get(
                        "/api/v1/audit/assistant/suggestions",
                        headers={"X-Organization-Id": org_a["id"]},
                    )
                ).status_code == 403
                assert (
                    await member_client.post(
                        "/api/v1/audit/assistant/query",
                        headers={"X-Organization-Id": org_a["id"]},
                        json={"question": "Show archived documents"},
                    )
                ).status_code == 403


async def test_external_ai_privacy_ollama_trust_and_zero_pii_stage2_payload(
    monkeypatch: pytest.MonkeyPatch,
    app_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Confirm cloud AI fails closed by default and Stage 2 sends zero PII when enabled."""
    base_cfg = get_test_settings()
    gemini_disabled_cfg = base_cfg.model_copy(
        update={
            "ai_provider": "gemini",
            "gemini_api_key": "fake-gemini-key-never-called",
            "audit_assistant_allow_external_ai": False,
        }
    )

    called = {"gemini": 0}

    async def _fail_if_called(self: Any, **_kw: Any) -> AIGenerationResult:
        called["gemini"] += 1
        raise AssertionError("Gemini must NEVER be called when external AI is disabled!")

    monkeypatch.setattr(GeminiAIProvider, "generate_json", _fail_if_called)

    app_disabled = create_app(gemini_disabled_cfg)
    async with (
        app_disabled.router.lifespan_context(app_disabled),
        AsyncClient(
            transport=ASGITransport(app=app_disabled),
            base_url="http://testserver",
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as ac,
    ):
        await _register_user(ac, email="priv-admin@acme.com", full_name="Privacy Admin")
        org = (await ac.post("/api/v1/organizations", json={"name": "Privacy Org"})).json()
        sugg = (
            await ac.get(
                "/api/v1/audit/assistant/suggestions",
                headers={"X-Organization-Id": org["id"]},
            )
        ).json()
        assert sugg["external_ai_enabled"] is False
        assert sugg["provider_mode"] == "local_deterministic"
        assert "fake-gemini-key" not in json.dumps(sugg)

        q = await ac.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org["id"]},
            json={"question": "Show the last 5 organization lifecycle events"},
        )
        assert q.status_code == 200
        assert q.json()["provider_metadata"]["external_ai_enabled"] is False
        assert called["gemini"] == 0

    # Now test AUDIT_ASSISTANT_ALLOW_EXTERNAL_AI=true with trusted Ollama & inspect Stage 2 prompt
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.29.0.10", 11434))
        ],
    )
    captured_prompts: list[str] = []

    async def _mock_ollama_generate(
        self: Any,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> AIGenerationResult:
        _ = json_schema
        captured_prompts.append(user_prompt)
        if "task:audit_intent" in system_prompt:
            data = {
                "intent_type": "query_events",
                "actions": ["document.archived"],
                "limit": 10,
                "sort_order": "desc",
            }
        else:
            data = {
                "summary": "Actor_1 archived Document_1.",
                "highlights": [
                    {
                        "text": "Actor_1 archived Document_1.",
                        "evidence_type": "event",
                        "event_aliases": ["EVT_1"],
                    }
                ],
            }
        return AIGenerationResult(
            data=data,
            raw_text=json.dumps(data),
            provider="ollama",
            model="qwen3:4b",
            prompt_tokens=10,
            completion_tokens=10,
            latency_ms=5,
        )

    monkeypatch.setattr(OllamaAIProvider, "generate_json", _mock_ollama_generate)

    trusted_ollama_cfg = base_cfg.model_copy(
        update={
            "ai_provider": "ollama",
            "ollama_base_url": "https://ollama.internal:11434",
            "audit_assistant_allow_external_ai": False,
            "audit_assistant_trusted_ollama_hosts": ["ollama.internal"],
            "audit_assistant_trusted_ollama_cidrs": ["172.29.0.0/16"],
        }
    )
    app_ollama = create_app(trusted_ollama_cfg)
    async with (
        app_ollama.router.lifespan_context(app_ollama),
        AsyncClient(
            transport=ASGITransport(app=app_ollama),
            base_url="http://testserver",
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as ac,
    ):
        me = await _register_user(ac, email="pii-check@acme.com", full_name="Rahul PII Check")
        org = (await ac.post("/api/v1/organizations", json={"name": "Ollama Org"})).json()
        org_uuid = uuid.UUID(org["id"])
        doc_uuid = uuid.uuid4()
        ev_uuid = uuid.uuid4()

        async with app_session_factory() as db:
            await set_tenant_context(db, org_uuid)
            db.add(
                AuditEvent(
                    id=ev_uuid,
                    organization_id=org_uuid,
                    actor_user_id=uuid.UUID(me["user"]["id"]),
                    actor_name_snapshot="Rahul PII Check",
                    actor_email_snapshot="pii-check@acme.com",
                    action="document.archived",
                    resource_type="document",
                    resource_id=str(doc_uuid),
                    metadata_json={"filename": "confidential_board_pack.pdf"},
                )
            )
            await db.commit()

        captured_prompts.clear()
        res = await ac.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org["id"]},
            json={"question": "Show documents archived recently"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["provider_metadata"]["mode"] == "local_ollama"
        assert body["provider_metadata"]["external_ai_enabled"] is False
        assert body["explanation_source"] == "ai"
        assert "Rahul PII Check" in body["summary"]
        assert body["highlights"][0]["event_ids"] == [str(ev_uuid)]
        assert body["highlights"][0]["event_aliases"] == ["EVT_1"]

        assert len(captured_prompts) == 2
        stage2_prompt = captured_prompts[1]
        for forbidden in (
            str(ev_uuid),
            str(doc_uuid),
            str(org_uuid),
            "Rahul PII Check",
            "pii-check@acme.com",
            "confidential_board_pack.pdf",
        ):
            assert forbidden not in stage2_prompt
        assert "EVT_1" in stage2_prompt
        assert "Actor_1" in stage2_prompt


async def test_evidence_fabrication_fallback_stage1_503_rate_limit_and_no_results(
    monkeypatch: pytest.MonkeyPatch,
    app_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify Stage 1 503, fabricated EVT fallback, no-results, and 429 rate limiting."""
    base_cfg = get_test_settings()
    cloud_cfg = base_cfg.model_copy(
        update={
            "ai_provider": "gemini",
            "gemini_api_key": "test-gemini-key",
            "audit_assistant_allow_external_ai": True,
            "audit_assistant_rate_limit_max_requests": 4,
            "audit_assistant_rate_limit_window_seconds": 60,
        }
    )

    mode = {"behavior": "valid"}

    async def _gemini_mock(
        self: Any,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> AIGenerationResult:
        _ = (user_prompt, json_schema)
        if "task:audit_intent" in system_prompt:
            if mode["behavior"] == "stage1_bad_json":
                return AIGenerationResult(
                    data={"sql": "SELECT * FROM users", "organization_id": str(uuid.uuid4())},
                    raw_text="bad",
                    provider="gemini",
                    model="gemini-3.1-flash-lite",
                    prompt_tokens=1,
                    completion_tokens=1,
                    latency_ms=1,
                )
            if mode["behavior"] == "no_results":
                data = {
                    "intent_type": "query_events",
                    "actions": ["document.permanently_deleted"],
                    "limit": 10,
                }
            else:
                data = {"intent_type": "query_events", "actions": [], "limit": 20}
            return AIGenerationResult(
                data=data,
                raw_text=json.dumps(data),
                provider="gemini",
                model="gemini-3.1-flash-lite",
                prompt_tokens=5,
                completion_tokens=5,
                latency_ms=5,
            )

        # Stage 2 behaviors
        if mode["behavior"] == "fabricated_all":
            s2_data = {
                "summary": "Invented summary",
                "highlights": [
                    {
                        "text": "Hallucinated event EVT_999.",
                        "evidence_type": "event",
                        "event_aliases": ["EVT_999"],
                    }
                ],
            }
            return AIGenerationResult(
                data=s2_data,
                raw_text=json.dumps(s2_data),
                provider="gemini",
                model="gemini-3.1-flash-lite",
                prompt_tokens=5,
                completion_tokens=5,
                latency_ms=5,
            )
        raise AssertionError("No valid mode matched")

    monkeypatch.setattr(GeminiAIProvider, "generate_json", _gemini_mock)

    app = create_app(cloud_cfg)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as ac,
    ):
        await _register_user(ac, email="err-admin@acme.com", full_name="Err Admin")
        org = (await ac.post("/api/v1/organizations", json={"name": "Error Handling Org"})).json()

        # 1. Stage 1 invalid JSON/intent fails closed with clean 503
        mode["behavior"] = "stage1_bad_json"
        r503 = await ac.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org["id"]},
            json={"question": "Show me recent events"},
        )
        assert r503.status_code == 503
        assert r503.json()["error"]["code"] == "ai_provider_unavailable"

        # 2. Fabricated all Stage 2 references triggers deterministic grounded fallback
        mode["behavior"] = "fabricated_all"
        r_fb = await ac.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org["id"]},
            json={"question": "Show me organization events"},
        )
        assert r_fb.status_code == 200
        fb_body = r_fb.json()
        assert fb_body["explanation_source"] == "deterministic_fallback"
        assert fb_body["provider_metadata"]["degraded"] is True
        assert fb_body["aggregates"]["total_matching"] >= 1
        assert len(fb_body["events"]) >= 1

        # 3. Zero matching records returns deterministic no_results without Stage 2 LLM call
        mode["behavior"] = "no_results"
        r_empty = await ac.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org["id"]},
            json={"question": "Show permanently deleted documents"},
        )
        assert r_empty.status_code == 200
        assert r_empty.json()["status"] == "no_results"
        assert r_empty.json()["events"] == []

        # 4. 4th request allowed (limit=4), 5th triggers 429 rate limit
        r_4 = await ac.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org["id"]},
            json={"question": "Show permanently deleted documents"},
        )
        assert r_4.status_code == 200
        r_429 = await ac.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org["id"]},
            json={"question": "Show permanently deleted documents"},
        )
        assert r_429.status_code == 429


async def test_self_referential_audit_exclusion_and_no_pii_stored(
    client: AsyncClient,
    app_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _register_user(client, email="selfref@acme.com", full_name="SelfRef Admin")
    org = (await client.post("/api/v1/organizations", json={"name": "SelfRef Org"})).json()
    org_uuid = uuid.UUID(org["id"])

    secret_question = "Show organization events for confidential_payroll_audit_xyz"
    r1 = await client.post(
        "/api/v1/audit/assistant/query",
        headers={"X-Organization-Id": org["id"]},
        json={"question": secret_question},
    )
    assert r1.status_code == 200

    # Run several ordinary assistant summary queries
    for _ in range(3):
        rx = await client.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org["id"]},
            json={"question": "Summarize top actors and action counts in the last 7 days"},
        )
        assert rx.status_code == 200
        body = rx.json()
        # Ordinary assistant totals/action_counts must NEVER include audit.assistant_queried
        assert all(
            a["action"] != "audit.assistant_queried" for a in body["aggregates"]["action_counts"]
        )
        assert all(ev["action"] != "audit.assistant_queried" for ev in body["events"])
        assert body["aggregates"]["total_matching"] == 1  # only organization.created!

    # Explicit Admin request for assistant usage shows all 4 audit.assistant_queried events
    explicit = await client.post(
        "/api/v1/audit/assistant/query",
        headers={"X-Organization-Id": org["id"]},
        json={"question": "Show AI audit assistant usage queries"},
    )
    assert explicit.status_code == 200
    exp_body = explicit.json()
    assert exp_body["applied_filters"]["include_assistant_usage"] is True
    assert exp_body["aggregates"]["total_matching"] == 4
    assert all(ev["action"] == "audit.assistant_queried" for ev in exp_body["events"])

    # Verify stored DB metadata contains ONLY non-PII keys and ZERO question text
    async with app_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        stored = (
            (
                await db.execute(
                    select(AuditEvent).where(
                        AuditEvent.organization_id == org_uuid,
                        AuditEvent.action == "audit.assistant_queried",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(stored) >= 4
        for row in stored:
            assert "confidential_payroll_audit_xyz" not in json.dumps(row.metadata_json)
            assert set(row.metadata_json.keys()) <= {
                "status",
                "result_count",
                "action_filter_count",
                "provider",
                "external_ai_used",
                "degraded",
            }

    # Raw Audit Log (/api/v1/audit/events) preserves visibility of audit.assistant_queried
    raw_log = await client.get(
        "/api/v1/audit/events",
        headers={"X-Organization-Id": org["id"]},
    )
    assert raw_log.status_code == 200
    assert any(ev["action"] == "audit.assistant_queried" for ev in raw_log.json()["items"])


async def test_lease_heartbeat_deactivation_barrier_cancellation_and_pool_release(
    monkeypatch: pytest.MonkeyPatch,
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    app_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _register_user(client, email="hb-admin@acme.com", full_name="Heartbeat Admin")
    org = (await client.post("/api/v1/organizations", json={"name": "Lease Barrier Org"})).json()
    org_uuid = uuid.UUID(org["id"])
    user_uuid = uuid.UUID((await client.get("/api/v1/auth/me")).json()["user"]["id"])

    async with admin_session_factory() as db:
        actor = (await db.execute(select(User).where(User.id == user_uuid))).scalar_one()

    # Use trusted local Ollama mock with asyncio.Event to test real DB pool checkout,
    # heartbeat renewal past TTL=1s, deactivation 409 blocking, cancellation, and stale generation!
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.29.0.20", 11434))
        ],
    )
    stage1_entered = asyncio.Event()
    allow_stage1_finish = asyncio.Event()

    async def _slow_generate(
        self: Any,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> AIGenerationResult:
        _ = (user_prompt, json_schema)
        if "task:audit_intent" in system_prompt:
            stage1_entered.set()
            await allow_stage1_finish.wait()
            data = {"intent_type": "query_events", "actions": [], "limit": 5}
        else:
            data = {
                "summary": "Organization created event.",
                "highlights": [
                    {
                        "text": "Verified org event.",
                        "evidence_type": "event",
                        "event_aliases": ["EVT_1"],
                    }
                ],
            }
        return AIGenerationResult(
            data=data,
            raw_text=json.dumps(data),
            provider="ollama",
            model="qwen3:4b",
            prompt_tokens=1,
            completion_tokens=1,
            latency_ms=1,
        )

    monkeypatch.setattr(OllamaAIProvider, "generate_json", _slow_generate)

    cfg = get_test_settings().model_copy(
        update={
            "ai_provider": "ollama",
            "ollama_base_url": "http://ollama.barrier:11434",
            "audit_assistant_trusted_ollama_hosts": ["ollama.barrier"],
            "audit_assistant_trusted_ollama_cidrs": ["172.29.0.0/16"],
            "audit_assistant_timeout_seconds": 15.0,
        }
    )

    from app.core.database import build_engine, build_session_factory

    engine = build_engine(DEFAULT_APP_URL, pool_size=2, max_overflow=0)
    scoped_factory = build_session_factory(engine)
    try:
        # 1. Slow request holds ZERO DB pool connections while AI waits, renews lease > TTL=1s,
        #    and blocks org deactivation until it completes.
        query_task = asyncio.create_task(
            AuditAssistantService.answer_question(
                scoped_factory,
                organization_id=org_uuid,
                expected_generation=1,
                actor=actor,
                payload=AuditAssistantQueryRequest(question="Show recent events"),
                settings=cfg,
                lease_ttl_seconds=1,
            )
        )
        await stage1_entered.wait()
        assert engine.pool.checkedout() == 0  # Zero DB connections held across AI wait!

        await asyncio.sleep(1.35)  # Exceed initial 1s TTL -> heartbeat keeps lease alive!
        with pytest.raises(ConflictError) as deact_exc:
            await OrganizationService.deactivate_organization(
                scoped_factory,
                org_id=org_uuid,
                actor=actor,
                confirm_name=org["name"],
                confirm_slug=org["slug"],
                current_password="Password123!",
                reason="barrier check",
                drain_timeout_seconds=0.3,
            )
        assert deact_exc.value.code == "org_deactivation_draining"

        allow_stage1_finish.set()
        final_res = await query_task
        assert final_res.status == "answered"

        # Wait briefly and verify lease was released cleanly
        async with app_session_factory() as db:
            await set_tenant_context(db, org_uuid)
            remaining = (
                (
                    await db.execute(
                        select(OrganizationExecutionLease).where(
                            OrganizationExecutionLease.organization_id == org_uuid
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert remaining == []

        # TX-A bumped generation to 2 and status='deactivating'.
        # Verify stale expected_generation=1 is rejected immediately now!
        with pytest.raises(ConflictError, match="lifecycle state"):
            await AuditAssistantService.answer_question(
                scoped_factory,
                organization_id=org_uuid,
                expected_generation=1,
                actor=actor,
                payload=AuditAssistantQueryRequest(question="Show recent events"),
                settings=cfg,
            )

        # Finish draining & restore to generation=3
        async with admin_session_factory() as adb:
            await adb.execute(
                text(
                    "UPDATE public.organizations "
                    "SET lifecycle_status='active', deactivated_at=NULL, "
                    "deactivation_requested_at=NULL, lifecycle_generation=3 "
                    "WHERE id = :oid"
                ),
                {"oid": org_uuid},
            )
            await adb.commit()

        # 2. Client cancellation releases lease cleanly in finally
        stage1_entered.clear()
        allow_stage1_finish.clear()
        cancel_task = asyncio.create_task(
            AuditAssistantService.answer_question(
                scoped_factory,
                organization_id=org_uuid,
                expected_generation=3,
                actor=actor,
                payload=AuditAssistantQueryRequest(question="Show recent events"),
                settings=cfg,
                lease_ttl_seconds=1,
            )
        )
        await stage1_entered.wait()
        cancel_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancel_task

        async with app_session_factory() as db:
            await set_tenant_context(db, org_uuid)
            left_after_cancel = (
                (
                    await db.execute(
                        select(OrganizationExecutionLease).where(
                            OrganizationExecutionLease.organization_id == org_uuid
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert left_after_cancel == []

        # 3. Lease loss (row deleted mid-flight) cancels consumer_task with ConflictError
        stage1_entered.clear()
        allow_stage1_finish.clear()
        lost_task = asyncio.create_task(
            AuditAssistantService.answer_question(
                scoped_factory,
                organization_id=org_uuid,
                expected_generation=3,
                actor=actor,
                payload=AuditAssistantQueryRequest(question="Show recent events"),
                settings=cfg,
                lease_ttl_seconds=1,
            )
        )
        await stage1_entered.wait()
        async with admin_session_factory() as adb:
            await adb.execute(
                text(
                    "DELETE FROM public.organization_execution_leases WHERE organization_id = :oid"
                ),
                {"oid": org_uuid},
            )
            await adb.commit()

        with pytest.raises(ConflictError) as lost_exc:
            await lost_task
        assert lost_exc.value.code == "org_lifecycle_conflict"
    finally:
        await engine.dispose()


async def test_adversarial_shielded_cleanup_repeated_cancel_heartbeat_error_and_stage2_cancel(
    client: AsyncClient,
    app_session_factory: async_sessionmaker[AsyncSession],
    admin_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.audit.assistant as assistant_mod
    from app.ai.providers import AIGenerationResult
    from app.audit.schemas import AuditAssistantQueryRequest
    from app.auth.models import User
    from app.core.database import build_engine, build_session_factory
    from app.core.exceptions import ConflictError
    from app.organizations.models import OrganizationExecutionLease

    org_a, _org_b, _rev, _vw, _doc_a, _doc_b = await _seed_org_roles_and_events(
        client, app_session_factory
    )
    org_uuid = uuid.UUID(org_a["id"])
    async with app_session_factory() as db:
        actor = (
            await db.execute(select(User).where(User.email == "admin-asst@acme.com"))
        ).scalar_one()

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.29.0.20", 11434))
        ],
    )
    stage2_entered = asyncio.Event()
    release_started = asyncio.Event()
    release_completed = asyncio.Event()
    orig_release = assistant_mod.release_execution_lease

    class FakeStage2CancelProvider:
        provider_name = "ollama"
        model_name = "llama3.1:8b"

        async def generate_json(
            self, *, system_prompt: str, user_prompt: str, json_schema: dict[str, Any] | None = None
        ) -> AIGenerationResult:
            _ = user_prompt, json_schema
            if "task:audit_intent" in system_prompt:
                data: dict[str, Any] = {
                    "intent_type": "query_events",
                    "actions": ["document.archived"],
                }
                return AIGenerationResult(
                    data=data,
                    raw_text=json.dumps(data),
                    provider=self.provider_name,
                    model=self.model_name,
                    prompt_tokens=1,
                    completion_tokens=1,
                    latency_ms=1,
                )
            stage2_entered.set()
            await asyncio.sleep(10)
            unreachable = {"summary": "unreachable", "highlights": []}
            return AIGenerationResult(
                data=unreachable,
                raw_text=json.dumps(unreachable),
                provider=self.provider_name,
                model=self.model_name,
                prompt_tokens=1,
                completion_tokens=1,
                latency_ms=1,
            )

    async def tracked_release(
        sf: async_sessionmaker[AsyncSession],
        *,
        organization_id: uuid.UUID,
        lease_id: uuid.UUID,
    ) -> None:
        release_started.set()
        await asyncio.sleep(0.08)
        await orig_release(sf, organization_id=organization_id, lease_id=lease_id)
        release_completed.set()

    monkeypatch.setattr(assistant_mod, "OllamaAIProvider", lambda **_kw: FakeStage2CancelProvider())
    monkeypatch.setattr(assistant_mod, "release_execution_lease", tracked_release)

    cfg = get_test_settings().model_copy(
        update={
            "ai_provider": "ollama",
            "ollama_base_url": "http://ollama.barrier:11434",
            "audit_assistant_trusted_ollama_hosts": ["ollama.barrier"],
            "audit_assistant_trusted_ollama_cidrs": ["172.29.0.0/16"],
            "audit_assistant_timeout_seconds": 15.0,
        }
    )

    engine = build_engine(DEFAULT_APP_URL, pool_size=2, max_overflow=0)
    scoped_factory = build_session_factory(engine)
    try:
        # 1. Cancel during Stage 2 and send repeated cancellations during cleanup.
        #    answer_question MUST wait until release_completed is set and lease row is gone.
        req_task = asyncio.create_task(
            AuditAssistantService.answer_question(
                scoped_factory,
                organization_id=org_uuid,
                expected_generation=1,
                actor=actor,
                payload=AuditAssistantQueryRequest(question="Show archived documents"),
                settings=cfg,
                lease_ttl_seconds=1,
            )
        )
        await stage2_entered.wait()
        assert engine.pool.checkedout() == 0
        req_task.cancel()
        await release_started.wait()
        # Repeated cancellations while finally/cleanup is actively freeing the lease
        req_task.cancel()
        await asyncio.sleep(0.01)
        req_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await req_task
        assert release_completed.is_set() is True

        async with app_session_factory() as db:
            await set_tenant_context(db, org_uuid)
            left = (
                (
                    await db.execute(
                        select(OrganizationExecutionLease).where(
                            OrganizationExecutionLease.organization_id == org_uuid
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert left == []

        # 2. Heartbeat exception during Stage 2 fails closed (cancels consumer with ConflictError)
        stage2_entered.clear()
        release_started.clear()
        release_completed.clear()
        orig_extend = assistant_mod.extend_execution_lease

        async def broken_extend(*_a: Any, **_kw: Any) -> bool:
            raise RuntimeError("simulated transient DB pool failure")

        monkeypatch.setattr(assistant_mod, "extend_execution_lease", broken_extend)
        hb_err_task = asyncio.create_task(
            AuditAssistantService.answer_question(
                scoped_factory,
                organization_id=org_uuid,
                expected_generation=1,
                actor=actor,
                payload=AuditAssistantQueryRequest(question="Show archived documents"),
                settings=cfg,
                lease_ttl_seconds=1,
            )
        )
        await stage2_entered.wait()
        with pytest.raises(ConflictError) as hb_exc:
            await hb_err_task
        assert hb_exc.value.code == "org_lifecycle_conflict"
        assert release_completed.is_set() is True

        # 3. Deactivation before needs_clarification audit write cleanly maps to ConflictError (409)
        monkeypatch.setattr(assistant_mod, "extend_execution_lease", orig_extend)
        clar_entered = asyncio.Event()
        allow_clar = asyncio.Event()

        class DelayedClarificationProvider:
            provider_name = "ollama"
            model_name = "llama3.1:8b"

            async def generate_json(
                self,
                *,
                system_prompt: str,
                user_prompt: str,
                json_schema: dict[str, Any] | None = None,
            ) -> AIGenerationResult:
                _ = system_prompt, user_prompt, json_schema
                clar_entered.set()
                await allow_clar.wait()
                data = {
                    "intent_type": "needs_clarification",
                    "clarification_reason": "Specify actor or document.",
                }
                return AIGenerationResult(
                    data=data,
                    raw_text=json.dumps(data),
                    provider=self.provider_name,
                    model=self.model_name,
                    prompt_tokens=1,
                    completion_tokens=1,
                    latency_ms=1,
                )

        monkeypatch.setattr(
            assistant_mod, "OllamaAIProvider", lambda **_kw: DelayedClarificationProvider()
        )
        clar_task = asyncio.create_task(
            AuditAssistantService.answer_question(
                scoped_factory,
                organization_id=org_uuid,
                expected_generation=1,
                actor=actor,
                payload=AuditAssistantQueryRequest(question="What happened?"),
                settings=cfg,
                lease_ttl_seconds=5,
            )
        )
        await clar_entered.wait()
        async with admin_session_factory() as adb:
            await adb.execute(
                text(
                    "UPDATE public.organizations "
                    "SET lifecycle_status='deactivated', deactivated_at=now(), "
                    "lifecycle_generation=2 "
                    "WHERE id = :oid"
                ),
                {"oid": org_uuid},
            )
            await adb.commit()
        allow_clar.set()
        with pytest.raises(ConflictError) as clar_exc:
            await clar_task
        assert clar_exc.value.code == "org_lifecycle_conflict"
    finally:
        await engine.dispose()


async def test_adversarial_concurrent_rate_limit_scoping_evidence_guards_and_stage1_no_db_query(
    client: AsyncClient,
    app_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.audit.assistant as assistant_mod
    from app.ai.providers import AIGenerationResult, AIProviderError
    from app.audit.router import audit_assistant_rate_limiter
    from app.audit.service import AuditService

    org_a, org_b, _rev, _vw, _doc_a, _doc_b = await _seed_org_roles_and_events(
        client, app_session_factory
    )
    audit_assistant_rate_limiter.reset()

    # 1. Concurrent bursts: 20 simultaneous calls in Org A allow exact 15 and reject 5 with 429
    concurrent_resps = await asyncio.gather(
        *[
            client.post(
                "/api/v1/audit/assistant/query",
                headers={"X-Organization-Id": org_a["id"]},
                json={"question": "Show archived documents"},
            )
            for _ in range(20)
        ]
    )
    statuses = [r.status_code for r in concurrent_resps]
    assert statuses.count(200) == 15
    assert statuses.count(429) == 5

    # 2. Quota is keyed by BOTH organization and user: same user in Org B still succeeds
    org_b_resp = await client.post(
        "/api/v1/audit/assistant/query",
        headers={"X-Organization-Id": org_b["id"]},
        json={"question": "Show archived documents"},
    )
    assert org_b_resp.status_code == 200

    # 3. Empty highlights=[] cannot pass Stage 2 as "ai"
    audit_assistant_rate_limiter.reset()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.29.0.20", 11434))
        ],
    )
    app_inst = create_app(
        get_test_settings().model_copy(
            update={
                "ai_provider": "ollama",
                "ollama_base_url": "http://ollama.empty-hi:11434",
                "audit_assistant_trusted_ollama_hosts": ["ollama.empty-hi"],
                "audit_assistant_trusted_ollama_cidrs": ["172.29.0.0/16"],
            }
        )
    )

    class EmptyHighlightsProvider:
        provider_name = "ollama"
        model_name = "llama3.1:8b"

        async def generate_json(
            self, *, system_prompt: str, user_prompt: str, json_schema: dict[str, Any] | None = None
        ) -> AIGenerationResult:
            _ = user_prompt, json_schema
            if "task:audit_intent" in system_prompt:
                data: dict[str, Any] = {
                    "intent_type": "query_events",
                    "actions": ["document.archived"],
                }
                return AIGenerationResult(
                    data=data,
                    raw_text=json.dumps(data),
                    provider=self.provider_name,
                    model=self.model_name,
                    prompt_tokens=1,
                    completion_tokens=1,
                    latency_ms=1,
                )
            bad_summary = {"summary": "Ungrounded claim without citations.", "highlights": []}
            return AIGenerationResult(
                data=bad_summary,
                raw_text=json.dumps(bad_summary),
                provider=self.provider_name,
                model=self.model_name,
                prompt_tokens=1,
                completion_tokens=1,
                latency_ms=1,
            )

    monkeypatch.setattr(assistant_mod, "OllamaAIProvider", lambda **_kw: EmptyHighlightsProvider())
    async with (
        app_inst.router.lifespan_context(app_inst),
        AsyncClient(
            transport=ASGITransport(app=app_inst),
            base_url="http://testserver",
            cookies=dict(client.cookies),
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as ollama_client,
    ):
        fb_res = await ollama_client.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org_a["id"]},
            json={"question": "Show archived documents"},
        )
        assert fb_res.status_code == 200
        fb_body = fb_res.json()
        assert fb_body["explanation_source"] == "deterministic_fallback"
        assert fb_body["provider_metadata"]["degraded"] is True
        assert len(fb_body["highlights"]) >= 1

        # 4. Stage 1 failure never executes AuditService audit queries
        db_queries_called = 0
        orig_query = AuditService.query_enriched_events

        async def spy_query(*args: Any, **kwargs: Any) -> Any:
            nonlocal db_queries_called
            db_queries_called += 1
            return await orig_query(*args, **kwargs)

        monkeypatch.setattr(AuditService, "query_enriched_events", spy_query)

        class FailingStage1Provider:
            provider_name = "ollama"
            model_name = "llama3.1:8b"

            async def generate_json(
                self,
                *,
                system_prompt: str,
                user_prompt: str,
                json_schema: dict[str, Any] | None = None,
            ) -> AIGenerationResult:
                _ = system_prompt, user_prompt, json_schema
                raise AIProviderError("Stage 1 failed")

        monkeypatch.setattr(
            assistant_mod, "OllamaAIProvider", lambda **_kw: FailingStage1Provider()
        )
        s1_fail = await ollama_client.post(
            "/api/v1/audit/assistant/query",
            headers={"X-Organization-Id": org_a["id"]},
            json={"question": "Show archived documents"},
        )
        assert s1_fail.status_code == 503
        assert db_queries_called == 0

    # 5. Bogus period_comparison aggregate_key is rejected; only "comparison_counts"/None allowed
    from app.ai.providers import AIProviderError as _AIProviderError
    from app.audit.assistant import (
        aggregates_from_dict,
        build_pseudonymized_digest,
        verify_and_hydrate_explanation,
    )
    from app.audit.schemas import AuditEventResponse, AuditExplanationDraft, AuditHighlightDraft

    ev_sample = AuditEventResponse(
        id=uuid.uuid4(),
        organization_id=uuid.UUID(org_a["id"]),
        actor_user_id=None,
        actor_name="System Worker",
        actor_email=None,
        action="document.archived",
        summary="Archived doc",
        resource_type="document",
        resource_id=None,
        metadata_json={},
        created_at=datetime.now(UTC),
    )
    comp_aggs = aggregates_from_dict(
        {
            "total": 1,
            "action_counts": [{"action": "document.archived", "count": 1}],
            "top_actors": [],
        },
        returned_count=1,
        comparison_total=3,
    )
    comp_ctx = build_pseudonymized_digest([ev_sample], comp_aggs)
    bogus_comp = AuditExplanationDraft(
        summary="Period changed.",
        highlights=[
            AuditHighlightDraft(
                text="Fake metric change.",
                evidence_type="period_comparison",
                aggregate_key="revenue_forecast",
            )
        ],
    )
    with pytest.raises(_AIProviderError):
        verify_and_hydrate_explanation(bogus_comp, ctx=comp_ctx, aggregates=comp_aggs)


class _SpyTrackedByteStream(httpx.AsyncByteStream):
    """Streaming byte source tracking chunks read and stream closure cleanly."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.chunks_yielded = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.chunks_yielded += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _make_provider_for_kind(
    kind: str,
    *,
    max_response_bytes: int = 256,
    timeout_seconds: float = 10.0,
    trust_env: bool = False,
) -> OllamaAIProvider | GeminiAIProvider | OpenAIProvider:
    if kind == "ollama":
        return OllamaAIProvider(
            base_url="http://127.0.0.1:11434",
            chat_model="qwen3:4b",
            embed_model="nomic-embed-text:latest",
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
        )
    if kind == "gemini":
        return GeminiAIProvider(
            api_key="dummy-gem-key",
            chat_model="gemini-3.1-flash-lite",
            timeout_seconds=timeout_seconds,
            trust_env=trust_env,
            max_response_bytes=max_response_bytes,
        )
    return OpenAIProvider(
        api_key="dummy-oai-key",
        chat_model="gpt-4o-mini",
        timeout_seconds=timeout_seconds,
        trust_env=trust_env,
        max_response_bytes=max_response_bytes,
    )


def _valid_provider_json(kind: str) -> bytes:
    inner = json.dumps({"intent_type": "query_events"})
    if kind == "ollama":
        return json.dumps({"message": {"content": inner}, "prompt_eval_count": 3}).encode("utf-8")
    if kind == "gemini":
        return json.dumps(
            {
                "candidates": [{"content": {"parts": [{"text": inner}]}}],
                "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 2},
            }
        ).encode("utf-8")
    return json.dumps(
        {
            "choices": [{"message": {"content": inner}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        }
    ).encode("utf-8")


@pytest.mark.parametrize("kind", ["ollama", "gemini", "openai"])
async def test_ai_providers_bounded_json_responses_and_cleanup(
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 256 KiB default + streaming response caps, gzip bombs, errors & stream close."""
    assert DEFAULT_MAX_AI_JSON_RESPONSE_BYTES == 262_144

    # Track the latest constructed AsyncClient & stream spy
    state: dict[str, Any] = {"spy": None}
    real_async_client = httpx.AsyncClient

    def _patch_transport(transport: httpx.AsyncBaseTransport) -> None:
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda *args, **kwargs: real_async_client(*args, **{**kwargs, "transport": transport}),
        )

    # 1. Valid JSON identity response succeeds cleanly across both streaming & ByteStream responses
    valid_bytes = _valid_provider_json(kind)
    seen_accept_encodings: list[str | None] = []

    def _ok_stream_identity_handler(req: httpx.Request) -> httpx.Response:
        seen_accept_encodings.append(req.headers.get("accept-encoding"))
        spy = _SpyTrackedByteStream([valid_bytes])
        state["spy"] = spy
        return httpx.Response(
            200,
            headers={"Content-Encoding": "identity"},
            stream=spy,
        )

    _patch_transport(httpx.MockTransport(_ok_stream_identity_handler))
    provider = _make_provider_for_kind(kind, max_response_bytes=4096)
    ok_res = await provider.generate_json(system_prompt="sys", user_prompt="usr")
    assert ok_res.data == {"intent_type": "query_events"}
    assert seen_accept_encodings == ["identity"]
    assert state["spy"].closed is True

    _patch_transport(httpx.MockTransport(lambda _req: httpx.Response(200, content=valid_bytes)))
    ok_mem_res = await provider.generate_json(system_prompt="sys", user_prompt="usr")
    assert ok_mem_res.data == {"intent_type": "query_events"}

    # 2. Oversized Content-Length rejects upfront without consuming stream chunks & closes stream
    def _cl_handler(_req: httpx.Request) -> httpx.Response:
        spy = _SpyTrackedByteStream([b'{"a":', b'"huge"}'])
        state["spy"] = spy
        return httpx.Response(200, headers={"Content-Length": "999999"}, stream=spy)

    _patch_transport(httpx.MockTransport(_cl_handler))
    small_cap = _make_provider_for_kind(kind, max_response_bytes=256)
    with pytest.raises(AIProviderError, match="Content-Length exceeded maximum allowed 256 bytes"):
        await small_cap.generate_json(system_prompt="sys", user_prompt="usr")
    assert state["spy"].chunks_yielded == 0
    assert state["spy"].closed is True

    # 2b. Malformed or negative Content-Length rejected upfront with 0 chunks read & stream closed
    for bad_cl in ("not-an-integer", "-5"):

        def _bad_cl_handler(_req: httpx.Request, cl: str = bad_cl) -> httpx.Response:
            spy = _SpyTrackedByteStream([b'{"a":1}'])
            state["spy"] = spy
            return httpx.Response(200, headers={"Content-Length": cl}, stream=spy)

        _patch_transport(httpx.MockTransport(_bad_cl_handler))
        with pytest.raises(AIProviderError, match="Content-Length"):
            await small_cap.generate_json(system_prompt="sys", user_prompt="usr")
        assert state["spy"].chunks_yielded == 0
        assert state["spy"].closed is True

    # 3. Missing Content-Length + chunked stream exceeding limit stops mid-stream & closes stream
    def _chunked_over_handler(_req: httpx.Request) -> httpx.Response:
        chunks = [b"a" * 100, b"b" * 100, b"c" * 100, b"SECRET_TAIL_NEVER_READ"]
        spy = _SpyTrackedByteStream(chunks)
        state["spy"] = spy
        return httpx.Response(200, stream=spy)

    _patch_transport(httpx.MockTransport(_chunked_over_handler))
    with pytest.raises(AIProviderError, match="exceeded maximum allowed 256 bytes") as exc_info:
        await small_cap.generate_json(system_prompt="sys", user_prompt="usr")
    assert "SECRET_TAIL_NEVER_READ" not in str(exc_info.value)
    assert state["spy"].chunks_yielded == 3
    assert state["spy"].closed is True

    # 4a. Misleading small Content-Length (16 bytes declared, 400 bytes streamed) still caught
    def _misleading_cl_handler(_req: httpx.Request) -> httpx.Response:
        spy = _SpyTrackedByteStream([b"x" * 150, b"y" * 150])
        state["spy"] = spy
        return httpx.Response(200, headers={"Content-Length": "16"}, stream=spy)

    _patch_transport(httpx.MockTransport(_misleading_cl_handler))
    with pytest.raises(AIProviderError, match="exceeded maximum allowed 256 bytes"):
        await small_cap.generate_json(system_prompt="sys", user_prompt="usr")
    assert state["spy"].closed is True

    # 4b. Unexpected Content-Encoding (gzip/br/zstd) rejected upfront before reading/decompressing
    bomb_plain = json.dumps({"pad": "Z" * 4096}).encode("utf-8")
    bomb_gz = gzip.compress(bomb_plain)
    assert len(bomb_gz) < 256
    for enc, payload_bytes in (
        ("gzip", bomb_gz),
        ("br", b"\xce\x80\x00\x00"),
        ("zstd", b"\x28\xb5\x2f\xfd"),
    ):

        def _encoded_handler(
            _req: httpx.Request, enc_hdr: str = enc, data: bytes = payload_bytes
        ) -> httpx.Response:
            spy = _SpyTrackedByteStream([data])
            state["spy"] = spy
            return httpx.Response(
                200,
                headers={"Content-Encoding": enc_hdr, "Content-Length": str(len(data))},
                stream=spy,
            )

        _patch_transport(httpx.MockTransport(_encoded_handler))
        with pytest.raises(AIProviderError, match="unsupported Content-Encoding"):
            await small_cap.generate_json(system_prompt="sys", user_prompt="usr")
        assert state["spy"].chunks_yielded == 0
        assert state["spy"].closed is True

    # 5. Oversized error response (>= 400) rejects cleanly without buffering/leaking body
    def _oversized_err_handler(_req: httpx.Request) -> httpx.Response:
        spy = _SpyTrackedByteStream([b"ERR_SECRET_" + b"X" * 300])
        state["spy"] = spy
        return httpx.Response(502, stream=spy)

    _patch_transport(httpx.MockTransport(_oversized_err_handler))
    with pytest.raises(AIProviderError, match="exceeded maximum allowed 256 bytes") as err_exc:
        await small_cap.generate_json(system_prompt="sys", user_prompt="usr")
    assert "ERR_SECRET_" not in str(err_exc.value)
    assert state["spy"].closed is True

    # 6. Malformed JSON, non-object JSON, and invalid schema raise AIProviderError & close stream
    for bad_body in (b"<html>502 Bad Gateway</html>", b'["not-an-object"]', b'{"unexpected": 1}'):

        def _bad_stream_handler(_req: httpx.Request, b: bytes = bad_body) -> httpx.Response:
            spy = _SpyTrackedByteStream([b])
            state["spy"] = spy
            return httpx.Response(200, stream=spy)

        _patch_transport(httpx.MockTransport(_bad_stream_handler))
        with pytest.raises(AIProviderError):
            await provider.generate_json(system_prompt="sys", user_prompt="usr")
        assert state["spy"].closed is True

    # 6b. Small HTTP error response rejects with AIProviderError & closes stream
    def _small_err_handler(_req: httpx.Request) -> httpx.Response:
        spy = _SpyTrackedByteStream([b'{"error":"rate limited"}'])
        state["spy"] = spy
        return httpx.Response(429, stream=spy)

    _patch_transport(httpx.MockTransport(_small_err_handler))
    with pytest.raises(AIProviderError, match="error 429"):
        await provider.generate_json(system_prompt="sys", user_prompt="usr")
    assert state["spy"].closed is True

    # 7. HTTP connection failures, read timeouts & mid-stream timeouts propagate and close stream
    def _conn_err(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    _patch_transport(httpx.MockTransport(_conn_err))
    with pytest.raises(httpx.ConnectError):
        await provider.generate_json(system_prompt="sys", user_prompt="usr")

    def _timeout_err(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    _patch_transport(httpx.MockTransport(_timeout_err))
    with pytest.raises(httpx.ReadTimeout):
        await provider.generate_json(system_prompt="sys", user_prompt="usr")

    class _MidTimeoutStream(_SpyTrackedByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            self.chunks_yielded += 1
            yield b'{"partial":'
            raise httpx.ReadTimeout("stream stalled")

    def _mid_timeout_handler(_req: httpx.Request) -> httpx.Response:
        spy = _MidTimeoutStream([])
        state["spy"] = spy
        return httpx.Response(200, stream=spy)

    _patch_transport(httpx.MockTransport(_mid_timeout_handler))
    with pytest.raises(httpx.ReadTimeout):
        await provider.generate_json(system_prompt="sys", user_prompt="usr")
    assert state["spy"].closed is True


async def test_assistant_suggestions_zero_dns_and_async_bounded_dns_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify /suggestions never resolves DNS, slow DNS won't block asyncio loop, and caps apply."""
    base_cfg = get_test_settings()
    dns_calls: list[str] = []

    def _fail_dns(*args: Any, **_kwargs: Any) -> list[Any]:
        dns_calls.append(str(args[0]))
        raise AssertionError("GET /assistant/suggestions must NEVER trigger DNS resolution!")

    monkeypatch.setattr(socket, "getaddrinfo", _fail_dns)

    # 1. Domain hostname trusted candidate -> local_ollama without DNS
    trusted_cfg = base_cfg.model_copy(
        update={
            "ai_provider": "ollama",
            "ollama_base_url": "https://ollama.internal:11434",
            "audit_assistant_allow_external_ai": False,
            "audit_assistant_trusted_ollama_hosts": ["ollama.internal"],
            "audit_assistant_trusted_ollama_cidrs": ["172.29.0.0/16"],
        }
    )
    desc_trusted = describe_assistant_provider(trusted_cfg)
    assert desc_trusted.mode == "local_ollama"
    assert desc_trusted.external_ai_enabled is False
    assert desc_trusted.provider_name == "ollama"

    # Domain hostname without CIDR trust & external disabled -> local_deterministic without DNS
    blocked_cfg = base_cfg.model_copy(
        update={
            "ai_provider": "ollama",
            "ollama_base_url": "https://untrusted-ollama.example.com:11434",
            "audit_assistant_allow_external_ai": False,
        }
    )
    desc_blocked = describe_assistant_provider(blocked_cfg)
    assert desc_blocked.mode == "local_deterministic"
    assert desc_blocked.external_ai_enabled is False

    # HTTP integration check on GET /api/v1/audit/assistant/suggestions
    app = create_app(trusted_cfg)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as ac,
    ):
        await _register_user(ac, email="nodns-admin@acme.com", full_name="NoDNS Admin")
        org = (await ac.post("/api/v1/organizations", json={"name": "NoDNS Org"})).json()
        sugg = await ac.get(
            "/api/v1/audit/assistant/suggestions",
            headers={"X-Organization-Id": org["id"]},
        )
        assert sugg.status_code == 200
        assert sugg.json()["provider_mode"] == "local_ollama"
        assert dns_calls == []

        # 2. Slow DNS lookup (resolver thread) must NOT block unrelated GET /health requests
        slow_release = threading.Event()
        slow_entered = threading.Event()

        def _slow_dns(host: str, port: int, **_kw: Any) -> list[Any]:
            slow_entered.set()
            slow_release.wait(timeout=3.0)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.29.0.10", port))]

        monkeypatch.setattr(socket, "getaddrinfo", _slow_dns)

        dns_task = asyncio.create_task(
            validate_and_classify_ollama_endpoint_async(
                "https://ollama.internal:11434",
                trusted_hosts=["ollama.internal"],
                trusted_cidrs=["172.29.0.0/16"],
                dns_timeout_seconds=2.0,
                dns_max_concurrency=4,
            )
        )
        # Wait briefly until worker thread is blocked in getaddrinfo
        while not slow_entered.is_set():
            await asyncio.sleep(0.01)

        t0 = time.perf_counter()
        health_res = await ac.get("/health")
        health_elapsed = time.perf_counter() - t0
        assert health_res.status_code == 200
        assert health_elapsed < 0.25

        slow_release.set()
        trust = await dns_task
        assert trust.pinned_ip == "172.29.0.10"
        assert trust.is_local_trusted is True

    # 3. DNS timeout produces fail-closed local_deterministic (never falls back to unpinned host)
    stuck_gate = threading.Event()

    def _stuck_dns(host: str, port: int, **_kw: Any) -> list[Any]:
        stuck_gate.wait(timeout=3.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.29.0.10", port))]

    monkeypatch.setattr(socket, "getaddrinfo", _stuck_dns)

    timeout_cfg = trusted_cfg.model_copy(
        update={
            "audit_assistant_dns_timeout_seconds": 0.08,
            "audit_assistant_dns_max_concurrency": 2,
        }
    )
    timed_out_decision = await resolve_assistant_provider_async(timeout_cfg)
    assert timed_out_decision.mode == "local_deterministic"
    assert timed_out_decision.provider_name == "deterministic"
    assert timed_out_decision.external_ai_enabled is False
    assert "timed out" in (timed_out_decision.blocked_reason or "")

    # 4. Bounded concurrency rejects 3rd request immediately while 2 hung threads hold slots
    second_decision = await resolve_assistant_provider_async(timeout_cfg)
    assert second_decision.mode == "local_deterministic"

    t_cap = time.perf_counter()
    with pytest.raises(AuditAssistantPrivacyError, match="capacity exceeded"):
        await validate_and_classify_ollama_endpoint_async(
            "https://ollama.internal:11434",
            trusted_hosts=["ollama.internal"],
            trusted_cidrs=["172.29.0.0/16"],
            dns_timeout_seconds=2.0,
            dns_max_concurrency=2,
        )
    assert (time.perf_counter() - t_cap) < 0.05

    # Unblock hung threads and verify DNS slots recover cleanly
    stuck_gate.set()
    for _ in range(50):
        await asyncio.sleep(0.02)
        try:
            recovered = await validate_and_classify_ollama_endpoint_async(
                "https://ollama.internal:11434",
                trusted_hosts=["ollama.internal"],
                trusted_cidrs=["172.29.0.0/16"],
                dns_timeout_seconds=1.0,
                dns_max_concurrency=2,
            )
            assert recovered.pinned_ip == "172.29.0.10"
            break
        except AuditAssistantPrivacyError:
            continue
    else:
        raise AssertionError("DNS concurrency slots did not recover after threads finished.")

    # 5. Thread-start failure (RuntimeError) & shutdown flag fail closed without slot leak
    import app.audit.assistant as assistant_mod

    def _fail_thread_start(self: threading.Thread) -> None:
        raise RuntimeError("cannot start resolver thread")

    monkeypatch.setattr(threading.Thread, "start", _fail_thread_start)
    assert assistant_mod._dns_inflight_threads == 0
    with pytest.raises(AuditAssistantPrivacyError, match="resolver unavailable"):
        await validate_and_classify_ollama_endpoint_async(
            "https://ollama.internal:11434",
            trusted_hosts=["ollama.internal"],
            trusted_cidrs=["172.29.0.0/16"],
        )
    assert assistant_mod._dns_inflight_threads == 0
    monkeypatch.undo()

    # 6. Explicit shutdown_dns_resolver() causes fail-closed rejection cleanly
    try:
        assistant_mod.shutdown_dns_resolver()
        with pytest.raises(AuditAssistantPrivacyError, match="shut down"):
            await validate_and_classify_ollama_endpoint_async(
                "https://ollama.internal:11434",
                trusted_hosts=["ollama.internal"],
                trusted_cidrs=["172.29.0.0/16"],
            )
        assert assistant_mod._dns_inflight_threads == 0
    finally:
        with assistant_mod._DNS_SLOT_LOCK:
            assistant_mod._dns_resolver_shutdown = False

    # 7. Validate Settings bounds for response size, DNS timeout, and DNS concurrency
    from pydantic import ValidationError as PydanticValidationError

    from app.core.config import Settings

    for bad_kw in (
        {"ai_json_max_response_bytes": 512},
        {"ai_json_max_response_bytes": 20_000_000},
        {"audit_assistant_dns_timeout_seconds": 0.0},
        {"audit_assistant_dns_max_concurrency": 0},
    ):
        with pytest.raises(PydanticValidationError):
            Settings(secret_key="test-secret-key-at-least-thirty-two-chars-long", **bad_kw)


def test_blocked_dns_resolver_allows_bounded_process_shutdown() -> None:
    """Verify Python exits within bounded time even when getaddrinfo() is blocked for 30s."""
    backend_dir = Path(__file__).resolve().parent.parent
    script = """
import asyncio, os, socket, sys, time
os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-thirty-two-chars-long")
from app.audit.assistant import resolve_assistant_provider_async, shutdown_dns_resolver
from app.core.config import Settings

def _blocked_getaddrinfo(*_args, **_kwargs):
    time.sleep(30.0)
    return []

socket.getaddrinfo = _blocked_getaddrinfo

async def _main():
    cfg = Settings(
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        ai_provider="ollama",
        ollama_base_url="https://ollama.internal:11434",
        audit_assistant_allow_external_ai=False,
        audit_assistant_trusted_ollama_hosts=["ollama.internal"],
        audit_assistant_trusted_ollama_cidrs=["172.29.0.0/16"],
        audit_assistant_dns_timeout_seconds=0.1,
        audit_assistant_dns_max_concurrency=2,
    )
    decision = await resolve_assistant_provider_async(cfg)
    assert decision.mode == "local_deterministic", decision
    assert "timed out" in (decision.blocked_reason or "")
    shutdown_dns_resolver()

asyncio.run(_main())
"""
    t0 = time.perf_counter()
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        cwd=str(backend_dir),
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    elapsed = time.perf_counter() - t0
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    assert elapsed < 4.5


async def test_cloud_provider_timeout_and_proxy_trust_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify configured assistant timeout and explicit proxy trust for Gemini/OpenAI vs Ollama."""
    base_cfg = get_test_settings()
    captured_client_kwargs: list[dict[str, Any]] = []
    real_async_client = httpx.AsyncClient

    def _ok_transport(_request: httpx.Request) -> httpx.Response:
        inner = json.dumps({"intent_type": "query_events"})
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": inner}]}}],
                "choices": [{"message": {"content": inner}}],
                "message": {"content": inner},
            },
        )

    transport = httpx.MockTransport(_ok_transport)

    def _spy_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        captured_client_kwargs.append(dict(kwargs))
        return real_async_client(*args, **{**kwargs, "transport": transport})

    monkeypatch.setattr(httpx, "AsyncClient", _spy_async_client)

    for cloud_kind, key_field in (("gemini", "gemini_api_key"), ("openai", "openai_api_key")):
        for trust_env_flag in (True, False):
            captured_client_kwargs.clear()
            cfg = base_cfg.model_copy(
                update={
                    "ai_provider": cloud_kind,
                    key_field: "dummy-cloud-key",
                    "audit_assistant_allow_external_ai": True,
                    "audit_assistant_timeout_seconds": 75.0,
                    "ai_cloud_trust_env": trust_env_flag,
                    "ai_json_max_response_bytes": 16_384,
                }
            )
            decision = await resolve_assistant_provider_async(cfg)
            assert decision.mode == "external_cloud"
            res = await decision.provider.generate_json(system_prompt="sys", user_prompt="usr")
            assert res.data == {"intent_type": "query_events"}
            assert len(captured_client_kwargs) == 1
            kw = captured_client_kwargs[0]
            assert kw["timeout"] == 75.0
            assert kw["trust_env"] is trust_env_flag
            assert kw["follow_redirects"] is False

    # Verify Ollama pinned transport remains trust_env=False even when ai_cloud_trust_env=True
    captured_client_kwargs.clear()
    ollama_cfg = base_cfg.model_copy(
        update={
            "ai_provider": "ollama",
            "ollama_base_url": "http://127.0.0.1:11434",
            "audit_assistant_timeout_seconds": 33.0,
            "ai_cloud_trust_env": True,
        }
    )
    ollama_dec = await resolve_assistant_provider_async(ollama_cfg)
    assert ollama_dec.mode == "local_ollama"
    assert isinstance(ollama_dec.provider, OllamaAIProvider)
    assert ollama_dec.provider.timeout_seconds == 33.0
    async with ollama_dec.provider._build_client(33.0):
        pass
    assert len(captured_client_kwargs) == 1
    assert captured_client_kwargs[0]["trust_env"] is False
    assert captured_client_kwargs[0]["follow_redirects"] is False
    assert captured_client_kwargs[0]["timeout"] == 33.0
