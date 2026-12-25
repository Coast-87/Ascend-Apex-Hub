"""Validate a local handoff and print the Hub dry-run body. No network or credentials."""

import argparse
import csv
import json
import sys
from datetime import datetime
from pathlib import Path

TABLES = {
    "costs": "request_id",
    "observations": "observation_id",
    "conclusions": "conclusion_id",
    "relations": "relation_id",
}


def _refs(row, key):
    return {
        s.strip()
        for s in row.get(key, "").split(";")
        if s.strip() not in ("", "NA", "UNKNOWN")
    }


def _check_safe(value):
    if isinstance(value, dict):
        if value.get("restricted", False) not in (False, "false", ""):
            raise ValueError("restricted record")
        for child in value.values():
            _check_safe(child)
    if isinstance(value, list):
        for child in value:
            _check_safe(child)


def _timestamp(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("missing UTC offset")
    return dt


def prepare(root: Path):
    if not (root / "report.md").read_text(encoding="utf-8-sig").strip():
        raise ValueError("empty report")
    summary = json.loads((root / "summary.json").read_text(encoding="utf-8-sig"))
    _check_safe(summary)
    scope = {
        key: summary[key]
        for key in ("platform", "competition_id", "problem_id", "op_slug")
    }
    if not all(
        isinstance(v, str) and v.strip()
        for v in [
            *scope.values(),
            summary["batch_id"],
            summary["operator"],
            summary["question_id"],
        ]
    ):
        raise ValueError("missing identity")
    available = _timestamp(summary["available_at"])
    sources = summary.get("source_map", {})
    if not isinstance(sources, dict):
        raise ValueError("invalid sources")
    tables = {}
    ids = {k: set() for k in TABLES}
    for name, field in TABLES.items():
        path = root / (name + ".csv")
        if not path.exists() and name != "conclusions":
            continue
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if not reader.fieldnames or len(set(reader.fieldnames)) != len(
                reader.fieldnames
            ):
                raise ValueError("invalid headers")
            rows = list(reader)
        if not rows:
            raise ValueError("empty " + name)
        _check_safe(rows)
        for row in rows:
            if None in row or None in row.values():
                raise ValueError("malformed CSV")
            key = row[field]
            if not key or key != key.strip() or key in ids[name] or ";" in key:
                raise ValueError("missing or duplicate " + field)
            ids[name].add(key)
            if row.get("batch_id", summary["batch_id"]) != summary["batch_id"]:
                raise ValueError("batch mismatch")
        tables[name] = rows

    for row in tables.get("observations", []):
        if (
            _timestamp(row["observed_at"]) > available
            or not _refs(row, "source_id")
            or _refs(row, "source_id") - sources.keys()
        ):
            raise ValueError("invalid observation source or timestamp")
    for row in tables["conclusions"]:
        obs = _refs(row, "observation_ids")
        src = _refs(row, "source_ids")
        if not row.get("claim") or obs - ids["observations"] or src - sources.keys():
            raise ValueError("missing claim or source")
        if row.get("verdict") in ("已确认", "范围确认") and (
            not (obs or src)
            or row.get("value") in (None, "", "UNKNOWN", "UNTESTED", "NA", "CONFLICT")
        ):
            raise ValueError("unsupported confirmation")
    for row in tables.get("relations", []):
        refs = _refs(row, "conclusion_ids")
        if not refs or refs - ids["conclusions"]:
            raise ValueError("missing relation target")
    for row in tables.get("costs", []):
        if _refs(row, "observation_id") - ids["observations"]:
            raise ValueError("missing observation")
    if "attempts" in summary and (
        type(summary["attempts"]) is not int
        or summary["attempts"] < 0
        or any(not row["attempts"].isdecimal() for row in tables.get("costs", []))
        or sum(int(row["attempts"]) for row in tables.get("costs", []))
        != summary["attempts"]
    ):
        raise ValueError("attempt count mismatch")
    return dict(
        scope=scope,
        summary=summary,
        available_at=summary["available_at"],
        tables=tables,
        dry_run=True,
    )


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    try:
        print(
            json.dumps(
                prepare(parser.parse_args().directory),
                ensure_ascii=False,
                allow_nan=False,
            )
        )
    except (OSError, ValueError, KeyError, TypeError, csv.Error, AttributeError) as exc:
        parser.error(str(exc))
