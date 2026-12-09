import hashlib
import json
import re
from uuid import UUID

MAX_BATCH_BYTES = 512 * 1024
QUESTIONS = {"Q1", "Q2", "Q3", "Q4"}
QUESTION_STATUSES = {"found", "no_new", "not_applicable"}
IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._:/-]{1,160}")
FAMILY_SLUG = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")


def canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def release_file_path(file_id: str) -> str:
    if file_id == "index":
        return "knowledge-base/evolved/INDEX.json"
    if file_id == "quickref":
        return "knowledge-base/evolved/QUICKREF.md"
    if file_id.startswith("family-"):
        slug = file_id.removeprefix("family-")
        if len(slug) <= 63 and FAMILY_SLUG.fullmatch(slug):
            return f"resources/op-kb-templates/ext-{slug}.md"
    else:
        try:
            if str(UUID(file_id)) == file_id:
                return f"knowledge-base/evolved/entries/{file_id}.md"
        except ValueError:
            pass
    raise ValueError("Invalid snapshot file identifier")


def parse_batch(source: bytes) -> tuple[str, bytes, str]:
    if len(source) > MAX_BATCH_BYTES:
        raise ValueError("Batch JSON exceeds the local size limit")
    try:
        batch = json.loads(source)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Batch must be a UTF-8 JSON object") from exc
    if not isinstance(batch, dict) or batch.get("schema_version") != 2:
        raise ValueError("Batch schema_version must be 2")
    try:
        workspace = UUID(batch["workspace_id"])
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("workspace_id must be a UUID") from exc
    round_id = batch.get("round_id")
    if not isinstance(round_id, str) or not 1 <= len(round_id.strip()) <= 96:
        raise ValueError("round_id must contain 1–96 characters")
    try:
        round_digest = hashlib.sha256(round_id.strip().encode("utf-8")).hexdigest()
    except UnicodeError as exc:
        raise ValueError("round_id must be valid UTF-8") from exc
    key = batch.setdefault("idempotency_key", f"distill:{workspace}:{round_digest}")
    if not isinstance(key, str) or not IDEMPOTENCY_KEY.fullmatch(key):
        raise ValueError("Invalid idempotency_key format")
    answers = batch.get("four_questions")
    if not isinstance(answers, dict) or set(answers) != QUESTIONS:
        raise ValueError("four_questions must contain Q1 through Q4")
    for question, answer in answers.items():
        if not isinstance(answer, dict):
            raise ValueError(f"{question} must contain a status and reason")
        status, reason = answer.get("status"), answer.get("reason")
        if (
            not isinstance(status, str)
            or status not in QUESTION_STATUSES
            or not isinstance(reason, str)
            or not 1 <= len(reason.strip()) <= 4096
        ):
            raise ValueError(
                f"{question} requires a supported status and a nonempty reason"
            )
    if not isinstance(batch.setdefault("proposals", []), list):
        raise ValueError("proposals must be a JSON array")
    if not isinstance(batch.setdefault("evidence_refs", []), list):
        raise ValueError("evidence_refs must be a JSON array")
    try:
        payload = canonical_json(batch)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError("Batch contains invalid JSON values") from exc
    if len(payload) > MAX_BATCH_BYTES:
        raise ValueError("Canonical batch JSON exceeds the local size limit")
    return key, payload, hashlib.sha256(payload).hexdigest()
