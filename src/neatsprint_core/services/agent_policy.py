"""Agent version policy evaluation (ADR-049, IMP-AGT-04).

The tenant may set a minimum desktop agent version and choose whether it is enforced or
log-only. The deployment can set a platform floor that tenants cannot lower; the platform floor
is always enforced. Versions are self-reported by the agent, so this policy blocks or records
old/unknown builds and is paired with signed releases and the managed-device tier.
"""

from __future__ import annotations

import re
from typing import Any

VERSION_PATTERN = r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")


def parse_version(value: str | None) -> tuple[int, int, int] | None:
    """Parse `major.minor.patch` (optional pre-release/build suffix ignored for ordering)."""

    if value is None:
        return None
    match = _VERSION_RE.fullmatch(str(value).strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def highest_version(*versions: str | None) -> str | None:
    valid = [
        (parsed, str(value))
        for value in versions
        if value and (parsed := parse_version(value)) is not None
    ]
    if not valid:
        return None
    parsed, raw = max(valid, key=lambda item: item[0])
    return raw if parsed is not None else None


def evaluate_agent_policy(
    *,
    agent_version: str | None,
    tenant_min_version: str | None,
    enforce_tenant_version: bool,
    platform_min_version: str | None,
    require_managed_devices: bool = False,
) -> dict[str, Any]:
    """Return the policy decision for one device request.

    Status values:
    - ``NOT_CONFIGURED``: neither tenant minimum nor platform floor is set.
    - ``COMPLIANT``: reported version is at or above the effective minimum.
    - ``LOG_ONLY``: below the tenant minimum while enforcement is off; allowed and audited.
    - ``UPGRADE_REQUIRED``: below an enforced tenant minimum or the platform floor.
    """

    tenant_valid = parse_version(tenant_min_version)
    platform_valid = parse_version(platform_min_version)
    agent_valid = parse_version(agent_version)
    tenant_min = tenant_min_version if tenant_valid is not None else None
    platform_min = platform_min_version if platform_valid is not None else None
    effective = highest_version(tenant_min, platform_min)
    effective_valid = parse_version(effective)
    result: dict[str, Any] = {
        "agent_version": agent_version,
        "tenant_min_version": tenant_min,
        "enforce_tenant_version": bool(enforce_tenant_version),
        "platform_min_version": platform_min,
        "effective_min_version": effective,
        "configured": effective_valid is not None,
        "status": "NOT_CONFIGURED",
        "enforced": False,
        "allowed": True,
        "require_managed_devices": bool(require_managed_devices),
    }
    if effective_valid is None:
        return result

    below = agent_valid is None or agent_valid < effective_valid
    if not below:
        result["status"] = "COMPLIANT"
        return result

    below_platform = platform_valid is not None and (
        agent_valid is None or agent_valid < platform_valid
    )
    below_tenant = (
        bool(enforce_tenant_version)
        and tenant_valid is not None
        and (agent_valid is None or agent_valid < tenant_valid)
    )
    enforced = below_platform or below_tenant
    result["enforced"] = enforced
    result["allowed"] = not enforced
    result["status"] = "UPGRADE_REQUIRED" if enforced else "LOG_ONLY"
    return result
