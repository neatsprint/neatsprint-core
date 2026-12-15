"""Tenant lifecycle orchestration owned by Core (docs/TENANT_LIFECYCLE.md).

Core never touches another service's database. It calls each service's internal
``/internal/tenants/{id}/export|import|purge`` endpoints with the service token, exactly as IAM
already does for per-user erasure, and owns the encrypted archive, the operation log and the
tombstone.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import re
import tempfile
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from fastapi import Request
from neatsprint_lib.db import Base
from neatsprint_lib.errors import ApiError
from neatsprint_lib.ids import new_id
from neatsprint_lib.tenancy import export_tenant, import_tenant, purge_tenant
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from neatsprint_core import blob_store, metrics, tenant_archive
from neatsprint_core.db.models import (
    Tenant,
    TenantApplication,
    TenantOperation,
    TenantSettings,
    TenantTombstone,
)

BACKUP_SERVICES = ("iam", "team", "task", "chat", "worklog", "monitoring", "ai", "reports")
# Every tenant-data service now exports, imports and purges through the same endpoints.
PURGE_SERVICES = BACKUP_SERVICES
CORE_EXCLUDE = {"tenant_operations", "tenant_tombstones", "outbox_events"}
MANIFEST_VERSION = 1

logger = logging.getLogger(__name__)

ARCHIVE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.nsbk$")


def _now() -> datetime:
    return datetime.now(UTC)


def _service_url(settings: Any, name: str) -> str:
    return str(getattr(settings, f"{name}_internal_url"))


def _token(settings: Any) -> str:
    token = getattr(settings, "service_token", None) or getattr(
        settings, "bootstrap_token", None
    )
    if not token:
        raise ApiError(503, "service_token_missing", "No service token is configured.")
    return str(token)


def _start(session: AsyncSession, tenant_id: UUID, kind: str, actor: str) -> TenantOperation:
    operation = TenantOperation(
        id=new_id(),
        tenant_id=tenant_id,
        kind=kind,
        status="RUNNING",
        requested_by=actor,
        detail={},
    )
    session.add(operation)
    return operation


def _finish(operation: TenantOperation, *, detail: dict[str, Any]) -> None:
    operation.status = "SUCCEEDED"
    operation.detail = detail
    operation.finished_at = _now()


def _fail(operation: TenantOperation, error: Exception | str) -> None:
    operation.status = "FAILED"
    operation.error = str(error)[:2000]
    operation.finished_at = _now()


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


async def _invalidate_status_cache(request: Request, tenant_id: UUID) -> None:
    redis = getattr(request.app.state, "redis", None)
    if redis is not None:
        await redis.delete(f"tenant:status:{tenant_id}")


async def _export_service(
    client: httpx.AsyncClient, base: str, token: str, tenant_id: UUID, target: Path
) -> int:
    rows = 0
    with gzip.open(target, "wb") as handle:
        async with client.stream(
            "POST",
            f"{base}/internal/tenants/{tenant_id}/export",
            headers={"X-Service-Token": token},
        ) as response:
            if response.status_code != 200:
                body = (await response.aread()).decode(errors="replace")
                raise RuntimeError(f"export {base} -> {response.status_code}: {body[:200]}")
            async for chunk in response.aiter_bytes():
                handle.write(chunk)
                rows += chunk.count(b"\n")
    return rows


async def _import_service(
    client: httpx.AsyncClient,
    base: str,
    token: str,
    tenant_id: UUID,
    part: Path,
) -> int:
    async def body() -> AsyncIterator[bytes]:
        with gzip.open(part, "rb") as handle:
            for line in handle:
                yield line

    response = await client.post(
        f"{base}/internal/tenants/{tenant_id}/import",
        content=body(),
        headers={"X-Service-Token": token, "Content-Type": "application/x-ndjson"},
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"import {base} -> {response.status_code}: {response.text[:200]}"
        )
    data = response.json().get("data") or {}
    return int(sum(value for value in data.values() if isinstance(value, int)))


async def _purge_services(
    settings: Any, tenant_id: UUID, services: tuple[str, ...]
) -> dict[str, int]:
    token = _token(settings)
    counts: dict[str, int] = {}
    async with httpx.AsyncClient(timeout=settings.backup_http_timeout_seconds) as client:
        for name in services:
            base = _service_url(settings, name)
            response = await client.request(
                "DELETE",
                f"{base}/internal/tenants/{tenant_id}",
                headers={"X-Service-Token": token},
            )
            if response.status_code != 200:
                raise RuntimeError(
                    f"purge {name} -> {response.status_code}: {response.text[:200]}"
                )
            data = response.json().get("data") or {}
            counts[name] = int(sum(v for v in data.values() if isinstance(v, int)))
    return counts


def _resolve_artifact(backup_dir: str, name: str) -> Path:
    if not ARCHIVE_NAME.match(name):
        raise ApiError(422, "validation_failed", "Provide an archive file name only.")
    # Enumerate the directory rather than joining a request value into a path: the name is only
    # ever compared, never used as a path component.
    for candidate in Path(backup_dir).glob("*.nsbk"):
        if candidate.name == name and candidate.is_file():
            return candidate
    raise ApiError(404, "not_found", "Backup archive not found.")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _archive_key(settings: Any, tenant: Tenant, artifact: str) -> str:
    prefix = settings.backup_s3_prefix.strip("/")
    return f"{prefix}/{tenant.id}/{artifact}"


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


async def backup(
    session: AsyncSession, request: Request, tenant: Tenant, actor: str = "operator"
) -> TenantOperation:
    settings = request.app.state.settings
    passphrase = settings.backup_passphrase
    if not passphrase:
        raise ApiError(
            409,
            "backup_not_configured",
            "Set BACKUP_PASSPHRASE before taking a tenant backup.",
        )
    operation = _start(session, tenant.id, "BACKUP", actor)
    await session.commit()
    await session.refresh(operation)
    started = time.perf_counter()

    workdir = Path(tempfile.mkdtemp(prefix="nsbk-"))
    try:
        sections = workdir / "services"
        sections.mkdir(parents=True)
        parts: list[dict[str, Any]] = []
        counts: dict[str, int] = {}

        core_file = sections / "core.ndjson.gz"
        rows = 0
        with gzip.open(core_file, "wb") as handle:
            async for line in export_tenant(
                session, tenant.id, metadata=Base.metadata, exclude=CORE_EXCLUDE
            ):
                handle.write(line)
                rows += 1
        counts["core"] = rows
        parts.append(
            {
                "service": "core",
                "file": "services/core.ndjson.gz",
                "rows": rows,
                "sha256": _digest(core_file),
            }
        )

        token = _token(settings)
        async with httpx.AsyncClient(
            timeout=settings.backup_http_timeout_seconds
        ) as client:
            for name in BACKUP_SERVICES:
                target = sections / f"{name}.ndjson.gz"
                service_rows = await _export_service(
                    client, _service_url(settings, name), token, tenant.id, target
                )
                counts[name] = service_rows
                parts.append(
                    {
                        "service": name,
                        "file": f"services/{name}.ndjson.gz",
                        "rows": service_rows,
                        "sha256": _digest(target),
                    }
                )

        # Avatars, attachments and exports live in object storage; screenshots are excluded.
        blobs = await run_in_threadpool(
            blob_store.export_blobs, settings, tenant.id, workdir
        )
        counts["blobs"] = int(blobs["count"])
        parts.append(
            {
                "service": "blobs",
                "file": blob_store.INDEX_PATH,
                "rows": int(blobs["count"]),
                "sha256": _digest(workdir / blob_store.INDEX_PATH),
            }
        )

        manifest = {
            "format": tenant_archive.FORMAT,
            "version": MANIFEST_VERSION,
            "created_at": _iso(_now()),
            "created_by": actor,
            "tenant": {
                "id": str(tenant.id),
                "name": tenant.name,
                "slug": tenant.slug,
                "plan_code": tenant.plan_code,
                "status": tenant.status,
                "trial_ends_at": _iso(tenant.trial_ends_at),
            },
            "options": {
                "screenshots": "excluded",
                "credentials": True,
                "services": list(BACKUP_SERVICES),
            },
            "blobs": blobs,
            "parts": parts,
        }
        (workdir / "manifest.json").write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )

        stamp = _now().strftime("%Y%m%dT%H%M%SZ")
        artifact = f"{tenant.slug}-{stamp}.nsbk"
        destination = Path(settings.backup_dir) / artifact
        packed = await run_in_threadpool(
            tenant_archive.pack,
            workdir,
            destination,
            passphrase,
        )
        detail: dict[str, Any] = {"counts": counts, **packed}
        if settings.backup_s3_bucket:
            s3_key = _archive_key(settings, tenant, artifact)
            await run_in_threadpool(
                blob_store.upload_archive,
                settings,
                settings.backup_s3_bucket,
                s3_key,
                destination,
            )
            detail["s3"] = {"bucket": settings.backup_s3_bucket, "key": s3_key}
        _finish(operation, detail=detail)
        operation.artifact = artifact
        await session.commit()
        metrics.record("succeeded", time.perf_counter() - started)
        return operation
    except ApiError as exc:
        _fail(operation, exc)
        await session.commit()
        metrics.record("failed", time.perf_counter() - started)
        raise
    except Exception as exc:  # noqa: BLE001 - the operation row must record the cause
        _fail(operation, exc)
        await session.commit()
        metrics.record("failed", time.perf_counter() - started)
        raise ApiError(502, "backup_failed", f"Tenant backup failed: {exc}") from exc
    finally:
        import shutil

        shutil.rmtree(workdir, ignore_errors=True)


async def restore(
    session: AsyncSession,
    request: Request,
    filename: str,
    *,
    slug_override: str | None = None,
    actor: str = "operator",
) -> TenantOperation:
    settings = request.app.state.settings
    passphrase = settings.backup_passphrase
    if not passphrase:
        raise ApiError(
            409,
            "backup_not_configured",
            "Set BACKUP_PASSPHRASE before restoring a tenant backup.",
        )
    source = _resolve_artifact(settings.backup_dir, filename)
    workdir = Path(tempfile.mkdtemp(prefix="nsbk-"))
    try:
        manifest = await run_in_threadpool(
            tenant_archive.unpack, source, workdir, passphrase
        )
        meta = manifest.get("tenant") or {}
        try:
            target = UUID(meta["id"])
        except (KeyError, ValueError) as exc:
            raise ApiError(422, "invalid_archive", "The manifest has no tenant id.") from exc
        slug = (slug_override or meta.get("slug") or "").strip()
        if not slug:
            raise ApiError(422, "invalid_archive", "The manifest has no tenant slug.")
        if await session.get(Tenant, target) is not None:
            raise ApiError(
                409, "tenant_exists", "That tenant id already exists; purge it first."
            )
        taken = await session.scalar(select(Tenant.id).where(Tenant.slug == slug))
        if taken is not None:
            raise ApiError(
                409, "slug_taken", "That tenant slug is already in use; pass another slug."
            )

        operation = _start(session, target, "RESTORE", actor)
        await session.commit()
        await session.refresh(operation)
        counts: dict[str, int] = {}
        try:
            tenant = Tenant(
                id=target,
                name=str(meta.get("name") or slug),
                slug=slug,
                plan_code=str(meta.get("plan_code") or "TEAM"),
                status="ACTIVE",
                trial_ends_at=_parse(meta.get("trial_ends_at")),
            )
            session.add(tenant)
            await session.flush()

            core_part = next(
                (part for part in manifest.get("parts", []) if part["service"] == "core"),
                None,
            )
            if core_part is not None:
                imported = await import_tenant(
                    session,
                    target,
                    _gzip_lines(workdir / core_part["file"]),
                    metadata=Base.metadata,
                    exclude=CORE_EXCLUDE,
                )
                # Keep the operation detail shaped like every other service: one row total, so a
                # backup and its restore are directly comparable.
                counts["core"] = sum(imported.values())
            if await session.get(TenantSettings, target) is None:
                session.add(TenantSettings(tenant_id=target))
            await session.commit()

            token = _token(settings)
            async with httpx.AsyncClient(
                timeout=settings.backup_http_timeout_seconds
            ) as client:
                for name in BACKUP_SERVICES:
                    part = next(
                        (
                            item
                            for item in manifest.get("parts", [])
                            if item["service"] == name
                        ),
                        None,
                    )
                    if part is None:
                        continue
                    total = await _import_service(
                        client,
                        _service_url(settings, name),
                        token,
                        target,
                        workdir / part["file"],
                    )
                    if total != int(part["rows"]):
                        raise RuntimeError(
                            f"{name}: imported {total} rows, manifest says {part['rows']}"
                        )
                    counts[name] = total
            restored_blobs = await run_in_threadpool(
                blob_store.import_blobs, settings, target, workdir
            )
            counts["blobs"] = restored_blobs
            expected_blobs = int((manifest.get("blobs") or {}).get("count") or 0)
            if restored_blobs != expected_blobs:
                raise RuntimeError(
                    f"blobs: restored {restored_blobs}, manifest says {expected_blobs}"
                )
            await _invalidate_status_cache(request, target)
            _finish(operation, detail={"counts": counts, "source": filename})
            await session.commit()
            return operation
        except Exception as exc:  # noqa: BLE001 - roll back the whole tenant
            logger.exception("tenant restore failed for %s", target)
            await session.rollback()
            await _rollback_restore(settings, target, session)
            failed = await session.get(TenantOperation, operation.id)
            if failed is not None:
                _fail(failed, exc)
                await session.commit()
            if isinstance(exc, ApiError):
                raise
            raise ApiError(502, "restore_failed", f"Restore failed: {exc}") from exc
    finally:
        import shutil

        shutil.rmtree(workdir, ignore_errors=True)


async def _gzip_lines(path: Path) -> AsyncIterator[bytes]:
    with gzip.open(path, "rb") as handle:
        for line in handle:
            if line.strip():
                yield line


async def _rollback_restore(settings: Any, tenant_id: UUID, session: AsyncSession) -> None:
    """Best-effort removal of a half-written tenant so no orphans remain."""
    try:
        await _purge_services(settings, tenant_id, PURGE_SERVICES)
    finally:
        await run_in_threadpool(blob_store.delete_prefix, settings, tenant_id)
        await purge_tenant(session, tenant_id, metadata=Base.metadata, exclude=CORE_EXCLUDE)
        await session.execute(
            delete(TenantSettings).where(TenantSettings.tenant_id == tenant_id)
        )
        await session.execute(
            delete(TenantApplication).where(TenantApplication.tenant_id == tenant_id)
        )
        await session.execute(delete(Tenant).where(Tenant.id == tenant_id))
        await session.commit()


async def suspend(session: AsyncSession, request: Request, tenant: Tenant) -> None:
    # Revoke first, then suspend: a failed revocation must not leave a "suspended" tenant whose
    # refresh tokens still work.
    settings = request.app.state.settings
    token = _token(settings)
    try:
        async with httpx.AsyncClient(timeout=settings.backup_http_timeout_seconds) as client:
            response = await client.request(
                "DELETE",
                f"{_service_url(settings, 'iam')}/internal/tenants/{tenant.id}/sessions",
                headers={"X-Service-Token": token},
            )
    except httpx.HTTPError as exc:
        raise ApiError(
            502,
            "session_revocation_failed",
            f"IAM could not revoke the tenant's sessions: {exc}",
        ) from exc
    if response.status_code != 200:
        raise ApiError(
            502,
            "session_revocation_failed",
            f"IAM refused the tenant's session revocation ({response.status_code}).",
        )
    tenant.status = "SUSPENDED"
    await session.commit()
    await _invalidate_status_cache(request, tenant.id)


async def resume(session: AsyncSession, request: Request, tenant: Tenant) -> None:
    tenant.status = "ACTIVE"
    await session.commit()
    await _invalidate_status_cache(request, tenant.id)


async def purge(
    session: AsyncSession,
    request: Request,
    tenant: Tenant,
    confirm: str,
    actor: str = "operator",
) -> TenantOperation:
    if confirm != tenant.slug:
        raise ApiError(
            409, "confirmation_mismatch", "Pass the tenant slug as confirmation."
        )
    if tenant.status != "SUSPENDED":
        raise ApiError(
            409, "tenant_active", "Suspend the tenant before purging it."
        )
    settings = request.app.state.settings
    operation = _start(session, tenant.id, "PURGE", actor)
    await session.commit()
    await session.refresh(operation)
    try:
        counts = await _purge_services(settings, tenant.id, PURGE_SERVICES)
        counts["core"] = await _purge_core(session, tenant)
        counts["objects"] = await run_in_threadpool(
            blob_store.delete_prefix, settings, tenant.id
        )
        await _invalidate_status_cache(request, tenant.id)
        last_backup = await session.scalar(
            select(TenantOperation.artifact)
            .where(
                TenantOperation.tenant_id == tenant.id,
                TenantOperation.kind == "BACKUP",
                TenantOperation.status == "SUCCEEDED",
            )
            .order_by(TenantOperation.created_at.desc())
        )
        session.add(
            TenantTombstone(
                tenant_id=tenant.id,
                slug_hash=hashlib.sha256(tenant.slug.encode()).hexdigest(),
                counts=counts,
                artifact=last_backup,
                requested_by=actor,
            )
        )
        _finish(operation, detail={"counts": counts})
        await session.commit()
        return operation
    except Exception as exc:  # noqa: BLE001
        _fail(operation, exc)
        await session.commit()
        raise ApiError(502, "purge_failed", f"Tenant purge failed: {exc}") from exc


async def _purge_core(session: AsyncSession, tenant: Tenant) -> int:
    counts = await purge_tenant(
        session, tenant.id, metadata=Base.metadata, exclude=CORE_EXCLUDE
    )
    deleted = sum(counts.values())
    await session.execute(delete(Tenant).where(Tenant.id == tenant.id))
    return deleted + 1


async def list_backups(session: AsyncSession, tenant_id: UUID) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(TenantOperation)
            .where(
                TenantOperation.tenant_id == tenant_id,
                TenantOperation.kind == "BACKUP",
                TenantOperation.status == "SUCCEEDED",
            )
            .order_by(TenantOperation.created_at.desc())
        )
    ).scalars()
    return [
        {
            "operation_id": str(operation.id),
            "artifact": operation.artifact,
            "created_at": _iso(operation.created_at),
            "counts": (operation.detail or {}).get("counts", {}),
            "s3": (operation.detail or {}).get("s3"),
            "pruned_at": (operation.detail or {}).get("pruned_at"),
        }
        for operation in rows
    ]


def _artifact_path(settings: Any, artifact: str | None) -> Path | None:
    if not artifact:
        return None
    candidate = Path(settings.backup_dir) / artifact
    return candidate if candidate.is_file() else None


async def delete_artifact(
    settings: Any, operation: TenantOperation
) -> int:
    """Delete one archive locally and, when recorded, from object storage."""
    removed = 0
    path = _artifact_path(settings, operation.artifact)
    if path is not None:
        path.unlink(missing_ok=True)
        removed += 1
    detail = dict(operation.detail or {})
    s3 = detail.get("s3") or {}
    if s3.get("bucket") and s3.get("key"):
        await run_in_threadpool(
            blob_store.delete_key, settings, str(s3["bucket"]), str(s3["key"])
        )
        removed += 1
    detail["pruned_at"] = _iso(_now())
    operation.detail = detail
    return removed


async def prune_backups(
    session: AsyncSession, settings: Any, retention_days: int | None = None
) -> dict[str, int]:
    """Keep the newest archive per tenant and delete expired ones.

    Operation rows stay for audit; the detail records ``pruned_at`` and the archive name remains
    visible so an operator can see what existed. A purged tenant's archives are included because
    this walks backup operations, not the tenant table.
    """
    days = int(retention_days if retention_days is not None else settings.backup_retention_days)
    if days < 1:
        raise ApiError(422, "validation_failed", "Retention must be at least one day.")
    cutoff = _now() - timedelta(days=days)
    rows = (
        await session.execute(
            select(TenantOperation)
            .where(
                TenantOperation.kind == "BACKUP",
                TenantOperation.status == "SUCCEEDED",
            )
            .order_by(TenantOperation.tenant_id, TenantOperation.created_at.desc())
        )
    ).scalars()

    newest: set[UUID] = set()
    deleted = 0
    kept = 0
    for operation in rows:
        if operation.tenant_id not in newest:
            newest.add(operation.tenant_id)
            kept += 1
            continue
        if (operation.detail or {}).get("pruned_at"):
            continue
        if operation.created_at and operation.created_at >= cutoff:
            kept += 1
            continue
        deleted += await delete_artifact(settings, operation)
    await session.commit()
    return {"deleted": deleted, "kept": kept, "tenants": len(newest)}

