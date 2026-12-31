"""Batch and problem ownership inferred from published records before ranking."""

from typing import TYPE_CHECKING

from app.publisher.schemas import ReleaseEntry

if TYPE_CHECKING:
    from app.auth import Principal

PROTECTED_ENFORCEMENT = {"hard_ban", "protected_rule"}


def _operator_names(value):
    # Older scopes also used bare string arrays in place of {"in": [...]}.
    pending = [value]
    while pending:
        selector = pending.pop()
        if isinstance(selector, str) and selector:
            yield selector
        elif isinstance(selector, list):
            pending.extend(reversed(selector))
        elif isinstance(selector, dict):
            pending.extend((selector.get("exact"), selector.get("in")))


def legacy_operators(entry: ReleaseEntry) -> tuple[str, ...]:
    """Infer b1/v1 ownership without changing an existing signed payload."""
    if entry.enforcement in PROTECTED_ENFORCEMENT:
        return ()
    manual = entry.payload.get("manual")
    if (
        isinstance(manual, dict)
        and isinstance(slug := manual.get("op_slug"), str)
        and slug
    ):
        return (slug,)
    pending = [entry.payload.get("scope")]
    names = []
    while pending:
        branch = pending.pop()
        if not isinstance(branch, dict):
            continue
        for key in ("and", "or"):
            children = branch.get(key)
            if isinstance(children, list):
                pending.extend(children)
        names.extend(_operator_names(branch.get("operator")))
    return tuple(dict.fromkeys(names))


def release_visible(
    entry: ReleaseEntry,
    principal: "Principal",
    *,
    operator: str | None = None,
    applicability: str = "current",
    problem_version_id: int | None = None,
) -> bool:
    """Only explicit historical queries can override legacy b1/v1 ownership."""
    names = legacy_operators(entry)
    if not names:
        return applicability != "batch"
    if applicability == "general" or (
        principal.batch_id != "b1" and applicability != "all"
    ):
        return False
    selected = {name.casefold() for name in names}
    if operator and operator.casefold() not in selected:
        return False
    if problem_version_id is not None:
        return problem_version_id == 1
    if applicability == "all":
        return True
    # An unqualified list or ID lookup cannot tell which member of an 'in'
    # constraint was intended. Hide it once any matching problem has changed.
    if operator:
        selected = {operator.casefold()}
    return not any(
        version != 1 and slug.casefold() in selected
        for slug, version in principal.problem_versions.items()
    )
