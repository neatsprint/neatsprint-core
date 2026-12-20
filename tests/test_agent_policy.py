from __future__ import annotations

import pytest

from neatsprint_core.services.agent_policy import (
    evaluate_agent_policy,
    highest_version,
    parse_version,
)


def _evaluate(
    *,
    agent: str | None = "1.2.0",
    tenant: str | None = None,
    enforce: bool = False,
    platform: str | None = None,
    require_managed: bool = False,
) -> dict[str, object]:
    return evaluate_agent_policy(
        agent_version=agent,
        tenant_min_version=tenant,
        enforce_tenant_version=enforce,
        platform_min_version=platform,
        require_managed_devices=require_managed,
    )


def test_parse_and_highest_version() -> None:
    assert parse_version("1.2.3") == (1, 2, 3)
    assert parse_version("v1.2.3") is None
    assert parse_version("1.2") is None
    assert parse_version("1.2.3-beta.1+build") == (1, 2, 3)
    assert parse_version(None) is None
    assert highest_version(None, "1.10.0", "1.2.9") == "1.10.0"
    assert highest_version(None, "invalid") is None


def test_policy_off_allows_everything() -> None:
    result = _evaluate(agent=None)
    assert result["status"] == "NOT_CONFIGURED"
    assert result["allowed"] is True
    assert result["effective_min_version"] is None


def test_version_at_or_above_minimum_is_compliant() -> None:
    result = _evaluate(agent="1.2.0", tenant="1.2.0", enforce=True)
    assert result["status"] == "COMPLIANT"
    assert result["allowed"] is True
    assert result["enforced"] is False


def test_below_tenant_minimum_is_log_only_until_enforced() -> None:
    result = _evaluate(agent="1.0.0", tenant="1.2.0", enforce=False)
    assert result["status"] == "LOG_ONLY"
    assert result["allowed"] is True
    assert result["enforced"] is False
    assert result["effective_min_version"] == "1.2.0"

    enforced = _evaluate(agent="1.0.0", tenant="1.2.0", enforce=True)
    assert enforced["status"] == "UPGRADE_REQUIRED"
    assert enforced["allowed"] is False
    assert enforced["enforced"] is True


def test_platform_floor_wins_and_is_always_enforced() -> None:
    result = _evaluate(
        agent="1.4.0",
        tenant="1.2.0",
        enforce=False,
        platform="1.5.0",
    )
    assert result["effective_min_version"] == "1.5.0"
    assert result["status"] == "UPGRADE_REQUIRED"
    assert result["allowed"] is False
    assert result["enforced"] is True

    compliant = _evaluate(agent="1.5.0", tenant="1.2.0", enforce=False, platform="1.5.0")
    assert compliant["status"] == "COMPLIANT"
    assert compliant["allowed"] is True


def test_unknown_or_missing_version_is_below_a_configured_policy() -> None:
    log_only = _evaluate(agent=None, tenant="1.2.0", enforce=False)
    assert log_only["status"] == "LOG_ONLY"
    assert log_only["allowed"] is True

    blocked = _evaluate(agent="not-a-version", tenant="1.2.0", enforce=True)
    assert blocked["status"] == "UPGRADE_REQUIRED"
    assert blocked["allowed"] is False


def test_managed_device_requirement_is_carried_in_the_policy_decision() -> None:
    off = _evaluate()
    assert off["require_managed_devices"] is False
    on = _evaluate(require_managed=True)
    assert on["require_managed_devices"] is True
    # The managed-device flag is independent of the agent version floor.
    assert on["status"] == "NOT_CONFIGURED"
    assert on["allowed"] is True


@pytest.mark.parametrize(
    ("agent", "expected"),
    [("1.9.9", "COMPLIANT"), ("1.10.0", "COMPLIANT"), ("1.10.1", "COMPLIANT")],
)
def test_semver_ordering_is_numeric_not_lexicographic(agent: str, expected: str) -> None:
    result = _evaluate(agent=agent, tenant="1.9.9", enforce=True)
    assert result["status"] == expected
