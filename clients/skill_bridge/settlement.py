import hashlib
import math
import os
import re
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import UUID
from zipfile import ZipFile

from .baseline import BASELINE_SHA256
from .protocol import canonical_json

SCORE_SCRIPT = "ascend-apex/scripts/opt/diff_judge_score.py"
KB_DOCUMENT = "KNOWLEDGE-BASE.md"
ITERATION_LOG = "kb/04-iteration-log.md"
TARGETS = (KB_DOCUMENT, ITERATION_LOG)
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
SUBMISSION_ID = re.compile(r"[1-9][0-9]{0,31}")
TERMINAL_STATES = {
    "Pass",
    "Accepted",
    "Fail",
    "Wrong Answer",
    "Compile Error",
    "Runtime Error",
    "Error",
    "Time Limit Exceeded",
    "Memory Limit Exceeded",
    "System Error",
}
LOG_SUBMISSION = re.compile(
    r"(?m)^\|[^|\n]*\|[^|\n]*\|[ \t]*`([1-9][0-9]{0,31})`[ \t]*\|"
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    workspace_id TEXT NOT NULL,
    problem_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settlements (
    submission_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('prepared', 'committed')),
    kb_preimage TEXT NOT NULL,
    log_preimage TEXT NOT NULL,
    kb_content BLOB NOT NULL,
    log_content BLOB NOT NULL,
    report TEXT NOT NULL,
    exit_code INTEGER NOT NULL CHECK (exit_code IN (0, 3))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_prepared_settlement ON settlements (status)
    WHERE status = 'prepared';
"""


def _number(value: object, field: str, *, positive: bool = False) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{field} must be numeric")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field} exceeds the supported numeric range") from exc
    if not math.isfinite(number) or (positive and number <= 0):
        raise ValueError(f"{field} must be finite and satisfy its range")
    return number


def _times(value: object, field: str) -> tuple[float, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} must be a nonempty list")
    numbers = tuple(_number(item, field, positive=True) for item in value)
    if not math.isfinite(sum(numbers)):
        raise ValueError(f"{field} has a non-finite sum")
    return numbers


@dataclass(frozen=True)
class RoundResult:
    workspace_id: str
    problem_id: str
    submission_id: str
    final_status: str
    total_score: float
    vis_times: tuple[float, ...]
    best_times: tuple[float, ...]
    rank: int = 0
    total_cases: int = 50
    note: str = ""
    prev_vis_sum: float | None = None
    prev_hid45: float | None = None
    local_geomean: float | None = None

    @classmethod
    def parse(cls, data: object):
        if not isinstance(data, dict):
            raise ValueError("Round input must be a JSON object")
        if set(data) - cls.__dataclass_fields__.keys():
            raise ValueError("Round input contains unsupported fields")
        normalized = data.copy()
        try:
            normalized["workspace_id"] = str(UUID(data["workspace_id"]))
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError("workspace_id must be a UUID") from exc
        problem = data.get("problem_id")
        if not isinstance(problem, str) or not 1 <= len(problem.strip()) <= 128:
            raise ValueError("problem_id must contain 1–128 characters")
        normalized["problem_id"] = problem.strip()
        submission = str(data.get("submission_id", ""))
        if not SUBMISSION_ID.fullmatch(submission):
            raise ValueError("submission_id must be a positive decimal submission ID")
        normalized["submission_id"] = submission
        status = data.get("final_status")
        if not isinstance(status, str) or status not in TERMINAL_STATES:
            raise ValueError("Round settlement requires a terminal result")
        normalized["total_score"] = _number(data.get("total_score"), "total_score")
        if not 0 <= normalized["total_score"] <= 100:
            raise ValueError("total_score must be between 0 and 100")
        for field in ("vis_times", "best_times"):
            normalized[field] = _times(data.get(field), field)
        if len(normalized["vis_times"]) != len(normalized["best_times"]):
            raise ValueError("vis_times and best_times must have the same length")
        count = data.get("total_cases", 50)
        if (
            type(count) is not int
            or not len(normalized["vis_times"]) < count <= 2**31 - 1
        ):
            raise ValueError("total_cases must leave at least one hidden case")
        rank = data.get("rank", 0)
        if type(rank) is not int or not 0 <= rank <= 2**31 - 1:
            raise ValueError("rank must be a nonnegative integer")
        note = data.get("note", "")
        if (
            not isinstance(note, str)
            or len(note) > 2048
            or any(char in note for char in "\r\n\x00")
        ):
            raise ValueError("note must be a single line of at most 2048 characters")
        for field in ("prev_vis_sum", "prev_hid45", "local_geomean"):
            if data.get(field) is not None:
                normalized[field] = _number(
                    data[field], field, positive=field != "prev_hid45"
                )
        return cls(**normalized)

    def arguments(self) -> list[str]:
        options = [
            f"--submission-id={self.submission_id}",
            f"--total-score={self.total_score}",
            f"--rank={self.rank}",
            f"--total-cases={self.total_cases}",
            f"--note={self.note}",
            f"--vis-times={','.join(map(str, self.vis_times))}",
            f"--best-times={','.join(map(str, self.best_times))}",
        ]
        for field in ("prev_vis_sum", "prev_hid45", "local_geomean"):
            value = getattr(self, field)
            if value is not None:
                options.append(f"--{field.replace('_', '-')}={value}")
        return options


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _source_script(archive: Path) -> bytes:
    with archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != BASELINE_SHA256:
            raise ValueError(
                "Round settlement requires the verified original v1.1.0 Skill archive"
            )
        source.seek(0)
        with ZipFile(source) as original:
            return original.read(SCORE_SCRIPT)


def _read_document(file: Path) -> bytes:
    if file.resolve(strict=True) != file or not file.is_file():
        raise ValueError(
            "Settlement requires ordinary knowledge and iteration files in the workspace"
        )
    with file.open("rb") as source:
        content = source.read(MAX_DOCUMENT_BYTES + 1)
    if len(content) > MAX_DOCUMENT_BYTES:
        raise ValueError("A settlement document exceeds the journal size limit")
    return content


def _read_documents(root: Path) -> dict[str, bytes]:
    return {name: _read_document(root / name) for name in TARGETS}


def _run_baseline(
    workspace: Path,
    source: bytes,
    result: RoundResult,
    current: dict[str, bytes],
) -> tuple[dict[str, bytes], str, int]:
    with TemporaryDirectory(prefix="apex-round-preview-") as temp:
        root = Path(temp).resolve()
        script = root / "diff_judge_score.py"
        script.write_bytes(source)
        work = root / "workspace" / workspace.name
        (work / "kb").mkdir(parents=True)
        for name, content in current.items():
            (work / name).write_bytes(content)
        environment = {
            name: os.environ[name]
            for name in ("TZ", "SystemRoot", "WINDIR")
            if name in os.environ
        }
        try:
            process = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    str(script),
                    f"--op-dir={work}",
                    *result.arguments(),
                    "--update-kb",
                    "--markdown",
                ],
                cwd=work,
                env=environment,
                capture_output=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )
        except (subprocess.TimeoutExpired, UnicodeDecodeError):
            raise ValueError(
                "The verified baseline timed out or emitted invalid output"
            ) from None
        if process.returncode not in {0, 3}:
            raise ValueError("The verified baseline did not complete round settlement")
        report = process.stdout.replace(f"{work}{os.sep}", "")
        return _read_documents(work), report, process.returncode


@contextmanager
def _journal(workspace: Path):
    directory = workspace / ".apex-round"
    directory.mkdir(mode=0o700, exist_ok=True)
    mutex_path = directory / "lock.sqlite3"
    journal_path = directory / "journal.sqlite3"
    if any(path.is_symlink() for path in (directory, mutex_path, journal_path)):
        raise ValueError("Settlement lock and journal must be local workspace files")
    with closing(sqlite3.connect(mutex_path, timeout=35)) as mutex:
        # Hold a dedicated database's write lock across durable commits to the journal.
        mutex.execute("BEGIN IMMEDIATE")
        with closing(sqlite3.connect(journal_path, timeout=5)) as journal:
            journal.row_factory = sqlite3.Row
            journal.execute("PRAGMA journal_mode = WAL")
            journal.execute("PRAGMA synchronous = FULL")
            journal.executescript(SCHEMA)
            yield journal


def _replace(path: Path, content: bytes, preimage: str) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    with NamedTemporaryFile(
        dir=path.parent, prefix=".apex-round-", delete=False
    ) as target:
        staged = Path(target.name)
        try:
            target.write(content)
            os.chmod(staged, mode)
            target.flush()
            os.fsync(target.fileno())
        except BaseException:
            target.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        latest = _read_document(path)
        if latest != content:
            if _digest(latest) != preimage:
                raise ValueError(
                    "A workspace file changed outside settlement; resolve it before recovering"
                )
            os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def _apply(workspace: Path, journal: sqlite3.Connection, record: sqlite3.Row) -> None:
    current = _read_documents(workspace)
    targets = {
        KB_DOCUMENT: (record["kb_preimage"], record["kb_content"]),
        ITERATION_LOG: (record["log_preimage"], record["log_content"]),
    }
    for name, (preimage, desired) in targets.items():
        if current[name] != desired and _digest(current[name]) != preimage:
            raise ValueError(
                "A workspace file changed outside settlement; resolve it before recovering"
            )
    for name, (preimage, desired) in targets.items():
        if current[name] != desired:
            _replace(workspace / name, desired, preimage)
    if os.name != "nt":
        for name in TARGETS:
            descriptor = os.open(
                (workspace / name).parent, os.O_RDONLY | os.O_DIRECTORY
            )
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    if _read_documents(workspace) != {
        name: desired for name, (_, desired) in targets.items()
    }:
        raise ValueError(
            "A workspace file changed outside settlement; resolve it before recovering"
        )
    with journal:
        journal.execute(
            """
            UPDATE settlements SET status = 'committed', kb_content = X'', log_content = X''
            WHERE submission_id = ?
            """,
            (record["submission_id"],),
        )


def recover_round(workspace: Path) -> str | None:
    workspace = workspace.resolve(strict=True)
    with _journal(workspace) as journal:
        return _recover(workspace, journal)


def _recover(workspace: Path, journal: sqlite3.Connection) -> str | None:
    prepared = journal.execute(
        "SELECT * FROM settlements WHERE status = 'prepared'"
    ).fetchone()
    if prepared is None:
        return None
    _apply(workspace, journal, prepared)
    return prepared["submission_id"]


def settle_round(workspace: Path, archive: Path, result: RoundResult) -> dict:
    workspace = workspace.resolve(strict=True)
    identity = (result.workspace_id, result.problem_id)
    fingerprint = _digest(canonical_json(asdict(result)))
    with _journal(workspace) as journal:
        known = journal.execute(
            "SELECT workspace_id, problem_id FROM workspace"
        ).fetchone()
        if known is not None and tuple(known) != identity:
            raise ValueError(
                "This workspace directory belongs to another settlement identity"
            )
        _recover(workspace, journal)
        receipt = journal.execute(
            "SELECT * FROM settlements WHERE submission_id = ?", (result.submission_id,)
        ).fetchone()
        if receipt is not None:
            if receipt["fingerprint"] != fingerprint:
                raise ValueError(
                    "Submission already processed with different result data"
                )
            return _receipt(receipt, replayed=True)

        current = _read_documents(workspace)
        header, separator, _ = (
            current[KB_DOCUMENT].decode("utf-8")[3:].partition("\n---")
        )
        if not current[KB_DOCUMENT].startswith(b"---") or not separator:
            raise ValueError(
                "The workspace needs an initialized KNOWLEDGE-BASE.md header"
            )
        match = re.search(r"(?m)^problem_id:[ \t]*(.+)$", header)
        if match and match[1].strip().strip("\"'") != result.problem_id:
            raise ValueError(
                "The result's problem_id differs from the operator knowledge base"
            )

        historic = LOG_SUBMISSION.findall(current[ITERATION_LOG].decode("utf-8"))
        if result.submission_id in historic:
            return {
                "status": "legacy_recorded",
                "submission_id": result.submission_id,
                "exit_code": 0,
            }
        committed = journal.execute("SELECT submission_id FROM settlements").fetchall()
        high_water = max(
            (int(value) for value in (*historic, *(row[0] for row in committed))),
            default=0,
        )
        if int(result.submission_id) < high_water:
            return {
                "status": "stale_result",
                "submission_id": result.submission_id,
                "exit_code": 0,
            }

        changed, report, code = _run_baseline(
            workspace, _source_script(archive), result, current
        )
        with journal:
            journal.execute(
                "INSERT OR IGNORE INTO workspace VALUES (1, ?, ?)", identity
            )
            journal.execute(
                "INSERT INTO settlements VALUES (?, ?, 'prepared', ?, ?, ?, ?, ?, ?)",
                (
                    result.submission_id,
                    fingerprint,
                    _digest(current[KB_DOCUMENT]),
                    _digest(current[ITERATION_LOG]),
                    changed[KB_DOCUMENT],
                    changed[ITERATION_LOG],
                    report,
                    code,
                ),
            )
        staged = journal.execute(
            "SELECT * FROM settlements WHERE status = 'prepared'"
        ).fetchone()
        _apply(workspace, journal, staged)
        return _receipt(staged, replayed=False)


def _receipt(record: sqlite3.Row, *, replayed: bool) -> dict:
    return {
        "status": "committed",
        "replayed": replayed,
        "submission_id": record["submission_id"],
        "exit_code": record["exit_code"],
        "report": record["report"],
    }
