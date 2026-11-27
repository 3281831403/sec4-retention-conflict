from engine.retc import (
    check_business_retention,
    check_legal_hold,
    parse_policies,
    resolve,
    resolve_batch,
)


def test_parse_policies_groups_kinds_and_reports_missing_priority():
    policies = [
        {
            "id": "biz-1",
            "kind": "business",
            "priority": 2,
            "retention_days": 30,
        },
        {
            "id": "legal-1",
            "kind": "legal",
            "priority": 1,
        },
        {
            "id": "biz-2",
            "kind": "business",
            "retention_days": 45,
        },
    ]

    parsed = parse_policies(policies)

    assert [policy["id"] for policy in parsed["legal"]] == ["legal-1"]
    assert [policy["id"] for policy in parsed["business"]] == ["biz-1", "biz-2"]
    assert any("priority" in issue for issue in parsed["issues"])


def test_legal_hold_includes_end_boundary():
    record = {"id": "r1", "created_at": "2026-01-01T00:00:00"}
    holds = [
        {
            "id": "hold-1",
            "record_id": "r1",
            "start": "2026-01-01T00:00:00",
            "end": "2026-02-01T00:00:00",
        }
    ]

    assert check_legal_hold(record, holds, "2026-01-15T00:00:00") is True
    assert check_legal_hold(record, holds, "2026-02-01T00:00:00") is True
    assert check_legal_hold(record, holds, "2026-02-01T00:00:01") is False


def test_business_retention_expires_and_incomplete_policy_is_not_permanent():
    record = {"id": "r1", "created_at": "2026-01-01T00:00:00"}
    policies = [
        {
            "id": "biz-1",
            "kind": "business",
            "priority": 1,
            "retention_days": 30,
        },
        {
            "id": "biz-2",
            "kind": "business",
            "priority": 2,
        },
    ]

    assert check_business_retention(record, policies, "2026-01-10T00:00:00") is True
    assert check_business_retention(record, policies, "2026-02-15T00:00:00") is False


def test_resolve_legal_hold_blocks_subject_deletion():
    record = {
        "id": "r1",
        "created_at": "2026-01-01T00:00:00",
        "deletion_requested": True,
    }
    policies = [
        {
            "id": "biz-1",
            "kind": "business",
            "priority": 2,
            "retention_days": 90,
        }
    ]
    holds = [
        {
            "id": "hold-1",
            "record_id": "r1",
            "start": "2026-01-01T00:00:00",
            "end": "2026-03-01T00:00:00",
        }
    ]

    decision = resolve(record, policies, holds, "2026-01-10T00:00:00")

    assert decision["action"] == "retain"
    assert decision["reason"] == "legal_hold"
    assert decision["policy_id"] == "hold-1"
    assert decision["conflict"] is True


def test_batch_resolves_each_record_independently():
    records = [
        {"id": "r1", "created_at": "2026-01-01T00:00:00"},
        {"id": "r2", "created_at": "2026-01-01T00:00:00"},
    ]
    holds = [
        {
            "id": "hold-1",
            "record_id": "r1",
            "start": "2026-01-01T00:00:00",
            "end": "2026-03-01T00:00:00",
        }
    ]

    decisions = resolve_batch(records, [], holds, "2026-01-10T00:00:00")

    assert decisions["r1"]["action"] == "retain"
    assert decisions["r1"]["reason"] == "legal_hold"
    assert decisions["r2"]["action"] == "delete"
    assert decisions["r2"]["reason"] == "retention_expired"