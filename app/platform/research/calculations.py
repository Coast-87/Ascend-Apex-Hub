"""Compute results from immutable scoped inputs. Never trust a caller-supplied result."""

import math
from collections.abc import Mapping
from datetime import datetime

from sqlalchemy import Row

from app.platform.models import ResearchEntry

from . import scoring as s
from .schema import Entry


def _snapshot(row, scope, rule):
    if row.kind != "snapshot":
        raise ValueError("expected a snapshot")
    data = row.record_json["data"]
    if data.get("rule_id") != rule["rule_id"]:
        raise ValueError("snapshot rule mismatch")
    return dict(data, scope=scope, rule=rule, snapshot_id=row.entry_id)


def _rule(row, scope):
    if row.kind != "rule":
        raise ValueError("expected a rule")
    return dict(row.record_json["data"], scope=scope, rule_id=row.entry_id)


def _valid_total(snapshot):
    result = s.score_snapshot(snapshot)
    if "points" not in result or snapshot.get("actual_score") is None:
        return False
    return (
        abs(result.get("difference", 0))
        <= 0.5 * 10 ** (-snapshot["rule"].get("decimals", 2)) + 1e-10
    )


def _forecast(e, inputs, scope, now):
    data = e.data
    baseline = inputs["baseline"]
    b = baseline.record_json["data"]
    if (
        baseline.kind != "snapshot"
        or b.get("version_hash") != data.get("baseline_hash")
        or not b.get("submission_id")
        or b.get("submission_type") not in ("ordinary", "restore")
    ):
        return s.unavailable("baseline binding")
    cutoff = s.stamp(data["data_cutoff"])
    if cutoff > now.timestamp() or any(
        r.available_at.timestamp() > cutoff for r in inputs.values()
    ):
        return s.unavailable("input after cutoff")
    if data["kind"] == "prospective" and any(
        r.created_at.timestamp() > cutoff for r in inputs.values()
    ):
        return s.unavailable("input not yet recorded at freeze")
    rule = _rule(inputs["rule"], scope)
    if b.get("rule_id") != rule["rule_id"] or rule.get("status") not in (
        "verified",
        "historical",
    ):
        return s.unavailable("rule binding")
    if not _valid_total(_snapshot(baseline, scope, rule)):
        return s.unavailable("invalid baseline snapshot")
    if (rule.get("from") and cutoff < s.stamp(rule["from"])) or (
        rule.get("until") and cutoff >= s.stamp(rule["until"])
    ):
        return s.unavailable("rule expired")
    p = {
        k: data[k]
        for k in (
            "kind",
            "model",
            "model_version",
            "architecture",
            "era",
            "window",
            "score_band",
            "baseline_hash",
            "candidate_hash",
            "data_cutoff",
            "weights_ref",
            "anchor_id",
            "panel_hash",
        )
    }
    if not all(p.values()) or p["baseline_hash"] == p["candidate_hash"]:
        return s.unavailable("missing identity or repeated version")
    p.update(
        scope=scope,
        prediction_id=e.id,
        created_at=now.isoformat(),
        baseline_score=b.get("actual_score"),
        baseline_score_ref=b["submission_id"],
        snapshot_id=baseline.entry_id,
        rule=rule,
        rule_id=rule["rule_id"],
        assumptions=data.get("assumptions", []),
        interval=data.get("interval"),
    )
    if p["model"] != "M0":
        pair = [inputs["before"], inputs["after"]]
        if any(r.kind != "experiment" for r in pair):
            return s.unavailable("experiment input")
        a, c = [dict(r.record_json["data"], scope=scope) for r in pair]
        check = s.compare_versions(a, c)
        if a.get("anchor_id") != p["anchor_id"] or c.get("anchor_id") != p["anchor_id"]:
            return s.unavailable("experiment anchor mismatch")
        if (
            check["status"] != "直接可比"
            or any(
                a[k] != p[k]
                for k in ("panel_hash", "window", "weights_ref", "architecture")
            )
            or a["version_hash"] != p["baseline_hash"]
            or c["version_hash"] != p["candidate_hash"]
        ):
            return s.unavailable("incompatible experiment", *check["reasons"])
        if any(
            r.record_json["validity"] != "valid"
            or r.record_json["execution"] != "success"
            for r in pair
        ):
            return s.unavailable("invalid measurements")
        p.update(
            experiment_ids=[r.entry_id for r in pair],
            available_at=max(r.available_at for r in pair).isoformat(),
        )
        if p["model"] == "M3":
            weights = inputs["groups"]
            if (
                weights.kind != "evidence"
                or weights.record_json["validity"] != "valid"
                or weights.record_json["data"].get("weights_ref") != p["weights_ref"]
            ):
                return s.unavailable("group weights not established")
            d = weights.record_json["data"]
            if any(
                d.get(k) != p[k]
                for k in (
                    "baseline_hash",
                    "candidate_hash",
                    "window",
                    "panel_hash",
                    "architecture",
                )
            ):
                return s.unavailable("group experiment mismatch")
            p["groups"] = d["groups"]
        else:
            if a["times"].keys() != c["times"].keys() or set(a["times"]) != {
                r["id"] for r in data["mapping"]
            }:
                return s.unavailable("unmatched local panel")
            p["cases"] = [
                dict(
                    r, baseline_us=a["times"][r["id"]], candidate_us=c["times"][r["id"]]
                )
                for r in data["mapping"]
            ]
    p["calibration_required"] = (
        data.get("calibration_required", False) or "fit" in inputs
    )
    if "fit" in inputs:
        fit = inputs["fit"]
        if fit.record_json["operation"] != "calibrate":
            return s.unavailable("invalid calibration reference")
        p.update(calibration=fit.result_json, calibration_ref=fit.entry_id)
    result = s.forecast(p)
    result.setdefault("level", "E0")
    result["input_fingerprints"] = {k: v.fingerprint for k, v in inputs.items()}
    return result


def _feedback(e, inputs, scope, rows):
    pred, base, target = (inputs[k] for k in ("prediction", "baseline", "candidate"))
    p = pred.result_json
    a, b = [r.record_json["data"] for r in (base, target)]
    if (
        pred.kind != "prediction"
        or base.kind != "snapshot"
        or target.kind != "snapshot"
        or "delta_estimate" not in p
        or p["delta_estimate"] is None
    ):
        return s.unavailable("no frozen estimate or actual")
    if (
        pred.record_json["inputs"]["baseline"] != base.entry_id
        or p["candidate_hash"] != b.get("version_hash")
        or not b.get("submission_id")
        or a["submission_id"] == b["submission_id"]
    ):
        return s.unavailable("version or receipt mismatch")
    native = bool(a.get("hub_receipt_id") and b.get("hub_receipt_id"))
    if p["kind"] == "prospective" and not native:
        return s.unavailable("unverified ordinary receipt")
    if (
        a.get("submission_type") == "diagnostic"
        or b.get("submission_type") == "diagnostic"
        or a.get("exclude_from_scoring_calibration")
        or b.get("exclude_from_scoring_calibration")
    ):
        return s.unavailable("diagnostic receipt excluded from scoring feedback")
    if b.get("submission_type") == "restore" or a.get("submission_type") == "restore":
        return s.unavailable(
            "restoration recorded separately from independent candidates"
        )
    if (
        any(
            not a.get(k) or a[k] != b.get(k)
            for k in ("rule_id", "tbest_snapshot_id", "testset_id")
        )
        or a.get("submission_type") not in ("ordinary", "restore")
        or b.get("submission_type") not in ("ordinary", "restore")
    ):
        return s.unavailable("unaligned scoring snapshot")
    rule = _rule(rows[a["rule_id"]], scope)
    sa, sb = (_snapshot(row, scope, rule) for row in (base, target))
    if not all(_valid_total(x) for x in (sa, sb)):
        return s.unavailable("invalid scoring snapshot")
    if {p["id"]: p["tbest_us"] for p in sa["points"]} != {
        p["id"]: p["tbest_us"] for p in sb["points"]
    }:
        return s.unavailable("inconsistent TBest values")
    observed = s.stamp(b["observed_at"])
    if observed <= s.stamp(p["data_cutoff"]) or (
        p["kind"] == "prospective" and observed <= pred.created_at.timestamp()
    ):
        return s.unavailable("target known before prediction")
    out = s.feedback(p, b.get("actual_score"), a.get("actual_score"), "条件可比")
    if "actual_delta" not in out:
        return out
    meta = pred.record_json["data"]
    out.update({k: meta[k] for k in s.SEGMENT if k not in ("scope", "rule_id")})
    out.update(
        scope=scope,
        rule_id=a["rule_id"],
        receipt_basis="native" if native else "historical_replay",
        prediction_id=pred.entry_id,
        kind=p["kind"],
        baseline_hash=p["baseline_hash"],
        candidate_hash=p["candidate_hash"],
        baseline_submission_id=a["submission_id"],
        candidate_submission_id=b["submission_id"],
        available_at=e.available_at.isoformat(),
        data_cutoff=p["data_cutoff"],
        delta_estimate=p["delta_estimate"],
        raw_delta=p.get("raw_delta", p["delta_estimate"]),
    )
    return out


def compute(
    e: Entry, rows: Mapping[str, ResearchEntry | Row], scope: str, now: datetime
):
    inputs = {k: rows[v] for k, v in e.inputs.items()}
    data = e.data
    op = e.operation
    if op == "forecast":
        try:
            return _forecast(e, inputs, scope, now)
        except KeyError as exc:
            return s.unavailable("missing prediction field: " + str(exc.args[0]))
    if op == "feedback":
        return _feedback(e, inputs, scope, rows)
    if op == "explain_error":
        fb = inputs["feedback"]
        if fb.kind != "feedback" or "delta_error" not in fb.result_json:
            return s.unavailable("no feedback")
        return s.explain_error(fb.result_json["delta_error"], data["bounds"])
    if op in ("backtest", "calibrate"):
        policy = inputs.pop("policy", None)
        if any(
            x.kind != "feedback"
            or "actual_delta" not in x.result_json
            or x.result_json["kind"] == "scenario"
            or (
                x.result_json["kind"] == "prospective"
                and x.result_json.get("receipt_basis") != "native"
            )
            for x in inputs.values()
        ):
            return s.unavailable("unverified training data")
        history = [x.result_json for x in inputs.values()]
        if len({x["kind"] for x in history}) > 1:
            return s.unavailable("separate replay and prospective evidence")
        if op == "backtest":
            if policy is not None:
                if (
                    policy.kind != "decision"
                    or policy.record_json["acceptance"] != "accepted"
                    or any(
                        policy.created_at.timestamp() >= s.stamp(r["data_cutoff"])
                        for r in history
                    )
                ):
                    return s.unavailable("predeclared evaluation criteria required")
                return s.validate_frozen(history, policy.record_json["data"])
            return s.backtest(history)
        target = dict(data, scope=scope)
        if s.stamp(target["data_cutoff"]) > now.timestamp():
            return s.unavailable("future cutoff")
        return s.calibrate(history, target)
    if op == "group_contribution":
        g = inputs["groups"]
        if g.kind != "evidence" or g.record_json["validity"] != "valid":
            return s.unavailable("group evidence")
        return s.group_contribution(g.record_json["data"]["groups"])
    if op == "compare_versions":
        a, b = inputs["baseline"], inputs["candidate"]
        if a.kind == b.kind == "experiment":
            pair = [dict(r.record_json["data"], scope=scope) for r in (a, b)]
            result = s.compare_versions(*pair)
            if result["status"] == "直接可比":
                x, y = (r["times"] for r in pair)
                if not x or x.keys() != y.keys():
                    return s.unavailable("panel mismatch")
                ratios = [s.num(y[k], True) / s.num(x[k], True) for k in x]
                result.update(
                    geometric_saving=1
                    - math.exp(math.fsum(map(math.log, ratios)) / len(ratios)),
                    time_delta_us=math.fsum(y.values()) - math.fsum(x.values()),
                    regressed=[k for k in x if y[k] > x[k]],
                )
            return result
        return s.compare_versions(
            _snapshot(a, scope, _rule(inputs["baseline_rule"], scope)),
            _snapshot(b, scope, _rule(inputs["candidate_rule"], scope)),
        )
    rule = _rule(inputs["rule"], scope)
    if op in ("score_snapshot", "public_hidden_split"):
        return s.score_snapshot(_snapshot(inputs["snapshot"], scope, rule))
    if rule.get("status") not in ("verified", "historical"):
        return s.unavailable("rule needs review")
    if op == "score_sensitivity":
        return s.score_sensitivity(
            data["score"], data["share"], data["reductions"], rule, data.get("target")
        )
    if op == "score_point":
        return {"score": s.score_point(data["latency_us"], data["tbest_us"], rule)}
    raise ValueError("unknown operation")
