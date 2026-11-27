"""Retention and data-subject deletion conflict resolution.

Precedence is fixed: an active legal hold always wins, a data-subject
deletion request is honoured only when no legal hold covers the record,
and a still-running business retention policy outranks plain expiry.
Every resolution is deterministic: given the same inputs it produces the
same decision, including the selected policy/hold identifier.
"""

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


def _priority_value(policy: Mapping[str, Any]) -> int | None:
    value = policy.get("priority")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _business_sort_key(item: tuple[int, Mapping[str, Any]]) -> tuple[Any, ...]:
    index, policy = item
    priority = _priority_value(policy)
    if priority is None:
        # Policies without a usable priority sort last and never win ties.
        return (1, 0, str(policy.get("id") or ""), index)
    # Higher numeric priority wins; identifier and input order break ties.
    return (0, -priority, str(policy.get("id") or ""), index)


def _active_business_policies(
    record: Mapping[str, Any], policies: Any, now: Any
) -> list[Mapping[str, Any]]:
    created_raw = record.get("created_at")
    if created_raw is None:
        return []
    created = _coerce_datetime(created_raw)
    moment = _coerce_datetime(now)
    active: list[tuple[int, Mapping[str, Any]]] = []
    for index, policy in enumerate(_policy_sequence(policies)):
        if not isinstance(policy, Mapping):
            continue
        if policy.get("kind") != "business":
            continue
        if not _policy_applies(policy, record):
            continue
        days = policy.get("retention_days")
        if isinstance(days, bool) or not isinstance(days, int) or days < 0:
            # An incomplete policy describes no retention window; it must not
            # be treated as an unbounded (permanent) retention rule.
            continue
        if moment <= created + timedelta(days=days):
            active.append((index, policy))
    active.sort(key=_business_sort_key)
    return [policy for _index, policy in active]


def _active_legal_holds(
    record: Mapping[str, Any], holds: Any, now: Any
) -> list[Mapping[str, Any]]:
    record_id = _record_id(record)
    moment = _coerce_datetime(now)
    active: list[tuple[int, Mapping[str, Any], datetime, datetime]] = []
    for index, hold in enumerate(_hold_sequence(holds)):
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
        # The hold's end boundary is inclusive: the record stays protected
        # through the whole final instant described by the hold.
        if start <= moment <= end:
            active.append((index, hold, start, end))
    active.sort(
        key=lambda item: (
            item[3],
            item[2],
            str(item[1].get("id") or ""),
            item[0],
        )
    )
    return [hold for _index, hold, _start, _end in active]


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
        "conflict": bool(conflict),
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
    """Resolve retention and deletion signals into one deterministic decision.

    Precedence: active legal hold > data-subject deletion request > active
    business retention > expiry.  ``conflict`` is true whenever more than one
    of those sources applies, because the winner had to be adjudicated
    explicitly rather than by arrival order.
    """

    record_id = _record_id(record)
    moment = _coerce_datetime(now)
    business_policies = _active_business_policies(record, policies, now)
    legal_holds = _active_legal_holds(record, holds, now)
    requested = _deletion_requested(record)

    has_business = bool(business_policies)
    has_legal = bool(legal_holds)

    if has_legal:
        return _decision(
            record_id,
            "retain",
            "legal_hold",
            legal_holds[0].get("id"),
            requested or has_business,
            moment,
        )
    if requested:
        return _decision(
            record_id,
            "delete",
            "data_subject_request",
            None,
            has_business,
            moment,
        )
    if has_business:
        return _decision(
            record_id,
            "retain",
            "business_retention",
            business_policies[0].get("id"),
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
    if not isinstance(decision, Mapping):
        raise TypeError("decision must be a mapping")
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
    trail.append(entry)
    return entry


def _decision_items(decisions: Any) -> list[Any]:
    if decisions is None:
        return []
    if isinstance(decisions, Mapping):
        if "action" in decisions and "record_id" in decisions:
            return [decisions]
        return list(decisions.values())
    return list(decisions)


def check_unique(decisions: Any) -> bool:
    """Return whether no record is deleted by more than one decision.

    Uniqueness is keyed on the record, not the policy: two delete decisions
    aimed at the same record are a violation even when different policies (or
    no policy at all) are named.
    """

    seen: set[Any] = set()
    for decision in _decision_items(decisions):
        if not isinstance(decision, Mapping):
            continue
        if decision.get("action") != "delete":
            continue
        record_id = decision.get("record_id")
        if record_id in seen:
            return False
        seen.add(record_id)
    return True


def validate_policies(policies: Any) -> list[str]:
    """Return a list of structural policy problems."""

    issues: list[str] = []
    seen_ids: set[str] = set()
    for index, policy in enumerate(_policy_sequence(policies)):
        if not isinstance(policy, Mapping):
            issues.append(f"invalid_policy:{index}")
            continue
        identifier = policy.get("id")
        valid_id = isinstance(identifier, str) and bool(identifier.strip())
        label: Any = identifier if valid_id else index
        if not valid_id:
            issues.append(f"missing_id:{index}")
        kind = policy.get("kind")
        if kind not in ("legal", "business"):
            issues.append(f"invalid_kind:{label}")
        priority = policy.get("priority")
        if priority is None:
            issues.append(f"missing_priority:{label}")
        elif isinstance(priority, bool) or not isinstance(priority, int):
            issues.append(f"invalid_priority:{label}")
        if kind == "business":
            days = policy.get("retention_days")
            if isinstance(days, bool) or not isinstance(days, int) or days < 0:
                issues.append(f"missing_retention_days:{label}")
        if valid_id:
            if identifier in seen_ids:
                issues.append(f"duplicate_id:{label}")
            else:
                seen_ids.add(identifier)
    return issues


def resolve_batch(
    records: Any, policies: Any, holds: Any, now: Any
) -> dict[str, dict[str, Any]]:
    """Resolve a sequence of records independently.

    Each record is resolved from scratch; a decision produced for one record
    is never reused for another.
    """

    if isinstance(records, Mapping):
        if "id" in records:
            records = [records]
        else:
            records = list(records.values())
    decisions: dict[str, dict[str, Any]] = {}
    for record in records or []:
        if not isinstance(record, Mapping):
            continue
        record_id = _record_id(record)
        decisions[record_id] = resolve(record, policies, holds, now)
    return decisions
