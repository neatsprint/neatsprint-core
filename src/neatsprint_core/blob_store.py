"""Object-storage side of a tenant archive (ADR-047).

Screenshot pixels are deliberately excluded: a backup that could resurrect a deleted capture would
defeat the privacy window. Everything else a tenant owns in the bucket - avatars, task attachments
and generated exports - travels inside the encrypted NSBK archive so a restore is complete.

Core is the only component that touches the bucket for lifecycle work. Normal ingest and download
traffic keeps using each service's scoped storage helper.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any
from uuid import UUID

import boto3  # type: ignore[import-untyped]
from botocore.client import Config  # type: ignore[import-untyped]
from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]
from neatsprint_lib.errors import ApiError

logger = logging.getLogger(__name__)

INDEX_PATH = "blobs/index.json"
SCREENSHOTS = "/screenshots/"


def client(settings: Any) -> Any:
    if not settings.s3_endpoint or not settings.s3_access_key:
        raise ApiError(
            409,
            "storage_not_configured",
            "Object storage is not configured, so tenant blobs cannot be archived.",
        )
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name=settings.s3_region,
        config=Config(signature_version="s3v4"),
    )


def tenant_prefix(tenant_id: UUID | str) -> str:
    return f"tenant/{tenant_id}/"


def is_archivable(key: str, prefix: str) -> bool:
    """A tenant object we may copy into (or back out of) an archive."""
    if not key.startswith(prefix) or key.endswith("/"):
        return False
    if SCREENSHOTS in key:
        return False
    return ".." not in key.split("/")


def _failure(action: str, exc: Exception) -> ApiError:
    return ApiError(502, "storage_failed", f"Object storage {action} failed: {exc}")


def list_objects(settings: Any, tenant_id: UUID | str) -> list[dict[str, Any]]:
    prefix = tenant_prefix(tenant_id)
    client_ = client(settings)
    rows: list[dict[str, Any]] = []
    try:
        paginator = client_.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=settings.s3_bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                key = str(item["Key"])
                if is_archivable(key, prefix):
                    rows.append(
                        {
                            "key": key,
                            "bytes": int(item.get("Size") or 0),
                            "etag": str(item.get("ETag") or "").strip('"'),
                        }
                    )
    except (BotoCoreError, ClientError) as exc:
        raise _failure("listing", exc) from exc
    return rows


def export_blobs(settings: Any, tenant_id: UUID, workdir: Path) -> dict[str, int]:
    """Copy the tenant's archive-safe objects into ``workdir`` and write the index."""
    blobs = workdir / "blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    client_ = client(settings)
    entries: list[dict[str, Any]] = []
    total = 0
    for item in list_objects(settings, tenant_id):
        key = item["key"]
        try:
            response = client_.get_object(Bucket=settings.s3_bucket, Key=key)
            body = response["Body"].read()
        except (BotoCoreError, ClientError) as exc:
            raise _failure(f"reading {key}", exc) from exc
        digest = hashlib.sha256(body).hexdigest()
        target = blobs / digest
        if not target.exists():
            target.write_bytes(body)
        content_type = str(response.get("ContentType") or "application/octet-stream")
        entries.append(
            {
                "key": key,
                "file": f"blobs/{digest}",
                "sha256": digest,
                "bytes": len(body),
                "content_type": content_type,
            }
        )
        total += len(body)
    index = {"tenant_id": str(tenant_id), "objects": entries}
    (workdir / INDEX_PATH).parent.mkdir(parents=True, exist_ok=True)
    (workdir / INDEX_PATH).write_text(json.dumps(index, indent=2), encoding="utf-8")
    return {"count": len(entries), "bytes": total}


def read_index(workdir: Path) -> dict[str, Any]:
    path = workdir / INDEX_PATH
    if not path.exists():
        return {"objects": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ApiError(422, "invalid_archive", "The blob index is unreadable.") from exc
    return data if isinstance(data, dict) else {"objects": []}


def import_blobs(settings: Any, tenant_id: UUID, workdir: Path) -> int:
    """Upload the archive's objects back under the tenant prefix. Returns the object count."""
    index = read_index(workdir)
    prefix = tenant_prefix(tenant_id)
    client_ = client(settings)
    uploaded = 0
    for entry in index.get("objects", []):
        key = str(entry.get("key") or "")
        if not is_archivable(key, prefix):
            raise ApiError(
                422, "invalid_archive", f"Refusing to restore an object outside the tenant: {key!r}"
            )
        relative = Path(str(entry.get("file") or ""))
        if relative.parts[:1] != ("blobs",) or ".." in relative.parts:
            raise ApiError(422, "invalid_archive", "The blob index has an unsafe path.")
        path = (workdir / relative).resolve()
        if not str(path).startswith(str(workdir.resolve())):
            raise ApiError(422, "invalid_archive", "The blob index has an unsafe path.")
        if not path.exists():
            raise ApiError(422, "invalid_archive", f"Missing archive object: {relative}")
        body = path.read_bytes()
        expected = str(entry.get("sha256") or "")
        if expected and hashlib.sha256(body).hexdigest() != expected:
            raise ApiError(422, "invalid_archive", f"Checksum mismatch: {relative}")
        try:
            client_.put_object(
                Bucket=settings.s3_bucket,
                Key=key,
                Body=body,
                ContentType=str(entry.get("content_type") or "application/octet-stream"),
            )
        except (BotoCoreError, ClientError) as exc:
            raise _failure(f"restoring {key}", exc) from exc
        uploaded += 1
    return uploaded


def delete_prefix(settings: Any, tenant_id: UUID) -> int:
    """Delete every object under the tenant prefix, screenshots included (purge)."""
    if not settings.s3_endpoint or not settings.s3_access_key:
        # A deployment without object storage has nothing to remove.
        return 0
    prefix = tenant_prefix(tenant_id)
    client_ = client(settings)
    removed = 0
    try:
        paginator = client_.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=settings.s3_bucket, Prefix=prefix):
            keys = [{"Key": item["Key"]} for item in page.get("Contents", [])]
            if keys:
                client_.delete_objects(
                    Bucket=settings.s3_bucket, Delete={"Objects": keys, "Quiet": True}
                )
                removed += len(keys)
    except (BotoCoreError, ClientError) as exc:
        raise _failure("purging", exc) from exc
    return removed


def upload_archive(settings: Any, bucket: str, key: str, path: Path) -> None:
    if ".." in key.split("/") or key.startswith("/"):
        raise ApiError(422, "validation_failed", "Archive keys must stay inside the backup prefix.")
    try:
        client(settings).upload_file(str(path), bucket, key)
    except (BotoCoreError, ClientError) as exc:
        raise _failure("uploading the archive", exc) from exc


def delete_key(settings: Any, bucket: str, key: str) -> None:
    try:
        client(settings).delete_object(Bucket=bucket, Key=key)
    except (BotoCoreError, ClientError) as exc:
        raise _failure("deleting an archive", exc) from exc
