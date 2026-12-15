"""Tenant lifecycle endpoints added on top of the existing internal API.

Appended to the module for review clarity; see docs/TENANT_LIFECYCLE.md.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query, Request
from fastapi.responses import FileResponse
from neatsprint_lib.errors import ApiError
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from neatsprint_core.api.internal import (  # noqa: F401 - reuse the bootstrap guard and router
    SessionDep,
    require_bootstrap,
    router,
)
from neatsprint_core.api.responses import envelope
from neatsprint_core.db.models import Tenant, TenantOperation
from neatsprint_core.services import lifecycle

BootstrapDep = Annotated[None, Depends(require_bootstrap)]


class RestoreRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    slug: str | None = Field(default=None, min_length=2, max_length=64)


class PruneRequest(BaseModel):
    retention_days: int | None = Field(default=None, ge=1, le=365)


async def _tenant(session: AsyncSession, tenant_id: UUID) -> Tenant:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise ApiError(404, "not_found", "Tenant not found.")
    return tenant


@router.get("/tenants/{tenant_id}", summary="Read one tenant (operator)")
async def read_tenant(
    tenant_id: UUID, _: BootstrapDep, request: Request, session: SessionDep
) -> object:
    tenant = await _tenant(session, tenant_id)
    return envelope(
        request,
        {
            "id": str(tenant.id),
            "name": tenant.name,
            "slug": tenant.slug,
            "plan_code": tenant.plan_code,
            "status": tenant.status,
        },
    )


@router.post("/tenants/{tenant_id}/backup", summary="Back up one tenant to an archive")
async def backup_tenant(
    tenant_id: UUID, _: BootstrapDep, request: Request, session: SessionDep
) -> object:
    tenant = await _tenant(session, tenant_id)
    operation = await lifecycle.backup(session, request, tenant)
    return envelope(
        request,
        {
            "operation_id": str(operation.id),
            "status": operation.status,
            "artifact": operation.artifact,
            "detail": operation.detail,
        },
    )


@router.post("/tenants/{tenant_id}/suspend", summary="Suspend a tenant")
async def suspend_tenant(
    tenant_id: UUID, _: BootstrapDep, request: Request, session: SessionDep
) -> object:
    tenant = await _tenant(session, tenant_id)
    await lifecycle.suspend(session, request, tenant)
    return envelope(request, {"id": str(tenant.id), "status": tenant.status})


@router.post("/tenants/{tenant_id}/resume", summary="Resume a suspended tenant")
async def resume_tenant(
    tenant_id: UUID, _: BootstrapDep, request: Request, session: SessionDep
) -> object:
    tenant = await _tenant(session, tenant_id)
    await lifecycle.resume(session, request, tenant)
    return envelope(request, {"id": str(tenant.id), "status": tenant.status})


@router.delete("/tenants/{tenant_id}", summary="Purge a suspended tenant")
async def purge_tenant(
    tenant_id: UUID,
    _: BootstrapDep,
    request: Request,
    session: SessionDep,
    confirm: Annotated[str, Query(min_length=1)] = "",
) -> object:
    tenant = await _tenant(session, tenant_id)
    operation = await lifecycle.purge(session, request, tenant, confirm)
    return envelope(
        request,
        {
            "operation_id": str(operation.id),
            "status": operation.status,
            "detail": operation.detail,
        },
    )


@router.post("/tenants/restore", summary="Restore a tenant from an archive")
async def restore_tenant(
    payload: RestoreRequest, _: BootstrapDep, request: Request, session: SessionDep
) -> object:
    operation = await lifecycle.restore(
        session, request, payload.filename, slug_override=payload.slug
    )
    return envelope(
        request,
        {
            "operation_id": str(operation.id),
            "tenant_id": str(operation.tenant_id),
            "status": operation.status,
            "detail": operation.detail,
        },
    )


@router.get(
    "/tenants/{tenant_id}/backups",
    summary="List a tenant's backup archives",
)
async def list_tenant_backups(
    tenant_id: UUID, _: BootstrapDep, request: Request, session: SessionDep
) -> object:
    rows = await lifecycle.list_backups(session, tenant_id)
    return envelope(request, rows)


@router.post(
    "/backups/prune",
    summary="Delete archives past retention, keeping the newest per tenant",
)
async def prune_archives(
    payload: PruneRequest, _: BootstrapDep, request: Request, session: SessionDep
) -> object:
    result = await lifecycle.prune_backups(
        session, request.app.state.settings, payload.retention_days
    )
    return envelope(request, result)


@router.delete(
    "/tenant-operations/{operation_id}/artifact",
    summary="Delete one backup archive",
)
async def delete_archive(
    operation_id: UUID, _: BootstrapDep, request: Request, session: SessionDep
) -> object:
    operation = await session.get(TenantOperation, operation_id)
    if operation is None or not operation.artifact:
        raise ApiError(404, "not_found", "No archive for that operation.")
    removed = await lifecycle.delete_artifact(request.app.state.settings, operation)
    await session.commit()
    return envelope(request, {"removed": removed, "artifact": operation.artifact})


@router.get("/tenant-operations/{operation_id}", summary="Read a lifecycle operation")
async def read_operation(
    operation_id: UUID, _: BootstrapDep, request: Request, session: SessionDep
) -> object:
    operation = await session.get(TenantOperation, operation_id)
    if operation is None:
        raise ApiError(404, "not_found", "Operation not found.")
    return envelope(
        request,
        {
            "id": str(operation.id),
            "tenant_id": str(operation.tenant_id),
            "kind": operation.kind,
            "status": operation.status,
            "artifact": operation.artifact,
            "detail": operation.detail,
            "error": operation.error,
            "finished_at": (
                operation.finished_at.isoformat() if operation.finished_at else None
            ),
        },
    )


@router.get(
    "/tenant-operations/{operation_id}/artifact",
    summary="Download a backup archive",
)
async def download_artifact(
    operation_id: UUID, _: BootstrapDep, request: Request, session: SessionDep
) -> FileResponse:
    operation = await session.get(TenantOperation, operation_id)
    if operation is None or not operation.artifact:
        raise ApiError(404, "not_found", "No archive for that operation.")
    path = Path(request.app.state.settings.backup_dir) / operation.artifact
    if not path.exists():
        raise ApiError(404, "not_found", "The archive file is missing.")
    return FileResponse(
        path, media_type="application/octet-stream", filename=operation.artifact
    )

@router.get("/tenants", summary="List tenants (operator)")
async def list_tenants(
    _: BootstrapDep, request: Request, session: SessionDep
) -> object:
    rows = (
        await session.execute(
            select(Tenant).order_by(Tenant.created_at.desc()).limit(200)
        )
    ).scalars()
    return envelope(
        request,
        [
            {
                "id": str(tenant.id),
                "name": tenant.name,
                "slug": tenant.slug,
                "plan_code": tenant.plan_code,
                "status": tenant.status,
            }
            for tenant in rows
        ],
    )
