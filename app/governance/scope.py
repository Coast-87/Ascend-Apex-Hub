from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from itertools import product
from typing import Any


class Overlap(StrEnum):
    DISJOINT = "DISJOINT"
    OVERLAP = "OVERLAP"
    UNKNOWN = "UNKNOWN"


class Marker(StrEnum):
    EMPTY = "empty"
    UNKNOWN = "unknown"
    WILDCARD = "wildcard"


@dataclass(frozen=True)
class Interval:
    low: Decimal
    high: Decimal
    include_low: bool
    include_high: bool
    unit: str | None


Atom = frozenset[str] | Interval | Marker
Branch = dict[str, Atom]
MAX_BRANCHES = 64
MAX_DEPTH = 8
_UNIT_SCALE = {
    "B": ("B", Decimal(1)),
    "KiB": ("B", Decimal(1024)),
    "MiB": ("B", Decimal(1024**2)),
    "GiB": ("B", Decimal(1024**3)),
    "ns": ("ns", Decimal(1)),
    "us": ("ns", Decimal(1000)),
    "µs": ("ns", Decimal(1000)),
    "ms": ("ns", Decimal(1000**2)),
    "s": ("ns", Decimal(1000**3)),
}


def _interval(expression: dict, field: str) -> Atom:
    unit = expression.get("unit", "B" if field.endswith("_bytes") else None)
    include_low = expression.get("min_inclusive", True)
    include_high = expression.get("max_inclusive", True)
    if (unit is not None and not isinstance(unit, str)) or not (
        isinstance(include_low, bool) and isinstance(include_high, bool)
    ):
        return Marker.UNKNOWN

    unit, scale = _UNIT_SCALE.get(unit, (unit, Decimal(1)))

    def limit(key: str, default: str) -> Decimal:
        if key not in expression:
            return Decimal(default)
        value = expression[key]
        if type(value) not in (float, int) or not Decimal(str(value)).is_finite():
            raise ValueError
        return Decimal(str(value)) * scale

    try:
        low = limit("min", "-Infinity")
        high = limit("max", "Infinity")
    except (ValueError, InvalidOperation):
        return Marker.UNKNOWN
    if low > high or (low == high and not (include_low and include_high)):
        return Marker.UNKNOWN
    return Interval(low, high, include_low, include_high, unit)


def _atom(expression: Any, field: str) -> Atom:
    if isinstance(expression, str) and expression and expression != "unknown":
        return frozenset((expression,))
    if type(expression) in (int, float):
        return _interval({"min": expression, "max": expression}, field)
    if (
        field == "shape"
        and isinstance(expression, list)
        and expression
        and all(type(value) is int and value >= 0 for value in expression)
    ):
        return frozenset(("x".join(map(str, expression)),))
    if (
        isinstance(expression, list)
        and expression
        and all(
            isinstance(value, str) and value and value != "unknown"
            for value in expression
        )
    ):
        return frozenset(expression)
    if not isinstance(expression, dict):
        return Marker.UNKNOWN
    if expression == {"any": True} or expression == {"wildcard": True}:
        return Marker.WILDCARD
    if expression.keys() == {"exact"}:
        value = expression["exact"]
        return (
            Marker.UNKNOWN if isinstance(value, (dict, list)) else _atom(value, field)
        )
    if expression.keys() == {"in"} and isinstance(expression["in"], list):
        return _atom(expression["in"], field)
    if expression.keys() & {"min", "max"} and expression.keys() <= {
        "min",
        "max",
        "min_inclusive",
        "max_inclusive",
        "unit",
    }:
        return _interval(expression, field)
    return Marker.UNKNOWN


def _intersect(left: Atom, right: Atom) -> Atom:
    if Marker.EMPTY in (left, right):
        return Marker.EMPTY
    if Marker.UNKNOWN in (left, right):
        return Marker.UNKNOWN
    if left == Marker.WILDCARD:
        return right
    if right == Marker.WILDCARD:
        return left
    if isinstance(left, frozenset) and isinstance(right, frozenset):
        return left & right or Marker.EMPTY
    if (
        isinstance(left, Interval)
        and isinstance(right, Interval)
        and left.unit == right.unit
    ):
        low, high = max(left.low, right.low), min(left.high, right.high)
        include_low = (low != left.low or left.include_low) and (
            low != right.low or right.include_low
        )
        include_high = (high != left.high or left.include_high) and (
            high != right.high or right.include_high
        )
        if low > high or (low == high and not (include_low and include_high)):
            return Marker.EMPTY
        return Interval(low, high, include_low, include_high, left.unit)
    return Marker.UNKNOWN


def _conjoin(left: list[Branch], right: list[Branch]) -> list[Branch]:
    if len(left) * len(right) > MAX_BRANCHES:
        raise ValueError
    result = []
    for first, second in product(left, right):
        merged = {**first, **second}
        for field in first.keys() & second.keys():
            merged[field] = _intersect(first[field], second[field])
        if Marker.EMPTY not in merged.values():
            result.append(merged)
    return result


def _branches(scope: Any, depth: int = 0) -> list[Branch]:
    if not isinstance(scope, dict) or not scope or depth >= MAX_DEPTH:
        raise ValueError
    base_branch: Branch = {}
    for field, expression in scope.items():
        if field in {"and", "or"}:
            continue
        if field == "params":
            if (
                isinstance(expression, dict)
                and 0 < len(expression) <= 32
                and all(
                    isinstance(k, str) and k and k.replace("_", "").isalnum()
                    for k in expression
                )
            ):
                for pkey, pexpr in expression.items():
                    base_branch[f"params.{pkey}"] = _atom(pexpr, pkey)
            else:
                base_branch["params"] = Marker.UNKNOWN
        else:
            base_branch[field] = _atom(expression, field)
    result = [base_branch]
    for connective in ("and", "or"):
        if connective not in scope:
            continue
        children = scope[connective]
        if not isinstance(children, list) or not 1 <= len(children) <= MAX_BRANCHES:
            raise ValueError
        alternatives = []
        for child in children:
            conditions = _branches(child, depth + 1)
            if connective == "and":
                result = _conjoin(result, conditions)
            else:
                alternatives.extend(conditions)
                if len(alternatives) > MAX_BRANCHES:
                    raise ValueError
        if connective == "or":
            result = _conjoin(result, alternatives)
    return result


def scope_overlap(first: dict, second: dict) -> Overlap:
    """Prove intersection or disjointness only using explicit scope conditions."""
    try:
        pairs = product(_branches(first), _branches(second))
    except ValueError:
        return Overlap.UNKNOWN
    unknown = False
    for left, right in pairs:
        intersections = [
            _intersect(
                left.get(field, Marker.UNKNOWN), right.get(field, Marker.UNKNOWN)
            )
            for field in left.keys() | right.keys()
        ]
        if Marker.EMPTY in intersections:
            continue
        if intersections and Marker.UNKNOWN not in intersections:
            return Overlap.OVERLAP
        unknown = True
    return Overlap.UNKNOWN if unknown else Overlap.DISJOINT


def scope_fields(scope: dict) -> set[str]:
    try:
        return {name for branch in _branches(scope) for name in branch}
    except ValueError:
        return set()


def unknown_scope_fields(scope: dict) -> set[str]:
    try:
        return {
            name
            for branch in _branches(scope)
            for name, atom in branch.items()
            if atom == Marker.UNKNOWN
        }
    except ValueError:
        return set()


def covers_scope(verified_scope: dict, proposed_scope: dict) -> bool:
    """Check whether every proposed branch is contained in one verified branch."""
    try:
        verified, proposed = _branches(verified_scope), _branches(proposed_scope)
    except ValueError:
        return False

    def contains(cover: Branch, branch: Branch) -> bool:
        return bool(branch) and all(
            (wanted := branch.get(field, Marker.UNKNOWN)) != Marker.UNKNOWN
            and _intersect(cover.get(field, Marker.UNKNOWN), wanted) == wanted
            for field in cover.keys() | branch.keys()
        )

    return bool(proposed) and all(
        any(contains(cover, branch) for cover in verified) for branch in proposed
    )


def matches_verification_profile(scope: dict, profile: dict) -> bool:
    """Permit an explicit measurement of an unknown axis, without asserting a match for knowledge use."""
    try:
        branches = _branches(scope)
    except ValueError:
        return False

    def compatible(name: str, condition: Atom) -> bool:
        if name.startswith("params."):
            sub = name.removeprefix("params.")
            p_dict = profile.get("params")
            raw_obs = p_dict.get(sub) if isinstance(p_dict, dict) else profile.get(name)
            observed = _atom(raw_obs, sub)
        else:
            observed = _atom(profile.get(name), name)
        return observed not in {Marker.UNKNOWN, Marker.EMPTY, Marker.WILDCARD} and (
            condition == Marker.UNKNOWN or _intersect(observed, condition) == observed
        )

    return any(
        branch
        and all(compatible(name, condition) for name, condition in branch.items())
        for branch in branches
    )
