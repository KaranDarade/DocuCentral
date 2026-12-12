"""Database + object-storage cross-reference inventory & recovery verification tool.

Usage:
    # Fast DB-to-storage key + size reconciliation
    uv run python -m app.storage.recovery

    # Full streaming SHA-256 checksum verification + orphan/missing check
    uv run python -m app.storage.recovery --verify-checksums
"""

import argparse
import asyncio
import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import build_engine, build_session_factory, set_tenant_context
from app.storage.backend import StorageBackend, get_storage_backend


@dataclass
class RecoveryAuditReport:
    checked_versions: int = 0
    checked_objects: int = 0
    missing_in_storage: list[str] = field(default_factory=list)
    orphaned_in_storage: list[str] = field(default_factory=list)
    size_mismatches: list[dict[str, Any]] = field(default_factory=list)
    checksum_mismatches: list[dict[str, Any]] = field(default_factory=list)
    checksum_verified_count: int = 0
    healthy: bool = True


async def verify_storage_and_db_consistency(
    db: AsyncSession,
    storage: StorageBackend,
    *,
    organization_id: UUID | None = None,
    verify_checksums: bool = False,
    prefix: str = "orgs/",
) -> RecoveryAuditReport:
    """Reconcile document_versions DB metadata against stored objects and SHA-256 digests."""
    report = RecoveryAuditReport()
    org_ids: list[UUID] = (
        [organization_id]
        if organization_id is not None
        else list(
            (await db.execute(text("SELECT id FROM public.organizations ORDER BY id")))
            .scalars()
            .all()
        )
    )

    versions: list[Any] = []
    active_intent_keys: set[str] = set()
    for org_id in org_ids:
        await set_tenant_context(db, org_id)
        params = {"org_id": org_id}
        org_versions = (
            (
                await db.execute(
                    text(
                        """
                        SELECT v.storage_key, v.size_bytes, v.content_sha256, d.deleted_at
                        FROM public.document_versions AS v
                        JOIN public.documents AS d ON d.id = v.document_id
                        WHERE d.organization_id = :org_id
                        """
                    ),
                    params,
                )
            )
            .mappings()
            .all()
        )
        versions.extend(org_versions)

        intent_res = await db.execute(
            text(
                """
                SELECT storage_key
                FROM public.upload_intents
                WHERE status IN ('staging', 'promoted', 'reconciling')
                  AND organization_id = :org_id
                """
            ),
            params,
        )
        intent_rows = intent_res.mappings().all()
        active_intent_keys.update(str(row["storage_key"]) for row in intent_rows)

    scan_prefix = f"orgs/{organization_id}/" if organization_id else prefix
    stored_by_key: dict[str, int] = {}
    async for entry in storage.iter_objects(prefix=scan_prefix):
        stored_by_key[entry.storage_key] = entry.size_bytes
    report.checked_objects = len(stored_by_key)

    referenced_keys: set[str] = set()
    for row in versions:
        key = str(row["storage_key"])
        referenced_keys.add(key)
        if row["deleted_at"] is not None and key not in stored_by_key:
            # Soft-deleted documents purged cleanly by retention are expected.
            continue
        report.checked_versions += 1
        stored_size = stored_by_key.get(key)
        if stored_size is None:
            report.missing_in_storage.append(key)
            continue
        expected_size = int(row["size_bytes"])
        if stored_size != expected_size:
            report.size_mismatches.append(
                {"storage_key": key, "expected_bytes": expected_size, "actual_bytes": stored_size}
            )
            continue
        if verify_checksums:
            hasher = hashlib.sha256()
            async for chunk in storage.open_stream(key):
                hasher.update(chunk)
            actual_sha = hasher.hexdigest()
            expected_sha = str(row["content_sha256"])
            report.checksum_verified_count += 1
            if actual_sha != expected_sha:
                report.checksum_mismatches.append(
                    {
                        "storage_key": key,
                        "expected_sha256": expected_sha,
                        "actual_sha256": actual_sha,
                    }
                )

    for key in sorted(stored_by_key):
        if key not in referenced_keys and key not in active_intent_keys:
            report.orphaned_in_storage.append(key)

    report.healthy = not (
        report.missing_in_storage
        or report.size_mismatches
        or report.checksum_mismatches
        or report.orphaned_in_storage
    )
    return report


async def run_cli(
    *,
    verify_checksums: bool = False,
    organization_id: UUID | None = None,
    settings: Settings | None = None,
) -> RecoveryAuditReport:
    cfg = settings or get_settings()
    admin_url = cfg.migrator_database_url or cfg.database_url
    engine = build_engine(admin_url, pool_size=2, max_overflow=0)
    factory = build_session_factory(engine)
    storage = get_storage_backend(cfg)
    try:
        async with factory() as db:
            return await verify_storage_and_db_consistency(
                db,
                storage,
                organization_id=organization_id,
                verify_checksums=verify_checksums,
            )
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Verify consistency between PostgreSQL document_versions and object storage."
    )
    parser.add_argument(
        "--verify-checksums",
        action="store_true",
        help="Stream objects and compare SHA-256 digests against document_versions.",
    )
    parser.add_argument(
        "--org-id", type=UUID, default=None, help="Limit audit to one organization."
    )
    args = parser.parse_args()
    report = asyncio.run(
        run_cli(verify_checksums=args.verify_checksums, organization_id=args.org_id)
    )
    print(json.dumps(asdict(report), indent=2))
    if not report.healthy:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
