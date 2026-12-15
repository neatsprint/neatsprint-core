from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from neatsprint_lib.errors import ApiError

from neatsprint_core.services import lifecycle


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _Client:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.calls: list[tuple[str, str, dict[str, str] | None]] = []

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def request(
        self, method: str, url: str, *, headers: dict[str, str] | None = None
    ) -> _Response:
        self.calls.append((method, url, headers))
        return _Response(self.status_code)


class _Session:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


def _request() -> SimpleNamespace:
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                settings=SimpleNamespace(
                    iam_internal_url="http://neatsprint-iam:8000",
                    service_token="service-token",
                    bootstrap_token="bootstrap-token",
                    backup_http_timeout_seconds=5,
                ),
                redis=None,
            )
        )
    )


def _use_client(monkeypatch: pytest.MonkeyPatch, status_code: int) -> _Client:
    client = _Client(status_code)
    monkeypatch.setattr(lifecycle.httpx, "AsyncClient", lambda *a, **k: client)
    return client


async def test_suspend_revokes_sessions_before_suspending(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _use_client(monkeypatch, 200)
    session = _Session()
    tenant = SimpleNamespace(id=uuid4(), status="ACTIVE", slug="verify")

    await lifecycle.suspend(session, _request(), tenant)  # type: ignore[arg-type]

    assert tenant.status == "SUSPENDED"
    assert session.commits == 1
    assert len(client.calls) == 1
    method, url, headers = client.calls[0]
    assert method == "DELETE"
    assert url.endswith(f"/internal/tenants/{tenant.id}/sessions")
    assert headers == {"X-Service-Token": "service-token"}


async def test_suspend_fails_closed_when_revocation_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_client(monkeypatch, 403)
    session = _Session()
    tenant = SimpleNamespace(id=uuid4(), status="ACTIVE", slug="verify")

    with pytest.raises(ApiError) as excinfo:
        await lifecycle.suspend(session, _request(), tenant)  # type: ignore[arg-type]

    assert excinfo.value.code == "session_revocation_failed"
    assert tenant.status == "ACTIVE"
    assert session.commits == 0
