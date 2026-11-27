"""Retention and data-subject deletion conflict resolution."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping

__all__ = [
    "parse_policies",
    "check_legal_hold",
    "check_business_retention",
    "resolve",
    "audit",
    "check_unique",
    "validate_policies",
    "resolve_batch",
]


def _coerce_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime.combine(value, time.min)
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        moment = datetime.fromisoformat(text)
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def _format_datetime(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _record_id(record: Mapping[str, Any]) -> str:
    if not isinstance(record, Mapping):
        raise TypeError("record must be a mapping")
    identifier = record.get("id")
    if identifier is None or str(identifier) == "":
        raise ValueError("record must have an id")
    return str(identifier)


def _policy_sequence(policies: Any) -> list[Any]:
    if policies is None:
        return []
    if isinstance(policies, Mapping):
        if "kind" in policies:
            return [policies]
        combined: list[Any] = []
        for kind in ("legal", "business"):
            values = policies.get(kind) or []
            for item in values:
                if isinstance(item, Mapping):
                    entry = dict(item)
                    entry.setdefault("kind", kind)
                    combined.append(entry)
        return combined
    return list(policies)


def _hold_sequence(holds: Any) -> list[Any]:
    if holds is None:
        return []
    if isinstance(holds, Mapping):
        if "record_id" in holds:
            return [holds]
        combined: list[Any] = []
        for record_id, values in holds.items():
            if isinstance(values, Mapping):
                values = [values]
            for item in values or []:
                if isinstance(item, Mapping):
                    entry = dict(item)
                    entry.setdefault("record_id", record_id)
                    combined.append(entry)
        return combined
    return list(holds)


def _policy_applies(policy: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    selector = policy.get("record_type")
    if selector is None:
        return True
    record_type = record.get("type")
    if isinstance(selector, str):
        return selector == record_type
    if isinstance(selector, (list, tuple, set, frozenset)):
        return record_type in selector
    return False


def _active_business_policies(
    record: Mapping[str, Any], policies: Any, now: Any
) -> list[Mapping[str, Any]]:
    created_raw = record.get("created_at")
    if created_raw is None:
        return []
    created = _coerce_datetime(created_raw)
    moment = _coerce_datetime(now)
    active: list[Mapping[str, Any]] = []
    for policy in _policy_sequence(policies):
        if not isinstance(policy, Mapping):
            continue
        if policy.get("kind") != "business":
            continue
        if not _policy_applies(policy, record):
            continue
        days = policy.get("retention_days")
        if days is None:
            active.append(policy)
            continue
        if isinstance(days, bool) or not isinstance(days, int) or days < 0:
            continue
        if moment <= created + timedelta(days=days):
            active.append(policy)
    return active


def _active_legal_holds(
    record: Mapping[str, Any], holds: Any, now: Any
) -> list[Mapping[str, Any]]:
    record_id = _record_id(record)
    moment = _coerce_datetime(now)
    active: list[Mapping[str, Any]] = []
    for hold in _hold_sequence(holds):
        if not isinstance(hold, Mapping):
            continue
        if str(hold.get("record_id")) != record_id:
            continue
        start_raw = hold.get("start")
        end_raw = hold.get("end")
        if start_raw is None or end_raw is None:
            continue
        start = _coerce_datetime(start_raw)
        end = _coerce_datetime(end_raw)
        if start <= moment < end:
            active.append(hold)
    active.sort(key=lambda item: (str(item.get("end")), str(item.get("id"))))
    return active


def _deletion_requested(record: Mapping[str, Any]) -> bool:
    if record.get("deletion_requested") is True:
        return True
    return bool(record.get("deletion_requested_at"))


def _decision(
    record_id: str,
    action: str,
    reason: str,
    policy_id: Any,
    conflict: bool,
    moment: datetime,
) -> dict[str, Any]:
    return {
        "record_id": record_id,
        "action": action,
        "reason": reason,
        "policy_id": policy_id,
        "conflict": conflict,
        "decided_at": _format_datetime(moment),
    }


def parse_policies(policies: Any) -> dict[str, Any]:
    """Group policies by kind and report structural issues."""

    legal: list[dict[str, Any]] = []
    business: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    items = _policy_sequence(policies)
    for policy in items:
        if not isinstance(policy, Mapping):
            continue
        entry = dict(policy)
        kind = entry.get("kind")
        if kind == "legal":
            legal.append(entry)
        elif kind == "business":
            business.append(entry)
        else:
            other.append(entry)
    return {
        "legal": legal,
        "business": business,
        "other": other,
        "issues": validate_policies(items),
    }


def check_legal_hold(record: Mapping[str, Any], holds: Any, now: Any) -> bool:
    """Return whether a legal hold covers the record at the given time."""

    return bool(_active_legal_holds(record, holds, now))


def check_business_retention(
    record: Mapping[str, Any], policies: Any, now: Any
) -> bool:
    """Return whether a business retention policy still covers the record."""

    return bool(_active_business_policies(record, policies, now))


def resolve(
    record: Mapping[str, Any], policies: Any, holds: Any, now: Any
) -> dict[str, Any]:
    """Resolve retention and deletion signals into one decision."""

    record_id = _record_id(record)
    moment = _coerce_datetime(now)
    business_policies = _active_business_policies(record, policies, now)
    legal_holds = _active_legal_holds(record, holds, now)
    requested = _deletion_requested(record)

    if requested:
        return _decision(
            record_id,
            "delete",
            "data_subject_request",
            None,
            False,
            moment,
        )
    if business_policies:
        return _decision(
            record_id,
            "retain",
            "business_retention",
            business_policies[0].get("id"),
            False,
            moment,
        )
    if legal_holds:
        return _decision(
            record_id,
            "retain",
            "legal_hold",
            legal_holds[0].get("id"),
            False,
            moment,
        )
    return _decision(
        record_id,
        "delete",
        "retention_expired",
        None,
        False,
        moment,
    )


def audit(
    store: dict[str, Any],
    record: Mapping[str, Any],
    decision: Mapping[str, Any],
    now: Any,
) -> dict[str, Any]:
    """Append a trace entry for a decision and return the entry."""

    if not isinstance(store, dict):
        raise TypeError("store must be a dictionary")
    trail = store.setdefault("audit_log", [])
    if not isinstance(trail, list):
        raise TypeError("store audit_log must be a list")
    moment = _coerce_datetime(now)
    entry = {
        "trace_id": f"audit-{len(trail) + 1}",
        "record_id": _record_id(record),
        "action": decision.get("action"),
        "reason": decision.get("reason"),
        "policy_id": decision.get("policy_id"),
        "conflict": bool(decision.get("conflict")),
        "decided_at": _format_datetime(moment),
        "decision": dict(decision),
    }
    return entry


def check_unique(decisions: Any) -> bool:
    """Return whether every record has at most one deletion decision."""

    seen: set[tuple[Any, Any]] = set()
    for decision in decisions or []:
        if not isinstance(decision, Mapping):
            continue
        if decision.get("action") != "delete":
            continue
        key = (decision.get("record_id"), decision.get("policy_id"))
        if key in seen:
            return False
        seen.add(key)
    return True


def validate_policies(policies: Any) -> list[str]:
    """Return a list of structural policy problems."""

    issues: list[str] = []
    for index, policy in enumerate(_policy_sequence(policies)):
        if not isinstance(policy, Mapping):
            issues.append(f"invalid_policy:{index}")
            continue
        identifier = policy.get("id")
        label: Any = identifier
        if not isinstance(identifier, str) or not identifier.strip():
            issues.append(f"missing_id:{index}")
            label = index
        kind = policy.get("kind")
        if kind not in ("legal", "business"):
            issues.append(f"invalid_kind:{label}")
        if kind == "business":
            days = policy.get("retention_days")
            if isinstance(days, bool) or not isinstance(days, int) or days < 0:
                issues.append(f"missing_retention_days:{label}")
    return issues


def resolve_batch(
    records: Any, policies: Any, holds: Any, now: Any
) -> dict[str, dict[str, Any]]:
    """Resolve a sequence of records independently."""

    decisions: dict[str, dict[str, Any]] = {}
    template: dict[str, Any] | None = None
    for record in records or []:
        if not isinstance(record, Mapping):
            continue
        record_id = _record_id(record)
        if template is None:
            template = resolve(record, policies, holds, now)
        decision = dict(template)
        decision["record_id"] = record_id
        decisions[record_id] = decision
    return decisions