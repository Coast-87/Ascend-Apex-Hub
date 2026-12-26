"""C01-C03: Deterministic A/B material classification gate, A-class main diagnostic controls, and C03 immutable audit log.

Composes upstream `probe_isolation` (dual-track lineage & Winnowing similarity scan) with H10 `material_policy`
(read/MCP/download isolation & external_budget=0). Never trusts caller-claimed material class.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.auth import Principal
from app.errors import ApiError
from app.platform import material_policy, probe_isolation, probe_plans
from app.platform.models import (
    ExperimentRun,
    OpConfig,
    OpSnapshot,
    OpState,
    ProbeEvent,
)
from app.platform.snapshots import SnapshotStore, validate_unified_diff

logger = logging.getLogger(__name__)

GATE_TASK_ID = UUID("00000000-0000-4000-8000-00000000c010")
VALID_ACCOUNT_PURPOSES = frozenset(
    {"probe_read_only", "probe_b_candidate", "main_diagnostic", "main_promote"}
)
VALID_PROBLEM_TYPES = frozenset({"P1", "P2", "P3", "P4", "P5", "P6"})
CLASS_B_PROBLEM_TYPES = frozenset({"P1", "P2", "P6"})
VALID_OVERWRITE_IMPACTS = frozenset(
    {"no_overwrite", "overwrites_latest_with_recovery", "unknown"}
)
MAX_OVERRIDE_FILES = 32
MAX_OVERRIDE_TOTAL_BYTES = 200_000


def _require_maintainer(principal: Principal) -> None:
    if "maintainer:write" not in principal.scopes:
        raise ApiError(403, "MAINTAINER_REQUIRED", "仅维护者可查看完整门控审计台账")


def is_main_diagnostic_run(run: Any) -> bool:
    """Return True if an ExperimentRun is an A-class main diagnostic run isolated from promotion/scoring."""
    if run is None:
        return False
    tag = str(getattr(run, "strategy_tag", "") or "")
    if tag.startswith("main_diagnostic:"):
        return True
    pmu = getattr(run, "pmu_summary_json", None)
    if isinstance(pmu, dict) and (
        pmu.get("_main_diagnostic")
        or pmu.get("_isolate_from_promote_main")
        or pmu.get("_exclude_from_scoring_calibration")
    ):
        return True
    return False


def is_diagnostic_scoring_row(row: Any) -> bool:
    """Return True if a scoring/calibration row originates from an isolated diagnostic submission."""
    if not isinstance(row, dict):
        return False
    return bool(
        row.get("exclude_from_scoring_calibration")
        or row.get("submission_type") == "diagnostic"
        or row.get("account_purpose") == "main_diagnostic"
    )


def _validate_override_path(rel: str) -> str:
    raw = str(rel or "").strip()
    if not raw or "\x00" in raw or raw.startswith(("/", "\\")):
        raise ApiError(422, "INVALID_OVERRIDE_PATH", f"非法覆写路径: {rel!r}")
    norm = raw.replace("\\", "/")
    if ":" in norm.split("/", 1)[0]:
        raise ApiError(422, "INVALID_OVERRIDE_PATH", f"非法覆写路径: {rel!r}")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ApiError(422, "INVALID_OVERRIDE_PATH", f"非法覆写路径: {rel!r}")
    return "/".join(parts)


def _validate_file_overrides(
    file_overrides: dict[str, str] | None,
) -> dict[str, str]:
    if not file_overrides:
        return {}
    if len(file_overrides) > MAX_OVERRIDE_FILES:
        raise ApiError(
            422,
            "TOO_MANY_FILE_OVERRIDES",
            f"file_overrides 文件数超过上限 {MAX_OVERRIDE_FILES}",
        )
    cleaned: dict[str, str] = {}
    total_bytes = 0
    for rel, body in file_overrides.items():
        norm = _validate_override_path(rel)
        text = str(body)
        total_bytes += len(text.encode("utf-8", errors="replace"))
        if total_bytes > MAX_OVERRIDE_TOTAL_BYTES:
            raise ApiError(
                422,
                "FILE_OVERRIDES_TOO_LARGE",
                f"file_overrides 总字节数超过上限 {MAX_OVERRIDE_TOTAL_BYTES}",
            )
        cleaned[norm] = text
    return cleaned


def _manifest_sha256(files: dict[str, str]) -> str:
    pairs = [
        [k, hashlib.sha256(v.encode("utf-8", errors="replace")).hexdigest()]
        for k, v in sorted(files.items())
    ]
    raw = json.dumps(pairs, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _load_main_files(
    session: Session,
    space_id: UUID,
    op_slug: str,
    op_state: OpState | None = None,
    *,
    dispatch_snapshot_id: UUID | None = None,
) -> tuple[list[tuple[str, dict[str, str]]], str | None]:
    from app.platform.judge import _load_snapshot_source_files

    out: list[tuple[str, dict[str, str]]] = []
    seen_ids: set[UUID] = set()
    had_main_candidates = False

    # Keep the two existing candidate windows and match labels, but always
    # require the configured best baseline before considering recent history.
    dispatch = dispatch_snapshot_id is not None
    prefix = "rev" if dispatch else "main:rev"
    if op_state is not None and op_state.best_snapshot_id is not None:
        best_snap = session.get(OpSnapshot, op_state.best_snapshot_id)
        if (
            best_snap is None
            or best_snap.space_id != space_id
            or best_snap.op_slug != op_slug
            or best_snap.track != "main"
            or best_snap.id == dispatch_snapshot_id
        ):
            return [], "best_snapshot_missing_or_mismatched"
        best_files, best_err = _load_snapshot_source_files(
            session, space_id, op_slug, best_snap, strict_probe_target=True
        )
        if best_err or not best_files:
            return [], "best_snapshot_materialization_failed"
        seen_ids.add(best_snap.id)
        out.append((f"{prefix}{best_snap.rev}", best_files))

    main_snaps = list(
        session.scalars(
            select(OpSnapshot)
            .where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == op_slug,
                OpSnapshot.track == "main",
            )
            .order_by(OpSnapshot.rev.desc())
            .limit(10 if dispatch else 8)
        ).all()
    )
    for snap in main_snaps:
        if dispatch and len(seen_ids) >= 6:
            break
        if snap.id in seen_ids or snap.id == dispatch_snapshot_id:
            continue
        snap_sum = str(getattr(snap, "summary", "") or "")
        if snap_sum.startswith("[probe_shell:") or snap_sum.startswith("[probe_only:"):
            continue
        had_main_candidates = True
        seen_ids.add(snap.id)
        files, err = _load_snapshot_source_files(session, space_id, op_slug, snap)
        if not err and files:
            out.append((f"{prefix}{snap.rev}", files))

    if had_main_candidates and not out:
        return [], "main_baseline_materialization_failed"
    return out, None


def _extract_diff_target_paths(diff_patch: str) -> set[str]:
    from app.platform.source_materialize import _strip_diff_prefix

    paths: set[str] = set()
    lines = diff_patch.splitlines()
    for idx, line in enumerate(lines):
        if (
            line.startswith("--- ")
            and idx + 1 < len(lines)
            and lines[idx + 1].startswith("+++ ")
        ):
            target = _strip_diff_prefix(lines[idx + 1][4:]) or _strip_diff_prefix(
                line[4:]
            )
            if target:
                paths.add(target)
    return paths


def record_gate_audit(
    session: Session,
    *,
    space_id: UUID,
    actor_id: UUID,
    payload: dict[str, Any],
) -> ProbeEvent:
    """Append an immutable, redacted C03 gate decision record (never stores secrets or source code)."""
    ev = ProbeEvent(
        space_id=space_id,
        task_id=GATE_TASK_ID,
        actor_id=actor_id,
        revision=1,
        kind="gate_decision",
        event_key=probe_plans.digest("gate_decision", space_id, uuid4()),
        payload=payload,
    )
    session.add(ev)
    session.flush()
    return ev


def persist_gate_audit_independent(
    session: Session,
    *,
    space_id: UUID,
    actor_id: UUID,
    payload: dict[str, Any],
) -> ProbeEvent | None:
    """Persist C03 audit on an independent committed transaction so outer rollbacks never erase denials."""
    material_policy.audit(
        space_id,
        str(payload.get("stage") or "probe_gate"),
        str(payload.get("gate_decision") or "DENY"),
        actor=actor_id,
        approval=payload.get("authorization_ref"),
        category=str(payload.get("material_class") or "UNKNOWN"),
        channel=payload.get("account_purpose"),
    )
    get_bind = getattr(session, "get_bind", None)
    if callable(get_bind):
        try:
            bind = get_bind()
            engine = getattr(bind, "engine", bind)
            with (
                Session(engine, expire_on_commit=False) as audit_sess,
                audit_sess.begin(),
            ):
                audit_sess.execute(
                    text("SELECT set_config('apex.space_id', :sid, true)"),
                    {"sid": str(space_id)},
                )
                return record_gate_audit(
                    audit_sess,
                    space_id=space_id,
                    actor_id=actor_id,
                    payload=payload,
                )
        except Exception as exc:
            logger.warning("Failed to persist independent C03 gate audit: %s", exc)
            return None
    try:
        return record_gate_audit(
            session,
            space_id=space_id,
            actor_id=actor_id,
            payload=payload,
        )
    except Exception as exc:
        logger.warning("Failed to persist fallback C03 gate audit: %s", exc)
        return None


def evaluate_gate(
    session: Session,
    principal: Principal,
    *,
    op_slug: str,
    probe_kind: str = "shape_bisect",
    problem_type: str = "P1",
    account_purpose: str = "probe_b_candidate",
    snapshot_id: UUID | None = None,
    parent_rev: int | None = None,
    diff_patch: str = "",
    file_overrides: dict[str, str] | None = None,
    paired_with_main_baseline: bool = False,
    overwrite_impact: str = "unknown",
    human_confirmed: bool = False,
    diagnostic_budget: int = 0,
    recovery_budget: int = 0,
    recovery_target_rev: int | None = None,
    authorization_ref: str | None = None,
    expires_at: datetime | None = None,
    record_audit: bool = True,
    permit_maintainer_verified: bool = False,
) -> dict[str, Any]:
    """Deterministically classify material into A / B / UNKNOWN and produce a 4-state gate decision."""
    now = probe_plans.utcnow()
    clean_op = op_slug.strip()
    clean_kind = probe_kind.strip()
    clean_ptype = problem_type.strip().upper()
    clean_purpose = account_purpose.strip().lower()
    clean_impact = overwrite_impact.strip().lower()
    clean_auth_ref = authorization_ref.strip() if authorization_ref else None
    expires_at_utc = (
        expires_at.astimezone(UTC)
        if (expires_at is not None and expires_at.tzinfo is not None)
        else None
    )

    if clean_ptype not in VALID_PROBLEM_TYPES:
        raise ApiError(422, "INVALID_PROBLEM_TYPE", "problem_type 必须为 P1–P6")
    if clean_purpose not in VALID_ACCOUNT_PURPOSES:
        raise ApiError(422, "INVALID_ACCOUNT_PURPOSE", "无效的账号用途")
    if clean_impact not in VALID_OVERWRITE_IMPACTS:
        raise ApiError(422, "INVALID_OVERWRITE_IMPACT", "无效的覆榜影响声明")

    cleaned_overrides = _validate_file_overrides(file_overrides)
    if diff_patch.strip():
        ok_diff, diff_reason = validate_unified_diff(diff_patch)
        if not ok_diff:
            raise ApiError(
                422, "INVALID_DIFF_PATCH", f"Invalid unified diff: {diff_reason}"
            )

    space_id = principal.space_id
    op_cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == clean_op
        )
    )
    op_state = session.scalar(
        select(OpState).where(OpState.space_id == space_id, OpState.op_slug == clean_op)
    )
    iso_cfg = probe_isolation.get_probe_isolation_cfg(op_cfg, session=session)

    rules_triggered: list[str] = []
    missing_items: list[str] = []
    lineage_proof: dict[str, Any] = {
        "op_slug": clean_op,
        "isolation_mode": iso_cfg.mode,
        "probe_shell_rev": iso_cfg.probe_shell_rev,
        "snapshot_id": str(snapshot_id) if snapshot_id else None,
        "parent_rev": parent_rev,
        "track": None,
        "has_probe_marker": None,
        "added_lines": 0,
        "containment": None,
        "contiguous_shared_lines": None,
        "artifact_manifest_sha256": None,
    }

    # Resolve target snapshot strictly inside space + op
    snap: OpSnapshot | None = None
    if snapshot_id is not None:
        snap = session.scalar(
            select(OpSnapshot).where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == clean_op,
                OpSnapshot.id == snapshot_id,
            )
        )
    elif parent_rev is not None:
        snap = session.scalar(
            select(OpSnapshot).where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == clean_op,
                OpSnapshot.rev == parent_rev,
            )
        )

    unresolved = False
    if op_state is None or snap is None:
        unresolved = True
        rules_triggered.append("UNBOUND_LINEAGE")
        missing_items.append("snapshot_or_op_not_found")
    else:
        lineage_proof["snapshot_id"] = str(snap.id)
        lineage_proof["parent_rev"] = int(snap.rev)
        lineage_proof["track"] = getattr(snap, "track", "main")

    # Materialize complete base + final artifact (prevents patch-only hiding or override laundering!)
    base_files: dict[str, str] = {}
    probe_files: dict[str, str] = {}
    has_marker = False
    added_lines = 0
    if not unresolved and snap is not None:
        from app.platform.judge import _load_snapshot_source_files
        from app.platform.source_materialize import (
            apply_unified_diff_to_files,
            fetch_materialization_meta,
        )

        storage = SnapshotStore()
        meta = fetch_materialization_meta(
            session, space_id, clean_op, snap, strict=True
        )
        base_archive_path = str(meta.get("base_archive_path") or "") if meta else ""
        base_sha256 = (str(meta.get("base_sha256") or "") or None) if meta else None
        if not base_archive_path:
            unresolved = True
            rules_triggered.append("MATERIALIZATION_FAILED")
            missing_items.append("missing_base_tarball")
        else:
            try:
                raw_tar = storage.read_snapshot(
                    base_archive_path, expected_sha256=base_sha256
                )
                has_marker = probe_isolation.inspect_tarball_has_probe_marker(raw_tar)
            except Exception as exc:
                unresolved = True
                rules_triggered.append("MATERIALIZATION_FAILED")
                missing_items.append(f"base_tarball_read_failed:{type(exc).__name__}")

        if not unresolved:
            loaded_base, mat_err = _load_snapshot_source_files(
                session, space_id, clean_op, snap, strict_probe_target=True
            )
            if mat_err:
                unresolved = True
                rules_triggered.append("MATERIALIZATION_FAILED")
                missing_items.append(mat_err)
            else:
                base_files = dict(loaded_base)
                probe_files = dict(loaded_base)
                if diff_patch.strip():
                    diff_paths = _extract_diff_target_paths(diff_patch)
                    probe_files = apply_unified_diff_to_files(
                        probe_files,
                        diff_patch,
                        allowed_paths=diff_paths if diff_paths else None,
                    )
                    added_lines += probe_isolation.count_effective_added_lines(
                        diff_patch
                    )
                if cleaned_overrides:
                    for norm, new_body in cleaned_overrides.items():
                        prev_body = probe_files.get(norm, "")
                        override_diff = "\n".join(
                            difflib.unified_diff(
                                prev_body.splitlines(),
                                new_body.splitlines(),
                                fromfile=f"a/{norm}",
                                tofile=f"b/{norm}",
                                lineterm="",
                            )
                        )
                        added_lines += probe_isolation.count_effective_added_lines(
                            override_diff
                        )
                        probe_files[norm] = new_body
                if not probe_files:
                    unresolved = True
                    rules_triggered.append("EMPTY_ARTIFACT")
                    missing_items.append("no_materialized_files")
                else:
                    # Marker MUST come strictly from the persisted base tarball (never caller overrides/patch)
                    lineage_proof["has_probe_marker"] = has_marker
                    lineage_proof["added_lines"] = added_lines
                    lineage_proof["artifact_manifest_sha256"] = _manifest_sha256(
                        probe_files
                    )

    # Determine A vs B vs UNKNOWN via unified H10 material_policy.classify spine
    protected_signals: list[str] = []
    if not unresolved and snap is not None:
        # 1. Task / diagnostic purpose check (only P1/P2/P6 + whitelisted probe kinds may be Class B)
        if (
            clean_ptype not in CLASS_B_PROBLEM_TYPES
            or clean_kind not in iso_cfg.allowed_probe_kinds
            or clean_purpose in {"main_diagnostic", "main_promote"}
        ):
            protected_signals.append("P4_P5_OR_DIAGNOSTIC_PURPOSE")
            rules_triggered.append("P4_P5_OR_DIAGNOSTIC_PURPOSE")

        # 2. Paired baseline contamination check (inheritance: protected pair -> Class A)
        if paired_with_main_baseline:
            protected_signals.append("PAIRED_MAIN_CONTAMINATION")
            rules_triggered.append("PAIRED_MAIN_CONTAMINATION")

        # 3. Dual-track probe_shell lineage check (reuses PR #46)
        if iso_cfg.probe_shell_rev is None:
            protected_signals.append("PROBE_SHELL_NOT_INITIALIZED")
            rules_triggered.append("PROBE_SHELL_NOT_INITIALIZED")
        else:
            ok_lineage, lineage_reason = probe_isolation.is_probe_shell_lineage(
                session,
                space_id,
                clean_op,
                snap,
                iso_cfg.probe_shell_rev,
                op_state=op_state,
            )
            if not ok_lineage:
                protected_signals.append(f"MAIN_TRACK_LINEAGE:{lineage_reason}")
                rules_triggered.append(f"MAIN_TRACK_LINEAGE:{lineage_reason}")

        # 4. Non-symlink .probe-shell-only marker check
        if not has_marker:
            protected_signals.append("MISSING_PROBE_MARKER")
            rules_triggered.append("MISSING_PROBE_MARKER")

        # 5. Added line cap check (covers BOTH diff_patch AND file_overrides)
        if added_lines > iso_cfg.max_probe_added_lines:
            protected_signals.append("PATCH_TOO_LARGE")
            rules_triggered.append("PATCH_TOO_LARGE")

        # 6. Winnowing k=7 + contiguous shared line similarity scan against best + recent main snapshots
        #    Scan BOTH base_files AND final probe_files (prevents override/delete laundering of leaked code)
        main_files_list, main_mat_err = _load_main_files(
            session, space_id, clean_op, op_state=op_state
        )
        if main_mat_err:
            unresolved = True
            rules_triggered.append("MAIN_BASELINE_MATERIALIZATION_FAILED")
            missing_items.append(main_mat_err)
        elif main_files_list:
            common_files: dict[str, str] = {}
            if iso_cfg.probe_shell_rev is not None:
                common_snap = session.scalar(
                    select(OpSnapshot).where(
                        OpSnapshot.space_id == space_id,
                        OpSnapshot.op_slug == clean_op,
                        OpSnapshot.rev == int(iso_cfg.probe_shell_rev),
                    )
                )
                if common_snap is not None and common_snap.id != snap.id:
                    from app.platform.judge import _load_snapshot_source_files

                    c_files, c_err = _load_snapshot_source_files(
                        session, space_id, clean_op, common_snap
                    )
                    if not c_err and c_files:
                        common_files = c_files

            scan_targets = [probe_files]
            if base_files != probe_files:
                scan_targets.append(base_files)
            if diff_patch.strip():
                # Defense-in-depth: scan raw added lines from diff_patch even if a hunk did not match context
                patch_added = probe_isolation.extract_added_files_from_patch(diff_patch)
                if patch_added:
                    union_target = dict(probe_files)
                    for rel, body in patch_added.items():
                        union_target[rel] = (
                            f"{union_target[rel]}\n{body}"
                            if rel in union_target
                            else body
                        )
                    scan_targets.append(union_target)

            worst_containment = 0.0
            worst_contiguous = 0
            any_blocked = False
            for target_files in scan_targets:
                sim = probe_isolation.scan_probe_similarity(
                    target_files,
                    main_files_list,
                    common_files=common_files,
                    max_containment=iso_cfg.max_code_containment,
                    max_contiguous_lines=iso_cfg.max_contiguous_shared_lines,
                    whitelist=iso_cfg.scaffold_whitelist_paths,
                )
                worst_containment = max(
                    worst_containment, float(sim.get("containment") or 0.0)
                )
                worst_contiguous = max(
                    worst_contiguous, int(sim.get("max_contiguous_lines") or 0)
                )
                if sim.get("blocked"):
                    any_blocked = True

            lineage_proof["containment"] = worst_containment
            lineage_proof["contiguous_shared_lines"] = worst_contiguous
            if any_blocked:
                protected_signals.append("SIMILARITY_EXCEEDED")
                rules_triggered.append("SIMILARITY_EXCEEDED")

    # Note: if main baseline materialization failed while evaluating a candidate, fail closed as UNKNOWN
    material_class = (
        "UNKNOWN"
        if unresolved
        else material_policy.classify(
            protected=tuple(protected_signals),
            unresolved=(),
            independent_source=not protected_signals,
        )
    )

    # Routing & Four-State Decision (defense-in-depth: main_diagnostic ALWAYS isolated even on HOLD_UNKNOWN)
    isolate_from_promote_main = clean_purpose == "main_diagnostic"
    exclude_from_scoring_calibration = clean_purpose == "main_diagnostic"
    has_maintainer_auth = (
        "maintainer:write" in principal.scopes or permit_maintainer_verified
    )
    if material_class == "UNKNOWN":
        gate_decision = "HOLD_UNKNOWN"
    elif clean_purpose == "probe_read_only":
        # Read-only probe account must NEVER submit code artifacts (even Class B)
        gate_decision = "DENY"
        rules_triggered.append("READ_ONLY_ACCOUNT_FORBIDS_CODE_SUBMISSION")
        if material_class == "A":
            rules_triggered.append("A_CLASS_FORBIDDEN_ON_PROBE_CHANNEL")
    elif material_class == "A":
        if clean_purpose == "probe_b_candidate":
            # Never auto-switch probe -> main! Deny explicitly.
            gate_decision = "DENY"
            rules_triggered.append("A_CLASS_FORBIDDEN_ON_PROBE_CHANNEL")
        elif clean_purpose == "main_diagnostic":
            # Block 1: A-class diagnostic on main requires maintainer scope (or verified permit),
            # explicit approval, human confirmation, overwrite impact declaration, and diagnostic + recovery budgets!
            diag_missing: list[str] = []
            if not has_maintainer_auth:
                diag_missing.append("MAINTAINER_APPROVAL_REQUIRED")
            if not human_confirmed:
                diag_missing.append("HUMAN_CONFIRMATION_REQUIRED")
            if not clean_auth_ref:
                diag_missing.append("MAIN_DIAGNOSTIC_APPROVAL_REQUIRED")
            if expires_at_utc is None or expires_at_utc <= now:
                diag_missing.append("AUTHORIZATION_EXPIRED_OR_MISSING")
            if diagnostic_budget < 1:
                diag_missing.append("MISSING_DIAGNOSTIC_BUDGET")
            if clean_impact == "unknown":
                diag_missing.append("UNSPECIFIED_OVERWRITE_IMPACT")
            elif clean_impact == "overwrites_latest_with_recovery":
                if recovery_budget < 1:
                    diag_missing.append("MISSING_RECOVERY_BUDGET")
                best_snap: OpSnapshot | None = None
                if op_state is not None and op_state.best_snapshot_id is not None:
                    cand_best = session.get(OpSnapshot, op_state.best_snapshot_id)
                    if (
                        cand_best is not None
                        and cand_best.space_id == space_id
                        and cand_best.op_slug == clean_op
                        and bool((cand_best.archive_sha256 or "").strip())
                        and bool((cand_best.archive_path or "").strip())
                    ):
                        best_snap = cand_best
                if best_snap is None:
                    diag_missing.append("MISSING_GOLDEN_RECOVERY_SNAPSHOT")
                elif recovery_target_rev is None or int(recovery_target_rev) != int(
                    best_snap.rev
                ):
                    diag_missing.append("RECOVERY_TARGET_MISMATCH")
            if diag_missing:
                missing_items.extend(diag_missing)
                rules_triggered.extend(diag_missing)
                gate_decision = "HOLD_UNKNOWN"
            else:
                gate_decision = "ROUTE_MAIN_A"
        else:
            # main_promote
            if (
                has_maintainer_auth
                and bool(clean_auth_ref)
                and expires_at_utc is not None
                and expires_at_utc > now
            ):
                gate_decision = "ROUTE_MAIN_A"
            else:
                missing_items.append("MAIN_PROMOTE_APPROVAL_REQUIRED")
                rules_triggered.append("MAIN_PROMOTE_APPROVAL_REQUIRED")
                gate_decision = "HOLD_UNKNOWN"
    else:
        # Class B
        if clean_purpose == "probe_b_candidate":
            gate_decision = "ALLOW_PROBE_B"
        else:
            gate_decision = "ROUTE_MAIN_A"

    result: dict[str, Any] = {
        "op_slug": clean_op,
        "problem_type": clean_ptype,
        "probe_kind": clean_kind,
        "account_purpose": clean_purpose,
        "material_class": material_class,
        "gate_decision": gate_decision,
        "rules_triggered": sorted(set(rules_triggered)),
        "missing_items": sorted(set(missing_items)),
        "lineage_proof": lineage_proof,
        "overwrite_impact": clean_impact,
        "diagnostic_budget": int(diagnostic_budget),
        "recovery_budget": int(recovery_budget),
        "recovery_target_rev": recovery_target_rev,
        "authorization_ref": clean_auth_ref,
        "expires_at": expires_at_utc.isoformat() if expires_at_utc else None,
        "isolate_from_promote_main": isolate_from_promote_main,
        "exclude_from_scoring_calibration": exclude_from_scoring_calibration,
        # H10 invariant: gate evaluation NEVER opens external submissions
        "external_enabled": False,
        "external_budget": 0,
        "evaluated_at": now.isoformat(),
    }

    if record_audit:
        ev = record_gate_audit(
            session,
            space_id=space_id,
            actor_id=principal.agent_id,
            payload=result,
        )
        result["audit_id"] = str(ev.id)
        material_policy.audit(
            space_id,
            "probe_gate",
            gate_decision,
            actor=principal.agent_id,
            approval=clean_auth_ref,
            category=material_class,
            channel=clean_purpose,
        )
    return result


def _diagnostic_patch(
    session: Session,
    space_id: UUID,
    gate: dict[str, Any],
    diff_patch: str,
    file_overrides: dict[str, str] | None,
) -> str:
    """Persist only a patch that reproduces the evaluated source manifest."""
    from app.platform.judge import _load_snapshot_source_files
    from app.platform.source_materialize import apply_unified_diff_to_files

    proof = gate["lineage_proof"]
    snap = session.get(OpSnapshot, UUID(proof["snapshot_id"]))
    if snap is None or snap.space_id != space_id or snap.op_slug != gate["op_slug"]:
        raise ApiError(409, "DIAGNOSTIC_BASE_UNAVAILABLE", "无法核验诊断基线")
    base, error = _load_snapshot_source_files(
        session, space_id, gate["op_slug"], snap, strict_probe_target=True
    )
    if error or not base:
        raise ApiError(409, "DIAGNOSTIC_BASE_UNAVAILABLE", "无法还原诊断基线")

    effective = diff_patch
    if file_overrides:
        chunks = []
        for path, body in sorted(_validate_file_overrides(file_overrides).items()):
            if base.get(path) == body:
                continue
            # The Hub patch reader joins lines with LF. Keep the last empty
            # line of an override so its trailing LF survives that round trip.
            chunks.extend(
                difflib.unified_diff(
                    base.get(path, "").splitlines(),
                    body.split("\n") if body else [],
                    fromfile=f"a/{path}",
                    tofile=f"b/{path}",
                    lineterm="",
                )
            )
        effective = "\n".join(chunks)
    replayed = apply_unified_diff_to_files(base, effective)
    if _manifest_sha256(replayed) != proof.get("artifact_manifest_sha256"):
        raise ApiError(
            422, "DIAGNOSTIC_MANIFEST_MISMATCH", "诊断补丁无法复现已审核的制品"
        )
    return effective


def submit_main_diagnostic(
    session: Session,
    principal: Principal,
    *,
    op_slug: str,
    probe_kind: str = "ab_verify",
    problem_type: str = "P4",
    snapshot_id: UUID | None = None,
    parent_rev: int | None = None,
    diff_patch: str = "",
    file_overrides: dict[str, str] | None = None,
    hypothesis: str = "",
    overwrite_impact: str = "unknown",
    human_confirmed: bool = False,
    diagnostic_budget: int = 0,
    recovery_budget: int = 0,
    recovery_target_rev: int | None = None,
    authorization_ref: str | None = None,
    expires_at: datetime | None = None,
) -> dict[str, Any]:
    """Enforce C01-C03 main_diagnostic hard gate and record an isolated ExperimentRun (external_budget=0)."""
    _require_maintainer(principal)
    if diff_patch.strip() and file_overrides:
        # A malformed hunk could be hidden by an override. Reject the entire
        # request before recording approval or consuming a single-use grant.
        code = "MIXED_DIAGNOSTIC_INPUTS"
        persist_gate_audit_independent(
            session,
            space_id=principal.space_id,
            actor_id=principal.agent_id,
            payload=dict(
                stage="main_diagnostic",
                op_slug=op_slug,
                account_purpose="main_diagnostic",
                material_class="UNKNOWN",
                gate_decision="DENY",
                rules_triggered=[code],
                external_budget=0,
            ),
        )
        raise ApiError(
            422, code, "主号诊断只接受 diff_patch 或 file_overrides 中的一种"
        )
    gate_res = evaluate_gate(
        session,
        principal,
        op_slug=op_slug,
        probe_kind=probe_kind,
        problem_type=problem_type,
        account_purpose="main_diagnostic",
        snapshot_id=snapshot_id,
        parent_rev=parent_rev,
        diff_patch=diff_patch,
        file_overrides=file_overrides,
        overwrite_impact=overwrite_impact,
        human_confirmed=human_confirmed,
        diagnostic_budget=diagnostic_budget,
        recovery_budget=recovery_budget,
        recovery_target_rev=recovery_target_rev,
        authorization_ref=authorization_ref,
        expires_at=expires_at,
        record_audit=False,
    )
    if gate_res["gate_decision"] != "ROUTE_MAIN_A":
        persist_gate_audit_independent(
            session,
            space_id=principal.space_id,
            actor_id=principal.agent_id,
            payload=gate_res,
        )
        raise ApiError(
            409 if gate_res["gate_decision"] == "HOLD_UNKNOWN" else 403,
            f"MAIN_DIAGNOSTIC_{gate_res['gate_decision']}",
            "主号诊断硬门禁未通过："
            + (", ".join(gate_res["missing_items"] or gate_res["rules_triggered"])),
        )

    # Bind single-use authorization_ref to prevent replay
    auth_key = probe_plans.digest(
        "main_diag_auth", principal.space_id, gate_res["authorization_ref"]
    )
    prior_auth = session.scalar(
        select(ProbeEvent.id).where(
            ProbeEvent.space_id == principal.space_id,
            ProbeEvent.kind == "main_diag_auth_ref",
            ProbeEvent.event_key == auth_key,
        )
    )
    if prior_auth is not None:
        gate_res["rules_triggered"] = sorted(
            set(gate_res["rules_triggered"] + ["AUTHORIZATION_REF_ALREADY_USED"])
        )
        gate_res["gate_decision"] = "DENY"
        persist_gate_audit_independent(
            session,
            space_id=principal.space_id,
            actor_id=principal.agent_id,
            payload=gate_res,
        )
        raise ApiError(
            409,
            "AUTHORIZATION_REF_ALREADY_USED",
            "该主号诊断授权单已被使用，禁止重放。",
        )

    try:
        effective_patch = _diagnostic_patch(
            session, principal.space_id, gate_res, diff_patch, file_overrides
        )
    except ApiError as exc:
        gate_res["gate_decision"] = "HOLD_UNKNOWN"
        gate_res["rules_triggered"].append(exc.code)
        persist_gate_audit_independent(
            session,
            space_id=principal.space_id,
            actor_id=principal.agent_id,
            payload=gate_res,
        )
        raise

    ev = record_gate_audit(
        session,
        space_id=principal.space_id,
        actor_id=principal.agent_id,
        payload=gate_res,
    )
    gate_res["audit_id"] = str(ev.id)
    session.add(
        ProbeEvent(
            space_id=principal.space_id,
            task_id=GATE_TASK_ID,
            actor_id=principal.agent_id,
            revision=1,
            kind="main_diag_auth_ref",
            event_key=auth_key,
            payload={
                "authorization_ref": gate_res["authorization_ref"],
                "op_slug": gate_res["op_slug"],
                "audit_id": str(ev.id),
            },
        )
    )
    material_policy.audit(
        principal.space_id,
        "main_diagnostic",
        "ROUTE_MAIN_A",
        actor=principal.agent_id,
        approval=gate_res["authorization_ref"],
        category=gate_res["material_class"],
        channel="main_diagnostic",
    )

    clean_op = gate_res["op_slug"]
    resolved_snap_id = (
        UUID(gate_res["lineage_proof"]["snapshot_id"])
        if gate_res["lineage_proof"].get("snapshot_id")
        else None
    )
    resolved_parent_rev = int(gate_res["lineage_proof"].get("parent_rev") or 0)

    # Check H10 external interlock (keeps external_budget=0; never auto-dispatches externally)
    external_allowed = material_policy.external(
        principal.space_id,
        "main_diagnostic",
        "diagnostic_main",
        protected=("snapshot",),
        actor=principal.agent_id,
    )

    run = ExperimentRun(
        space_id=principal.space_id,
        op_slug=clean_op,
        bucket_id=None,
        level="L1",
        base_rev=resolved_parent_rev,
        snapshot_id=resolved_snap_id,
        author_user_id=principal.user_id,
        author_name=(principal.display_name or "maintainer")[:80],
        agent_id=str(principal.agent_id)[:120],
        hypothesis=(
            hypothesis.strip()
            or f"main_diagnostic {gate_res['problem_type']}/{gate_res['probe_kind']}"
        )[:500],
        strategy_tag=f"main_diagnostic:{gate_res['probe_kind']}"[:80],
        diff_patch=effective_patch,
        pmu_summary_json={
            "_main_diagnostic": True,
            "_isolate_from_promote_main": True,
            "_exclude_from_scoring_calibration": True,
            "_gate_audit_id": gate_res.get("audit_id"),
            "_artifact_manifest_sha256": gate_res["lineage_proof"].get(
                "artifact_manifest_sha256"
            ),
            "_problem_type": gate_res["problem_type"],
            "_overwrite_impact": gate_res["overwrite_impact"],
            "_diagnostic_budget": gate_res["diagnostic_budget"],
            "_recovery_budget": gate_res["recovery_budget"],
            "_recovery_target_rev": gate_res["recovery_target_rev"],
            "_authorization_ref": gate_res["authorization_ref"],
            "_expires_at": gate_res["expires_at"],
        },
        decision="queued_main_diagnostic"
        if external_allowed
        else "main_diagnostic_review",
        next_action="halt",
    )
    session.add(run)
    session.flush()
    return {
        "run_id": str(run.id),
        "decision": run.decision,
        "external_dispatched": bool(external_allowed),
        "gate": gate_res,
    }


def list_gate_audits(
    session: Session,
    principal: Principal,
    *,
    op_slug: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Maintainer-only read of immutable redacted C03 gate audit events."""
    _require_maintainer(principal)
    clean_op = op_slug.strip() if op_slug else None
    stmt = select(ProbeEvent).where(
        ProbeEvent.space_id == principal.space_id,
        ProbeEvent.task_id == GATE_TASK_ID,
        ProbeEvent.kind == "gate_decision",
    )
    if clean_op:
        stmt = stmt.where(ProbeEvent.payload["op_slug"].astext == clean_op)
    rows = session.scalars(
        stmt.order_by(ProbeEvent.created_at.desc(), ProbeEvent.id.desc()).limit(
            min(200, max(1, limit))
        )
    ).all()
    items: list[dict[str, Any]] = []
    for r in rows:
        p = r.payload if isinstance(r.payload, dict) else {}
        items.append(
            {
                "audit_id": str(r.id),
                "actor_id": str(r.actor_id),
                "at": r.created_at.isoformat() if r.created_at else None,
                **p,
            }
        )
    return {
        "space_id": str(principal.space_id),
        "op_slug": clean_op,
        "items": items,
        "total": len(items),
        "external_enabled": False,
        "external_budget": 0,
    }


def record_dispatch_gate_audit(
    session: Session,
    *,
    space_id: UUID,
    actor_id: UUID,
    op_slug: str,
    submission_row_id: UUID,
    snapshot_id: UUID | None,
    allowed: bool,
    code: str,
    details: dict[str, Any] | None = None,
    stage: str = "l5_dispatch_gate",
) -> None:
    """Record unified C03 audit event on both allowed and blocked L4/L5 probe gate evaluations."""
    payload = {
        "stage": stage,
        "op_slug": op_slug,
        "submission_row_id": str(submission_row_id),
        "snapshot_id": str(snapshot_id) if snapshot_id else None,
        "material_class": "B" if allowed else ("UNKNOWN" if "ERROR" in code else "A"),
        "gate_decision": "ALLOW_PROBE_B"
        if allowed
        else ("HOLD_UNKNOWN" if "ERROR" in code else "DENY"),
        "rules_triggered": [] if allowed else [code],
        "details": details or {},
        "external_budget": 0,
        "evaluated_at": datetime.now(UTC).isoformat(),
    }
    if not allowed:
        persist_gate_audit_independent(
            session,
            space_id=space_id,
            actor_id=actor_id,
            payload=payload,
        )
        return
    material_policy.audit(
        space_id,
        stage,
        "ALLOW_PROBE_B",
        actor=actor_id,
        category="B",
        channel="probe_b_candidate",
    )
    try:
        if hasattr(session, "begin_nested"):
            with session.begin_nested():
                record_gate_audit(
                    session,
                    space_id=space_id,
                    actor_id=actor_id,
                    payload=payload,
                )
        else:
            record_gate_audit(
                session,
                space_id=space_id,
                actor_id=actor_id,
                payload=payload,
            )
    except Exception as exc:
        logger.warning("Failed to record dispatch allow audit: %s", exc)
