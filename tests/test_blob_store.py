from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from neatsprint_lib.errors import ApiError

from neatsprint_core import blob_store
from neatsprint_core.services import lifecycle

TENANT = uuid4()
PREFIX = blob_store.tenant_prefix(TENANT)


class _Paginator:
    def __init__(self, objects: dict[str, dict[str, object]]) -> None:
        self.objects = objects

    def paginate(self, *, Bucket: str, Prefix: str) -> list[dict[str, object]]:
        contents = [
            {"Key": key, "Size": len(value["body"]), "ETag": '"etag"'}
            for key, value in self.objects.items()
            if key.startswith(Prefix)
        ]
        return [{"Contents": contents}]


class _FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, dict[str, object]] = {}

    def get_paginator(self, name: str) -> _Paginator:
        assert name == "list_objects_v2"
        return _Paginator(self.objects)

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
        value = self.objects[Key]
        return {"Body": io.BytesIO(value["body"]), "ContentType": value["content_type"]}

    def put_object(
        self, *, Bucket: str, Key: str, Body: bytes, ContentType: str
    ) -> None:
        self.objects[Key] = {"body": Body, "content_type": ContentType}

    def delete_objects(self, *, Bucket: str, Delete: dict[str, object]) -> None:
        for item in Delete["Objects"]:  # type: ignore[index]
            self.objects.pop(item["Key"], None)  # type: ignore[index]


@pytest.fixture
def fake_s3(monkeypatch: pytest.MonkeyPatch) -> _FakeS3:
    client = _FakeS3()
    monkeypatch.setattr(blob_store, "client", lambda settings: client)
    return client


def settings(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        s3_endpoint="http://minio:9000",
        s3_bucket="neatsprint",
        s3_access_key="key",
        s3_secret_key="secret",
        s3_region="us-east-1",
        backup_dir=str(tmp_path),
        backup_retention_days=14,
        backup_s3_bucket=None,
    )


def test_is_archivable_skips_screenshots_and_foreign_keys() -> None:
    assert blob_store.is_archivable(f"{PREFIX}avatars/u/a.png", PREFIX)
    assert blob_store.is_archivable(f"{PREFIX}items/i/a.pdf", PREFIX)
    assert not blob_store.is_archivable(f"{PREFIX}screenshots/s.enc", PREFIX)
    assert not blob_store.is_archivable("tenant/other/items/a.pdf", PREFIX)
    assert not blob_store.is_archivable(f"{PREFIX}avatars/", PREFIX)
    assert not blob_store.is_archivable(f"{PREFIX}../escape", PREFIX)


def test_blob_round_trip_excludes_screenshots(
    tmp_path: Path, fake_s3: _FakeS3
) -> None:
    fake_s3.objects[f"{PREFIX}avatars/user/one.png"] = {
        "body": b"png-bytes",
        "content_type": "image/png",
    }
    fake_s3.objects[f"{PREFIX}screenshots/secret.enc"] = {
        "body": b"pixels",
        "content_type": "application/octet-stream",
    }

    exported = blob_store.export_blobs(settings(tmp_path), TENANT, tmp_path)
    assert exported == {"count": 1, "bytes": 9}
    index = json.loads((tmp_path / blob_store.INDEX_PATH).read_text(encoding="utf-8"))
    assert [entry["key"] for entry in index["objects"]] == [
        f"{PREFIX}avatars/user/one.png"
    ]

    fake_s3.objects.clear()
    restored = blob_store.import_blobs(settings(tmp_path), TENANT, tmp_path)
    assert restored == 1
    assert fake_s3.objects[f"{PREFIX}avatars/user/one.png"]["body"] == b"png-bytes"
    assert not any("screenshots" in key for key in fake_s3.objects)


def test_import_rejects_an_object_outside_the_tenant(
    tmp_path: Path, fake_s3: _FakeS3
) -> None:
    (tmp_path / "blobs").mkdir()
    (tmp_path / "blobs" / "hash").write_bytes(b"body")
    index = {
        "tenant_id": str(TENANT),
        "objects": [
            {
                "key": "tenant/another/avatars/u/a.png",
                "file": "blobs/hash",
                "sha256": "x",
                "content_type": "image/png",
            }
        ],
    }
    (tmp_path / blob_store.INDEX_PATH).write_text(json.dumps(index), encoding="utf-8")

    with pytest.raises(ApiError) as excinfo:
        blob_store.import_blobs(settings(tmp_path), TENANT, tmp_path)
    assert excinfo.value.code == "invalid_archive"


def test_purge_prefix_removes_every_object(tmp_path: Path, fake_s3: _FakeS3) -> None:
    fake_s3.objects[f"{PREFIX}avatars/u/a.png"] = {"body": b"a", "content_type": "image/png"}
    fake_s3.objects[f"{PREFIX}screenshots/s.enc"] = {"body": b"s", "content_type": "x"}
    fake_s3.objects["tenant/other/items/x"] = {"body": b"o", "content_type": "x"}

    removed = blob_store.delete_prefix(settings(tmp_path), TENANT)
    assert removed == 2
    assert list(fake_s3.objects) == ["tenant/other/items/x"]


class _FakeSession:
    def __init__(self, operations: list[SimpleNamespace]) -> None:
        self.operations = operations
        self.commits = 0

    async def execute(self, statement: object) -> SimpleNamespace:
        return SimpleNamespace(scalars=lambda: self.operations)

    async def commit(self) -> None:
        self.commits += 1


async def test_prune_keeps_the_newest_and_expires_old_archives(tmp_path: Path) -> None:
    now = datetime.now(tz=UTC)
    newest = SimpleNamespace(
        tenant_id=TENANT,
        artifact="newest.nsbk",
        created_at=now,
        detail={"counts": {"core": 1}},
    )
    expired = SimpleNamespace(
        tenant_id=TENANT,
        artifact="old.nsbk",
        created_at=now - timedelta(days=30),
        detail={"counts": {"core": 1}},
    )
    (tmp_path / "newest.nsbk").write_bytes(b"new")
    (tmp_path / "old.nsbk").write_bytes(b"old")
    session = _FakeSession([newest, expired])

    result = await lifecycle.prune_backups(  # type: ignore[arg-type]
        session, settings(tmp_path), retention_days=14
    )

    assert result == {"deleted": 1, "kept": 1, "tenants": 1}
    assert (tmp_path / "newest.nsbk").exists()
    assert not (tmp_path / "old.nsbk").exists()
    assert expired.detail["pruned_at"]
    assert session.commits == 1
